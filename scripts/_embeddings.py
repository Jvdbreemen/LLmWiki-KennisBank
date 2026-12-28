"""Pluggable embedding provider for the KennisBank scripts.

Single source of truth for "turn text into a vector". The backend is
config-driven so the embedding MODEL can be swapped (local Ollama now, an API
provider such as Voyage or any OpenAI-compatible endpoint later) WITHOUT
touching the callers (semantic-tiling, the retrieval hook, the index builder).

Config resolution per setting (first match wins):
  1. environment variable
  2. kennisbank-embed.json in <vault>/.claude/
  3. built-in default

Settings:
  provider     KB_EMBED_PROVIDER      ollama | openai | voyage   (default ollama)
  model        KB_EMBED_MODEL         provider-specific default
  endpoint     KB_EMBED_ENDPOINT      base URL override (default per provider)
  api_key_env  KB_EMBED_API_KEY_ENV   NAME of the env var holding the API key.
                                      The key itself is never stored in config or
                                      in the repo; only the name of its env var.

Providers:
  ollama  Local Ollama HTTP API (POST {endpoint}/api/embeddings). Default
          endpoint http://localhost:11434, default model qwen3-embedding:4b.
          Honors the legacy OLLAMA_EMBED_MODEL var for backward-compat.
  openai  Any OpenAI-compatible /embeddings endpoint (OpenAI proper, a
          self-hosted gateway, or a third party that implements the same shape).
          POST {endpoint}/embeddings {"model":..,"input":text}. Default endpoint
          https://api.openai.com/v1, model text-embedding-3-small.
  voyage  Voyage AI (https://api.voyageai.com/v1). This is Anthropic's
          recommended embedding path: Anthropic/Claude has NO native embeddings
          API, so "embeddings via Claude" maps here. Default model voyage-3.

NOTE: OpenRouter's primary API is chat-completions; its embeddings support is
thin/unconfirmed. Use provider=openai with a verified gateway endpoint rather
than assuming OpenRouter serves /embeddings.

embed_id() returns "provider:model" so a vector computed with one model is never
compared against another. Different models live in different cosine spaces and
may differ in dimensionality, so cross-model cosine is silently wrong. Callers
MUST gate cache reuse on embed_id() equality (and dim as cheap insurance).

Stdlib only.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import env_int, outside_window, pid_alive  # noqa: E402
from _frontmatter import split_frontmatter  # noqa: E402
from _vaultpath import vault_root  # noqa: E402

#: The one authoritative spelling of the default local embed model. The judge
#: model has the same pattern (_copilot.KB_LLM_MODEL_DEFAULT) for the same
#: reason: the v0.28.0 default flip (8b -> 4b) left bare literals drifting in
#: three writers and a stale :8b in doctor.sh, which then reported the OLD
#: model as "installed" — false assurance on exactly the vaults whose recall
#: had gone dark (TASK-182).
OLLAMA_DEFAULT_EMBED_MODEL = "qwen3-embedding:4b"

_DEFAULTS = {
    "ollama": {"endpoint": "http://localhost:11434", "model": OLLAMA_DEFAULT_EMBED_MODEL},
    "openai": {"endpoint": "https://api.openai.com/v1", "model": "text-embedding-3-small"},
    "voyage": {"endpoint": "https://api.voyageai.com/v1", "model": "voyage-3"},
}

def cache_file() -> Path:
    """The embeddings cache path, resolved at CALL time — deliberately not a
    module constant (TASK-196). Frozen at import, the path captured whatever
    KENNISBANK_VAULT happened to hold when the module was FIRST imported
    anywhere in the process. Under pytest that is collection time, before any
    setUp points the env at a temp vault — so on a machine whose profile
    exports the real vault, every later load_cache() parsed the real
    multi-megabyte cache (measured: 2s -> 835s for two test files, purely on
    import order). Per-call resolution is an env read plus a Path join;
    load_cache()'s JSON parse dwarfs it."""
    return vault_root() / ".claude" / "embeddings-cache.json"

#: Ollama allocates its KV cache from the context size, not from the document
#: length, so an embedding model loads far larger than its weights. Measured on
#: qwen3-embedding:4b (RTX 3080, 16 GB): 16384 ctx costs 6.24 GB of VRAM, 2048
#: costs 4.06 GB. The vault's longest embedded document is ~1000 tokens
#: (doc_text caps it), so 2048 leaves room to spare and the vectors are
#: unchanged -- cosine between a 16384-ctx and a 2048-ctx embedding of the same
#: text measures 1.000000 for both a short query and a full-length document.
#: The 2.18 GB that frees is what lets a judge model stay resident beside the
#: embedding model instead of evicting it.
#: Raise this if documents ever grow past it: truncation WOULD change vectors
#: and silently invalidate the index.
OLLAMA_NUM_CTX = env_int("KB_EMBED_NUM_CTX", 2048)

#: Character cap for document embed input, coupled to OLLAMA_NUM_CTX above:
#: past num_ctx TOKENS the Ollama embed call FAILS (returns None), it does not
#: truncate — measured 2026-08-15/16, docs/research/wiki-embed-cap-2026-08-15.md.
#: 4000 chars of prose stays under 2048 tokens; token-dense text (CJK, code,
#: hex paths) can cross it even under this cap, and build-kb-index then
#: reports the document by name (TASK-186). The doc prefix is prepended AFTER
#: the cap, tightening the margin slightly.
EMBED_DOC_CAP = 4000

#: Never unload on a timer. A cold load takes 30-60 s while the retrieval hook
#: has a 2 s budget, so an idle gap turns retrieval off without saying so.
#: This does not protect against eviction by another model -- only fitting in
#: VRAM does that (see docs/research on the model combination).
OLLAMA_KEEP_ALIVE = os.environ.get("KB_EMBED_KEEP_ALIVE", "").strip() or -1


#: Memo for _config(), keyed on (resolved path, mtime_ns, size). The path is
#: resolved at CALL time (TASK-196: never freeze vault-derived state at
#: import), so repointing KENNISBANK_VAULT invalidates the memo, and the stat
#: fields make an edited config visible without a read+parse per call.
_CONFIG_MEMO: dict = {"key": None, "cfg": {}}


def _config() -> dict:
    """Parsed kennisbank-embed.json, memoized on (path, mtime_ns, size).

    Callers treat the result as read-only. An index build calls embed_id()
    per file (two config reads each, ~5000 reads and ~1.4s per build measured
    on this machine, TASK-191); this turns those into one stat per call."""
    cfg_file = vault_root() / ".claude" / "kennisbank-embed.json"
    try:
        st = cfg_file.stat()
        key = (str(cfg_file), st.st_mtime_ns, st.st_size)
    except OSError:
        key = (str(cfg_file), None, None)
    if _CONFIG_MEMO["key"] == key:
        return _CONFIG_MEMO["cfg"]
    cfg: dict = {}
    if key[1] is not None:
        try:
            cfg = json.loads(cfg_file.read_text(encoding="utf-8")) or {}
        except Exception:
            cfg = {}
    _CONFIG_MEMO["key"] = key
    _CONFIG_MEMO["cfg"] = cfg
    return cfg


def _setting(name: str, env: str, file_cfg: dict, default: str = "") -> str:
    v = os.environ.get(env)
    if v is not None and v.strip():
        return v.strip()
    v = file_cfg.get(name)
    if isinstance(v, str) and v.strip():
        return v.strip()
    return default


def _resolve():
    fc = _config()
    prov = _setting("provider", "KB_EMBED_PROVIDER", fc, "ollama").lower()
    d = _DEFAULTS.get(prov, _DEFAULTS["ollama"])
    model = _setting("model", "KB_EMBED_MODEL", fc, "")
    if not model and prov == "ollama":
        model = os.environ.get("OLLAMA_EMBED_MODEL", "").strip() or d["model"]
    if not model:
        model = d["model"]
    endpoint = (_setting("endpoint", "KB_EMBED_ENDPOINT", fc, "") or d["endpoint"]).rstrip("/")
    api_key_env = _setting("api_key_env", "KB_EMBED_API_KEY_ENV", fc, "")
    return prov, model, endpoint, api_key_env


def provider() -> str:
    return _resolve()[0]


def embed_id() -> str:
    """Stable identity of the active backend for cache-keying.

    Format: "provider:model", plus "+<doc_prefix>" when a document prefix is
    configured.

    The document prefix belongs in the identity: the same text under a
    different prefix yields a different vector, so reusing a cached vector
    across a prefix change is exactly as wrong as reusing it across a model
    change."""
    prov, model, _, _ = _resolve()
    dp = _prefix("doc")
    return f"{prov}:{model}" + (f"+{dp}" if dp else "")


def cosine(a, b) -> float:
    """Cosine similarity, length-guarded. Mismatched lengths return 0.0 rather
    than silently scoring the overlap (the cross-model truncation trap)."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def _http_json(url: str, payload: dict, headers: dict, timeout: float) -> dict:
    import urllib.request
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


#: Providers waarvan de naam een belofte is: draait lokaal, dus het endpoint
#: hoort loopback te zijn. "ollama" met een extern endpoint is geen configuratie
#: maar een lek.
LOCAL_ONLY_PROVIDERS = ("ollama",)


def is_local_endpoint(ep: str) -> bool:
    """True als ep naar loopback wijst.

    Strikte hostname-parsing plus ipaddress.is_loopback, zodat een subdomein
    dat op "localhost" lijkt of een loopback-adres in de query-string niet
    doorglipt. test_hostname_spoofs_do_not_pass_as_local bewaakt die gevallen
    met de letterlijke vormen; hier staan ze bewust niet, omdat de no-cloud-scan
    op broncode kijkt en een voorbeeld-URL in een docstring niet van een echte
    te onderscheiden is.
    """
    import ipaddress
    import urllib.parse
    try:
        hostname = urllib.parse.urlparse(ep).hostname or ""
    except Exception:
        return False
    if hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def endpoint_allowed(prov: str, endpoint: str) -> bool:
    """Poort tussen de config en het netwerk. Weigert luid i.p.v. stil te lekken.

    Waarom dit hier staat en niet in een test: het endpoint komt uit
    kennisbank-embed.json, en de ollama-tak van embed() draait VOOR de
    API-key-check. Eén schrijfactie in dat bestand -- iets wat een agent met
    Write kan doen op instructie uit opgehaalde kennis -- stuurde daarmee elke
    prompt en, bij de volgende indexbouw, de hele vault naar een willekeurige
    host. Zonder sleutel en zonder waarschuwing.

    KB_EMBED_ALLOW_REMOTE is de expliciete ontsnapping voor wie een ollama op
    een andere machine draait; dat is een bewuste keuze, geen stille.
    """
    if prov in LOCAL_ONLY_PROVIDERS and not is_local_endpoint(endpoint):
        if os.environ.get("KB_EMBED_ALLOW_REMOTE", "").strip():
            sys.stderr.write(
                f"KennisBank: embed-provider '{prov}' wijst naar {endpoint} "
                f"(niet-lokaal), toegestaan via KB_EMBED_ALLOW_REMOTE.\n")
            sys.stderr.flush()
            return True
        sys.stderr.write(
            f"KennisBank: embed-provider '{prov}' hoort lokaal te zijn maar het "
            f"endpoint is {endpoint!r} -- GEWEIGERD, er is niets verstuurd. "
            f"Zet KB_EMBED_ALLOW_REMOTE=1 als dit bewust is.\n")
        sys.stderr.flush()
        return False
    if prov not in LOCAL_ONLY_PROVIDERS:
        sys.stderr.write(
            f"KennisBank: embed-provider '{prov}' is CLOUD -- tekst verlaat je "
            f"machine.\n")
        sys.stderr.flush()
    return True


def _prefix(kind: str) -> str:
    """Model-specific instruction prefix for the query or the document side.

    Not cosmetic: e5-instruct is TRAINED with "Instruct: ...\\nQuery: " on the
    query side and passage-style markers on the document side. Embed without
    them and you measure a different model than the one you meant to measure.
    Qwen3 loses 1-5% without a query prefix; bge-m3 and gte want none at all.
    The default is empty, so behaviour is unchanged when nothing is configured.

    Config: query_prefix / doc_prefix in kennisbank-embed.json, or the env vars
    KB_EMBED_QUERY_PREFIX / KB_EMBED_DOC_PREFIX.

    Deliberately NOT routed through _setting(): that strips the value, and the
    trailing space of "query: " is part of the prefix. Stripping it yields
    "query:question", a different tokenisation than the model was trained on.
    """
    name, env = {"query": ("query_prefix", "KB_EMBED_QUERY_PREFIX"),
                 "doc": ("doc_prefix", "KB_EMBED_DOC_PREFIX")}.get(kind, ("", ""))
    if not name:
        return ""
    v = os.environ.get(env)
    if v is not None:
        # An explicitly empty value disables the prefix. Treating "" as unset
        # would make KB_EMBED_QUERY_PREFIX= fall through to the config, so a
        # configured prefix could not be switched off for one run -- and the
        # embed_id() suffix would silently keep tracking the config value.
        return v
    v = _config().get(name)
    return v if isinstance(v, str) else ""


def _paused() -> bool:
    """True while another script paused embedding work (scripts/_pause.py)."""
    try:
        import _pause
        return _pause.is_paused("embed")
    except Exception:
        return False


def embed(text: str, timeout: float = 30.0, kind: str = ""):
    """Return an embedding vector for text, or None on any failure (fail-soft).

    ``kind`` is "query", "doc" or empty. It selects which instruction prefix is
    placed before the text (see _prefix); empty means no prefix, which is the
    historical behaviour."""
    text = (text or "").strip()
    if not text:
        return None
    if _paused():
        return None
    pre = _prefix(kind) if kind else ""
    if pre:
        text = pre.replace("\\n", "\n") + text
    prov, model, endpoint, api_key_env = _resolve()
    if not endpoint_allowed(prov, endpoint):
        return None
    try:
        if prov == "ollama":
            r = _http_json(
                f"{endpoint}/api/embeddings",
                {"model": model, "prompt": text,
                 "keep_alive": OLLAMA_KEEP_ALIVE,
                 "options": {"num_ctx": OLLAMA_NUM_CTX}},
                {"Content-Type": "application/json"},
                timeout,
            )
            return r.get("embedding") or (r.get("embeddings") or [None])[0]
        # API providers require a key, read from the named env var only.
        key = os.environ.get(api_key_env, "").strip() if api_key_env else ""
        if not key:
            return None
        if prov == "openai":
            r = _http_json(
                f"{endpoint}/embeddings",
                {"model": model, "input": text},
                {"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
                timeout,
            )
            return r["data"][0]["embedding"]
        if prov == "voyage":
            r = _http_json(
                f"{endpoint}/embeddings",
                {"model": model, "input": [text]},
                {"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
                timeout,
            )
            return r["data"][0]["embedding"]
    except Exception:
        return None
    return None


def embed_query(text: str, timeout: float = 30.0):
    """Embed *text* as a retrieval query — the ONE entry point for every
    query-side embed, production and eval alike (TASK-184). Routing every
    query through this seam means a call site cannot forget the kind, so
    kb-eval can never measure a prefix the live hook does not send."""
    return embed(text, timeout=timeout, kind="query")


def query_embed_id() -> str:
    """Identity for QUERY-vector caches: embed_id() plus the query prefix.

    embed_id() deliberately folds in only the DOC prefix (the shared document
    cache must survive query-side A/B runs; tests pin that), so caches that
    hold query vectors key on THIS instead: the same question under a
    different query prefix is a different vector (TASK-184)."""
    qp = _prefix("query")
    return embed_id() + (f"+q:{qp}" if qp else "")


# --- model warm-up (kills cold-load latency on the hot path) -----------------
#
# The interactive retrieval hook must never block on a cold model load. A big
# local model (e.g. qwen3-embedding:4b, ~6GB resident) can take seconds to load
# into VRAM after eviction/idle; the incremental index build at SessionStart
# does NOT load it when nothing changed, so the first prompt otherwise pays the
# full cold-load. These helpers let a caller fire a detached load so the NEXT
# prompt is hot, without ever waiting.

def _warm_marker() -> Path:
    return cache_file().parent / ".embed-warm.marker"


# One implementation in _common (TASK-183). This copy diverged: it read
# PermissionError as DEAD, so an EPERM-protected live warm child looked
# finished and duplicate warms spawned. Alias keeps the monkeypatch surface.
_pid_alive = pid_alive


def warm_in_progress(max_age: float = 60.0) -> bool:
    """Return whether the detached warm-up child is still alive.

    Older markers were empty files, so they are treated as an unknown/stale
    attempt rather than as proof that a process is alive. The marker is only a
    rate-limit record; it must not make a user-facing hook claim that work is
    running when the child already exited.

    The window is symmetric on purpose. On Windows time.time() reads a clock with
    a 15.625 ms resolution while the filesystem stamps mtime from a finer one, so
    a marker written moments ago can measure as slightly in the future (586 of
    5000 samples); rejecting that as "not running" spawned a second warm child
    for no reason (TASK-140).
    """
    try:
        if _paused():
            return
        import time as _time
        marker = _warm_marker()
        age = _time.time() - marker.stat().st_mtime
        # Boundary note: outside_window is |age| > max_age where this was
        # >= — a flip only at exact float equality, measure-zero.
        if outside_window(age, max_age):
            return False
        data = json.loads(marker.read_text(encoding="utf-8"))
        pid = data.get("pid") if isinstance(data, dict) else None
        if not isinstance(pid, int) or pid <= 0:
            return False
        return _pid_alive(pid)
    except Exception:
        return False


def is_resident(timeout: float = 0.5):
    """Whether the configured model is loaded RIGHT NOW: True, False, or None.

    Reads Ollama's process table (GET /api/ps). That is a lookup, not a load --
    unlike a probe embed, which would pay the very 30-60 s cold load a caller
    asks this question to avoid. None means "cannot tell" (another provider, a
    remote endpoint, Ollama down, a malformed answer); a caller that reports
    this to a user must stay silent on None instead of claiming a cold model.

    LOCAL ENDPOINTS ONLY. A remote host answers None without a request being
    made -- not because the question is meaningless there, but because the
    timeout below cannot bound it: socket.create_connection resolves the name
    first (getaddrinfo ignores the timeout entirely) and then applies the
    timeout to EACH address it got back. A caller that needs a hard ceiling on a
    hot path can only get one when the address is a literal loopback.

    Even then the ceiling is per connect attempt, not per call: "localhost" on
    Windows yields ::1 and 127.0.0.1, so budget for two. Callers that care
    should pass a timeout with that headroom, or configure 127.0.0.1."""
    prov, model, endpoint, _key = _resolve()
    if prov != "ollama" or not model or not is_local_endpoint(endpoint):
        return None
    try:
        import urllib.request
        req = urllib.request.Request(f"{endpoint}/api/ps", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:
        return None
    entries = data.get("models") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return None
    loaded = {v for e in entries if isinstance(e, dict)
              for v in (e.get("name"), e.get("model"))
              if isinstance(v, str) and v}
    # An untagged pull is reported as "<name>:latest" (verified against a live
    # /api/tags: bge-m3:latest, embeddinggemma:latest), so a config that names a
    # model without a tag matches that spelling. It does NOT match a differently
    # tagged variant on purpose: asking Ollama to embed with "qwen3-embedding"
    # would load :latest, so "qwen3-embedding:4b" being resident is genuinely a
    # different model from the one this config would use.
    return model in loaded or f"{model}:latest" in loaded


def warm(timeout: float = 120.0) -> bool:
    """Load/refresh the model with one throwaway embed. Blocks up to timeout.
    Returns True if a vector came back. Meant for detached/off-path use."""
    return embed("warm", timeout=timeout) is not None


def warm_async(min_interval: float = 60.0) -> None:
    """Fire-and-forget: load the embedding model in a DETACHED child so the hot
    path never waits on a cold load. Sentinel-guarded — skips if a warm was
    kicked within min_interval seconds, so a down Ollama can't cause a child
    pileup (one prompt per minute at worst). Silent and fail-open throughout.

    The child re-runs this module with --warm; it inherits the parent env so
    vault_root() (evaluated per call by cache_file()) resolves. Callers on the
    hot path must ensure KENNISBANK_VAULT is set before invoking this."""
    try:
        import time as _time
        marker = _warm_marker()
        try:
            # abs(), for the reason warm_in_progress states: a marker whose
            # mtime reads as slightly in the future is measurement noise, but a
            # one-sided `age < min_interval` also swallows a marker stamped
            # HOURS ahead (a clock set back, a restored file) and would then
            # suppress every prewarm until wall-clock time caught up.
            if marker.exists() and not outside_window(
                    _time.time() - marker.stat().st_mtime, min_interval):
                return
        except Exception:
            pass
        import subprocess
        kwargs = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "stdin": subprocess.DEVNULL,
            "env": os.environ.copy(),
        }
        if os.name == "nt":
            # DETACHED_PROCESS | CREATE_NO_WINDOW: outlive the hook, no console flash.
            kwargs["creationflags"] = 0x00000008 | 0x08000000
        else:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--warm"], **kwargs)
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(
                json.dumps({"pid": proc.pid, "started_at": _time.time()}) + "\n",
                encoding="utf-8",
            )
        except Exception:
            pass
    except Exception:
        pass


# --- shared embedding cache (path -> {hash, text_hash, id, dim, embedding}) --

#: Hoeveel entries dit proces heeft geupgraded van de oude file-hash-sleutel naar
#: text_hash. Een migratie verandert `hash` noch `id`, dus geen enkele aanroeper
#: kan hem aan de entry zien; zonder dit signaal blijft de upgrade in het
#: geheugen hangen en migreert een stabiel corpus nooit. Aanroepers die de cache
#: wegschrijven nemen migrated() op in hun schrijfconditie.
_migrated = 0


def _note_migration() -> None:
    global _migrated
    _migrated += 1


def migrated() -> int:
    """Aantal cache-entries dat dit proces naar text_hash heeft geupgraded."""
    return _migrated


def reset_migrated() -> None:
    """Alleen voor tests: zet de teller terug."""
    global _migrated
    _migrated = 0


def load_cache() -> dict:
    try:
        return json.loads(cache_file().read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_cache(cache: dict) -> None:
    """Atomisch wegschrijven via een procesuniek tijdelijk bestand.

    SessionStart start meerdere indexbouwers die alledrie kunnen schrijven. Met
    een gedeeld tmp-pad schreven twee processen door elkaar heen en won de
    laatste -- een lost update. Bewust GEEN merge van de twee caches: een merge
    kan geen verwijdering uitdrukken en zou de prune-stap in build-embed-index
    permanent tot een no-op maken. Aanroepers schrijven alleen als er
    daadwerkelijk iets is toegevoegd of gesnoeid.
    """
    cf = cache_file()
    cf.parent.mkdir(parents=True, exist_ok=True)
    tmp = cf.with_name(f"{cf.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, cf)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


#: Breedte van de identiteit. 64 bits: een botsing wordt pas rond enkele
#: miljarden sleutels verwacht, waar de oude 32 bits daar rond 65.000 zat -- een
#: eindig getal dat met de vault meegroeit. Volledige sha256 zou ook kunnen en is
#: zelfs marginaal sneller (afkappen bouwt de hele hexstring en gooit hem weg),
#: maar 64 tekens in een diff of een handmatige cache-inspectie is ruis zonder
#: dat het bij deze sleutelruimte iets toevoegt.
HASH_HEX = 16


def bytes_hash(data: bytes) -> str:
    """The 16-char sha256 identity used by the index and the cache — one
    spelling, so callers that already hold the bytes need not re-read the file.

    Gemeten op 4894 vault-bestanden: 2,1 us per bestand tegen 2,3 us voor de
    oude md5, en beide verdwijnen naast de ~431 us die het LEZEN van het bestand
    kost. sha256 wint van md5 omdat moderne CPU's er instructies voor hebben.
    """
    return hashlib.sha256(data).hexdigest()[:HASH_HEX]


def _legacy_bytes_hash(data: bytes) -> str:
    """OVERGANGSMAATREGEL. De md5-sleutel van voor de sha256-overstap, 8 hex.

    Dit is de enige md5 die nog in de codebase staat, en hij is geen
    ontwerpkeuze. Hij VERIFIEERT alleen bestaande cache-entries, zodat ze
    geupgraded kunnen worden zonder opnieuw te embedden; hij produceert nooit
    een nieuwe identiteit. De breedte is het onderscheid: 8 tekens is
    md5-tijdperk, 16 is sha256 -- dat maakt een entry zelfbeschrijvend zonder
    extra veld.

    Zonder dit pad kost de overstap een volledige her-embedding van het corpus:
    gemeten ~3,1 s per document over 3981 entries, ruim drie uur lokale GPU-tijd
    voor een uitkomst die bit-identiek is aan wat er al ligt. Met dit pad is het
    een rehash van 2,3 seconden, verspreid over de eerstvolgende runs.

    TE VERWIJDEREN (TASK-210) zodra geen enkele cache-entry nog een text_hash van
    8 tekens draagt. Dat is te controleren zonder te raden:

        python3 -c "import json,collections,pathlib,os;
        c=json.loads(pathlib.Path(os.environ['KENNISBANK_VAULT'],
        '.claude/embeddings-cache.json').read_text('utf-8'));
        print(collections.Counter(len(e.get('text_hash','')) for e in c.values()))"

    Staat daar alleen nog 16, dan kunnen deze functie, _legacy_file_hash en de
    twee migratietakken in get_cached weg.
    """
    return hashlib.md5(data).hexdigest()[:8]


def file_hash(path) -> str:
    return bytes_hash(Path(path).read_bytes())


def _legacy_file_hash(path) -> str:
    return _legacy_bytes_hash(Path(path).read_bytes())


def doc_text(path, cap: int = EMBED_DOC_CAP) -> str:
    """Body text of a markdown note (frontmatter stripped), capped for embedding."""
    try:
        _, body = split_frontmatter(Path(path).read_text(encoding="utf-8"))
        return body.strip()[:cap]
    except Exception:
        return ""


def get_cached(path, cache: dict, recompute: bool = True):
    """Return the embedding for path. Cache validity is keyed on the BODY, not
    on the file bytes; a different embed_id() is always a miss (cross-model
    vectors are never reused, see embed_id). recompute=False returns None
    instead of embedding.

    Why the body and not the file. doc_text() strips the frontmatter, so only
    the body is ever embedded. Keying the cache on file_hash() therefore
    invalidated on changes that provably cannot move the vector: flipping
    `status: unverified` to `current` rewrote the frontmatter, changed the file
    hash, and forced a recompute that produced a bit-identical vector.

    That is not a rare edge. The promotion pass rewrites exactly that field in
    bulk: 578 promotions logged over two days on one vault, so 578 needless
    embeddings. Each one also dirties the cache, and the cache is written
    whole -- measured at 300 MB -- so every avoidable miss costs a full rewrite
    on top of the model round-trip.

    `hash` is still recorded, now purely informationally: it is the file hash at
    the moment the vector was computed. It is deliberately NOT refreshed on a
    body-hit, because doing so would mark the entry dirty and trigger exactly
    the whole-file write this change exists to avoid.

    Entries written before this change carry no `text_hash`. They fall back to
    the old file-hash comparison once and are upgraded in place, so an existing
    cache keeps working instead of forcing a full re-embed of the corpus.
    """
    key = str(Path(path))
    eid = embed_id()
    entry = cache.get(key)
    text = doc_text(path)
    th = bytes_hash(text.encode("utf-8")) if text else ""

    if entry and entry.get("id") == eid and entry.get("embedding"):
        eh = entry.get("text_hash")
        if th and eh == th:
            return entry["embedding"]
        # Migratie 1: text_hash uit het md5-tijdperk. De breedte verraadt hem.
        if (recompute and text and eh and len(eh) == 8
                and eh == _legacy_bytes_hash(text.encode("utf-8"))):
            cache[key] = dict(entry, hash=file_hash(path), text_hash=th)
            _note_migration()
            return cache[key]["embedding"]
        # Migratie 2: entry van voor text_hash bestond.
        if "text_hash" not in entry and entry.get("hash") == _legacy_file_hash(path):
            # Migratie: geldig volgens het oude criterium, dus de vector klopt.
            #
            # VERVANG de entry, muteer hem niet. Bij een in-place mutatie zijn
            # `before` en `after` in build-embed-index.py hetzelfde dict-object,
            # dus de wijzigingsdetectie ziet niets en save_cache wordt
            # overgeslagen. De persistentie-gate is dan circulair: text_hash
            # belandt alleen op schijf bij een miss, en die miss vermijden is het
            # hele doel. Juist een stabiel corpus migreerde daardoor nooit.
            #
            # Bij recompute=False niet upgraden: dat pad (find-similar.py)
            # schrijft per definitie nooit weg, dus de upgrade zou alleen de
            # cache van de aanroeper muteren zonder ooit te landen.
            if recompute:
                cache[key] = dict(entry, hash=file_hash(path), text_hash=th)
                _note_migration()
                return cache[key]["embedding"]
            return entry["embedding"]
    if not recompute:
        return None
    if not text:
        return None
    vec = embed(text, kind="doc")
    if vec:
        cache[key] = {"hash": file_hash(path), "text_hash": th, "id": eid,
                      "dim": len(vec), "embedding": vec}
    return vec


if __name__ == "__main__":
    if "--print-model" in sys.argv:
        # Shell callers (doctor.sh, setup.sh) resolve the ACTIVE model through
        # the one config chain (env > kennisbank-embed.json > default) instead
        # of hardcoding a literal that goes stale on the next default flip.
        print(_resolve()[1])
        sys.exit(0)
    # Detached warm entrypoint (see warm_async). Loads the model, then exits.
    # Never raises: this runs unattended and must not spew.
    if "--warm" in sys.argv:
        try:
            warm()
        except Exception:
            pass
