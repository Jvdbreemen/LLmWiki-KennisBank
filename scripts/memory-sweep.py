#!/usr/bin/env python3
"""memory-sweep.py - autonome capture-sweep (extract -> dedup -> reconcile -> judge -> schrijf).

Verwerkt pending transcripts (sinds de .swept-watermark) tot geheugen-files. Per
transcript: tekst -> chunks -> per chunk kandidaten extraheren -> embedden + dedup
tegen bestaande memory -> reconcile tegen gelijkende bestaande memories
(ADD/SUPERSEDE/NOOP op schrijfmoment, Mem0-patroon via _reconcile) -> onafhankelijk
judgen -> schrijven met status (current bij expliciet hoog-zeker, anders unverified),
evidence_basis=agent, source_session, en bi-temporele valid_from (= sessiedatum uit
de transcriptnaam; capture-tijd blijft created). Een SUPERSEDE sluit het oude memory
met valid_until. Daarna een deterministische expire-pass (stempelt ook valid_until).
Schrijft een heartbeat-status.

Gegate op memory_capture. Alle LLM/embed-aanroepen lopen via mockbare seams.
Fail-soft: model onbereikbaar -> stopt netjes, memory blijft staan, heartbeat meldt.

Stdlib. Usage: python3 memory-sweep.py [--max N] [--all]
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _embeddings as emb  # noqa: E402
import _extract  # noqa: E402
import _judge  # noqa: E402
import _llm  # noqa: E402
import _memory  # noqa: E402
import _settings  # noqa: E402
import _sweepstate as ss  # noqa: E402
import _sweeputil as su  # noqa: E402
from _common import env_int  # noqa: E402
from _frontmatter import parse_frontmatter  # noqa: E402
from _progress import Progress  # noqa: E402
from _vaultpath import vault_root  # noqa: E402

HEARTBEAT = "memory-sweep-status.json"
EMBED_RETRY_ATTEMPTS = 3
EMBED_RETRY_BACKOFF_SECONDS = 0.25

# Sessiedatum uit de transcriptnaam, bv. "2026-06-25-llmwiki-....jsonl".
SESSION_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")


def _producer_id() -> str:
    """Actor-id van de actieve extract-keten (TASK-90 E5): '<provider>/<model>'.
    Fail-soft -> "" (niet-herleidbare producties dragen geen stempel)."""
    try:
        provs = _llm.providers()
        if provs:
            return f"{provs[0]}/{_llm.model_for(provs[0])}"
    except Exception:
        pass
    return ""


def _reconcile_prompt_version() -> str:
    """Promptversie van de reconcile-seam, of "?" als die laag ontbreekt.

    Fail-soft: bij een partiele deploy valt reconcile terug op ADD en is er
    geen versie; dan hoort de reden dat te zeggen in plaats van te crashen.
    """
    try:
        import _reconcile
        return str(_reconcile.RECONCILE_PROMPT_VERSION)
    except Exception:
        return "?"


def _session_date(name: str, fallback: str) -> str:
    """Event-tijd van een transcript: leidende ISO-datum uit de bestandsnaam,
    anders de fallback (capture-datum). Voedt valid_from."""
    m = SESSION_DATE_RE.match(name)
    return m.group(1) if m else fallback


def _model_reachable() -> bool:
    """Probe ZOWEL chat als embed upfront. True alleen als beide beschikbaar zijn.

    Symmetrisch: een embed-only-outage is dezelfde klasse als een chat-outage —
    als we toch zouden doorgaan, worden alle kandidaten via embed_failed
    overgeslagen maar het transcript alsnog 'swept' gemarkeerd → permanent
    capture-verlies (de .swept-watermark is append-only).
    """
    return bool(_llm.generate("ping")) and bool(emb.embed("ping"))


def _embed_with_retry(text: str) -> list | None:
    """Embed candidate text with a short retry loop for transient backend None."""
    attempts = max(1, int(EMBED_RETRY_ATTEMPTS))
    for attempt in range(attempts):
        vec = emb.embed(text)
        if vec is not None:
            return vec
        if attempt < attempts - 1 and EMBED_RETRY_BACKOFF_SECONDS > 0:
            time.sleep(EMBED_RETRY_BACKOFF_SECONDS)
    return None


OPEN_STATUSES = ("current", "unverified")


def _dedup_items() -> list:
    """Bouw de dedup-pool: ALLE 09-memory-files (via cache), met status en
    valid_until erbij. Alle statussen doen mee zodat --all-rebuilds idempotent
    blijven, maar de dup-beslissing weegt open/gesloten en het
    geldigheidsvenster mee (zie _dup_skip)."""
    out, cache = [], emb.load_cache()
    mdir = vault_root() / "09-memory"
    if not mdir.exists():
        return out
    for f in mdir.glob("**/*.md"):
        v = emb.get_cached(f, cache)
        if not v:
            continue
        try:
            fm, body = parse_frontmatter(f.read_text(encoding="utf-8"))
        except Exception:
            fm = {}
            body = ""
        out.append({
            "vec": v,
            "status": fm.get("status", ""),
            "valid_until": fm.get("valid_until", ""),
            "body_key": su.body_key(body),
        })
    return out


def _dup_skip(vec, valid_from: str, items: list, threshold: float = 0.92) -> bool:
    """Era-bewuste duplicaat-check.

    >threshold tegen een OPEN memory (current/unverified): her-capture ->
    skip (idempotentie zonder LLM-kosten). >threshold tegen een GESLOTEN
    memory (superseded/retracted/expired): alleen skip als de kandidaat uit
    hetzelfde tijdperk komt (valid_from <= valid_until) of het venster
    onbekend is (legacy zonder valid_until). Een her-assertie met LATERE
    valid_from is een flip-back ("Jim zoekt weer een baan") en moet door
    naar de reconcile-laag in plaats van stil te verdwijnen.
    """
    if hasattr(items, "dup_skip"):  # _corpus.Corpus: one matrix product
        return items.dup_skip(vec, valid_from, threshold)
    for it in items:
        v = it.get("vec")
        if not v or emb.cosine(vec, v) <= threshold:
            continue
        if it.get("status") in OPEN_STATUSES:
            return True
        vu = it.get("valid_until", "")
        if not vu or (valid_from or "") <= vu:
            return True
    return False


def _shared_corpus():
    """The process-wide numpy corpus, or None (numpy missing, KB_CORPUS=0, load failed)."""
    try:
        import _corpus
        return _corpus.shared(sync=True)
    except Exception:
        return None


def _note_written(existing, pool, path, title, status, today, valid_from, volatility, body, vec):
    """Make a memory the sweep just wrote visible to the next candidate."""
    if hasattr(existing, "add"):
        existing.add(str(path), title, status, today, valid_from, volatility, body, vec)
        return
    existing.append({"vec": vec, "status": status, "valid_until": ""})
    pool.append({
        "path": str(path), "title": title, "status": status,
        "created": today, "valid_from": valid_from,
        "volatility": volatility, "body": body, "vec": vec,
    })


def _drop_from_pool(existing, pool, path):
    """Remove a memory the sweep just closed from the reconcile pool (not from the dedup view)."""
    if hasattr(existing, "drop_from_pool"):
        existing.drop_from_pool(str(path))
        return pool
    return [it for it in pool if it["path"] != path]


def _expire_pass() -> int:
    """Deterministisch: current memory met expires < vandaag -> expired.

    Muteert alleen het frontmatter-blok (via _memory.set_status) en stempelt
    de bi-temporele sluiting: valid_until = de expires-datum. Telt alleen mee
    als de inhoud daadwerkelijk veranderd is.
    """
    today = date.today().isoformat()
    n = 0
    mdir = vault_root() / "09-memory"
    if not mdir.exists():
        return 0
    for f in mdir.glob("**/*.md"):
        try:
            fm, _ = parse_frontmatter(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if fm.get("status") == "current" and fm.get("expires") and fm["expires"] < today:
            if _memory.set_status(f, "expired", valid_until=fm["expires"]):
                n += 1
    return n


#: Drempel voor "unverified en blijft liggen". Staat hier omdat de SWEEP hem
#: voortaan telt; memory-notify leest de uitkomst en rekent niets meer zelf.
ROT_HOURS = 48


def _rot_breakdown() -> "dict | None":
    """Tel de unverified memories die blijven liggen. None als het niet lukt.

    Levert sinds TASK-198 de SPLITSING (total/waiting/undecided), niet één
    getal: 'nooit beoordeeld' en 'beoordeeld en onbeslisbaar' vragen om een
    ander advies, en memory-notify kan alleen splitsen wat hier geteld wordt.

    Deze telling stond tot TASK-76 in memory-notify, op de SESSIESTART-weg, waar
    hij elk .md-bestand in 09-memory las: gemeten 509 ms van de 543 ms die die
    hook kostte. Het bezwaar was niet dat getal maar de richting -- de kosten
    groeiden mee met de geheugenlaag, dus elke memory die KennisBank erbij
    leerde maakte de sessiestart trager.

    Hier is de scan gratis: de sweep draait toch al in de losgekoppelde worker en
    leest de geheugenlaag sowieso.
    """
    try:
        import importlib.util
        here = os.path.dirname(os.path.abspath(__file__))
        spec = importlib.util.spec_from_file_location(
            "memory_doctor", os.path.join(here, "memory-doctor.py"))
        md = importlib.util.module_from_spec(spec)
        sys.modules["memory_doctor"] = md
        spec.loader.exec_module(md)
        br = md.rot_breakdown(ROT_HOURS)
        return {k: int(br[k]) for k in ("total", "waiting", "undecided")}
    except Exception:
        return None


#: Exit status of --maintenance-only when a pass failed or the model was away. An
#: ordinary sweep keeps 0: hooks start it, and the next one does the maintenance.
MAINTENANCE_INCOMPLETE = 3


def _note_pass_failure(s: dict, key: str, exc: BaseException) -> None:
    """Record WHY a maintenance pass produced nothing.

    Elke pass stond in `try: ... except Exception: 0`. Een time-out, een
    ImportError en een rustige run leverden daardoor exact dezelfde regel in de
    heartbeat op: nul. Dat is dezelfde faalvorm als TASK-143 een laag lager --
    daar slikte de seam een model dat nooit antwoordde, hier slikt de
    orkestrator een pass die nooit draaide.

    De teller blijft een int (0), want lezers rekenen daarop. De reden komt
    ernaast te staan, en telt mee in `errors` zodat memory-notify het bij de
    volgende sessiestart meldt via een kanaal dat al bestaat.
    """
    s.setdefault("pass_errors", {})[key] = f"{type(exc).__name__}: {exc}"[:200]
    s["errors"] = s.get("errors", 0) + 1
    print(f"memory-sweep: pass '{key}' faalde: {type(exc).__name__}: {exc}",
          file=sys.stderr)


def _run_pass(s: dict, key: str, fn) -> None:
    """Draai een onderhoudspass en houd vast of hij het gehaald heeft.

"""
    try:
        s[key] = fn()
    except Exception as e:
        s[key] = 0
        _note_pass_failure(s, key, e)


#: Rot-velden die een tussenstand overneemt in plaats van hertelt.
ROT_KEYS = ("rot", "rot_hours", "rot_waiting", "rot_undecided")


def _read_heartbeat() -> dict:
    """De heartbeat zoals hij nu op schijf staat. Leeg als er geen leesbare is."""
    try:
        return json.loads(
            (vault_root() / ".claude" / HEARTBEAT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_heartbeat(summary: dict, partial: bool = False, rescan_rot: bool = True) -> None:
    """Schrijf de heartbeat-status naar <vault>/.claude/memory-sweep-status.json.

    partial=True is de TUSSENSTAND na elk verwerkt transcript (TASK-246). Zonder
    die tussenstand schreef de sweep alleen op zijn eindpaden, en zag een
    afgebroken run er precies zo uit als een run die niets deed: alle tellers op
    nul. Gemeten op 2026-09-09 in de Kluis-vault: watermark op 418 stems en 170
    memories in 36 uur geschreven, terwijl de status processed 0 meldde. Twee
    geslaagde runs zijn daardoor als mislukt gelezen.

    Een tussenstand slaat de rot-telling over -- dat is een corpusscan over
    duizenden bestanden en de uitkomst hangt niet aan het transcript dat net af
    is -- en neemt de vorige waarden over, zodat memory-notify hetzelfde blijft
    melden. Het eindpad telt wel.
    """
    hb = vault_root() / ".claude" / HEARTBEAT
    out = dict(summary)
    out["last_run"] = datetime.now(timezone.utc).isoformat()
    # Onderscheidt "draait nog of is afgebroken" van "netjes afgerond". Een
    # lezer die running True ziet bij een oude last_run weet dat de tellers een
    # tussenstand zijn en niet het eindresultaat.
    out["running"] = partial
    out["provider"] = _llm.providers()[0] if _llm.providers() else ""
    out["is_local"] = _llm.is_local()
    if partial or not rescan_rot:
        prev = _read_heartbeat()
        for k in ROT_KEYS:
            if k in prev:
                out[k] = prev[k]
    else:
        # Bewust ALTIJD, ook wanneer het model onbereikbaar was en de sweep vroeg
        # terugkeert: de telling is een lokale scan en heeft met Ollama niets te
        # maken. Hem alleen op het geslaagde pad schrijven zou de melding stil laten
        # verdwijnen juist wanneer er iets aan de hand is.
        rot = _rot_breakdown()
        if rot is not None:
            out["rot"] = rot["total"]
            out["rot_hours"] = ROT_HOURS
            out["rot_waiting"] = rot["waiting"]
            out["rot_undecided"] = rot["undecided"]
    # Atomair: de tussenstand wordt nu tijdens de run geschreven, dus een kill
    # kan midden in het schrijven vallen. Een half bestand is erger dan een oud
    # bestand -- json.loads faalt en de lezer ziet helemaal niets meer.
    tmp = hb.with_name(f"{hb.name}.{os.getpid()}.tmp")
    try:
        hb.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, hb)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


#: Hoeveel chunks van één transcript de extractor leest, en hoeveel memories dat
#: transcript maximaal mag opleveren. Beide stonden op 6 en 20, gekozen toen een
#: chunk 30-56 s kostte omdat het judge-model eerst nadacht (TASK-143). Na die fix
#: kost een chunk 5-6 s en is de oude rem alleen nog verlies.
#:
#: Gemeten over vier lange transcripts (198, 171, 154 en 33 chunks), 120 chunks
#: door de echte extractor:
#:
#:   uniek uit chunk 1-6 : 101 kandidaten
#:   uniek uit chunk 7+  : 361 kandidaten  = 78% van alle unieke kennis
#:   duplicaten          : 4 van 466 = 0,9%
#:   opbrengst per chunk : 4,2 (1-5) 4,2 (6-10) 4,3 (11-15) 3,7 (16-20) 2,9 (26-30)
#:
#: De aanname onder de oude cap -- later in een sessie is herhaling -- is daarmee
#: weerlegd: er is geen knik, en bijna niets wordt dubbel gezegd.
#:
#: max_memories_per_transcript was in de praktijk de BINDENDE rem, niet max_chunks:
#: bij ~4 kandidaten per chunk was 20 memories al na vijf chunks op.
MAX_CHUNKS = env_int("KB_SWEEP_MAX_CHUNKS", 40)
MAX_MEMORIES_PER_TRANSCRIPT = env_int("KB_SWEEP_MAX_MEMORIES", 60)

#: Secundaire bovengrens op één sweep-run, in chunks. Historisch de ENIGE rem,
#: gebudgetteerd op "5-6 s per chunk" -- maar dat was alleen de extract-call;
#: per chunk volgen nog dedup-embeds, reconcile en judge (~5-6 modelcalls),
#: dus 150 chunks begrensde bijna twee uur GPU, geen kwartier (TASK-158). De
#: wandkloktijd hieronder is nu de primaire rem; deze teller blijft staan als
#: vangnet voor het geval chunks pathologisch snel (en dus talrijk) zijn.
CHUNK_BUDGET = env_int("KB_SWEEP_CHUNK_BUDGET", 150)

#: Primaire bovengrens op één sweep-run: wandkloktijd in seconden. De sweep
#: deelt de GPU met het embedding-model dat de retrieval-hot-path bedient, dus
#: de rem moet in de eenheid staan waarin de GPU betaalt: tijd, niet chunks.
#: Gemeten 2026-08-13 (zeven transcripts, ~50 min, 617 memories): ~430 s per
#: transcript, dus de default van 900 s laat ongeveer twee transcripts toe per
#: run. Wat niet past blijft pending -- de stop valt alleen TUSSEN
#: transcripts, nooit erbinnen (de watermark is append-only, TASK-145).
TIME_BUDGET_SEC = env_int("KB_SWEEP_TIME_BUDGET", 900)


def _run_sweep_locked(max_transcripts: int = 10, max_chunks: int = MAX_CHUNKS,
                      max_memories_per_transcript: int = MAX_MEMORIES_PER_TRANSCRIPT,
                      ignore_watermark: bool = False,
                      chunk_budget: int = CHUNK_BUDGET,
                      time_budget: int = TIME_BUDGET_SEC,
                      maintenance_only: bool = False) -> dict:
    """Verwerk pending (of alle) transcripts naar memory-files.

    maintenance_only=True verwerkt geen transcripts en draait alleen de
    onderhoudspasses. KB_SWEEP_SKIP_MAINTENANCE=1 doet het omgekeerde: alleen
    transcripts, geen passes. Een dream die per transcript een aanroep doet,
    zet dat aan en roept aan het eind een keer maintenance_only aan.

    Bij ignore_watermark=True worden ALLE *.jsonl in 01-raw/transcripts/ verwerkt,
    ongeacht de .swept-watermark. Dedup voorkomt dubbele memory-files (idempotent).
    max_memories_per_transcript begrenst het aantal geschreven memories per
    source_session, zodat een mega-transcript niet onbeperkt facetten dumpt.

    Returns een samenvatting-dict met sleutels:
        enabled, processed, written, current, unverified, duplicates, expired, errors
    """
    s = {
        "enabled": True,
        "processed": 0,
        "written": 0,
        "current": 0,
        "unverified": 0,
        "duplicates": 0,
        "expired": 0,
        "errors": 0,
        "embed_failed": 0,
        "model_unreachable": False,
        # Zichtbaar maken hoeveel van het aangeboden materiaal daadwerkelijk is
        # gelezen. Zonder deze twee is "5 memories geschreven" niet te
        # onderscheiden van "5 memories geschreven en 300 chunks genegeerd".
        "chunks_read": 0,
        "chunks_skipped": 0,
        "budget_reached": False,   # False of de naam van de rem ("time"/"chunks")
        "pending_left": 0,         # transcripts die door de rem bleven liggen
        # Leeg = elke pass heeft gedraaid. Een nul in een teller hierboven
        # betekent dan echt "niets te doen" en niet "gecrasht" (TASK-148).
        "pass_errors": {},
        "superseded": 0,
        "rechecked_retracted": 0,
        "promote_marked": 0,
        "reconciled_superseded": 0,
        "reconcile_noop": 0,
    }

    # Gate: als memory_capture uit staat, vroeg terugkeren (maar heartbeat wel schrijven).
    if not _settings.get("memory_capture", True):
        s["enabled"] = False
        _write_heartbeat(s)
        return s

    # Bouw todo VOOR de probe-guard: ignore_watermark pakt ALLE transcripts (geen cap),
    # normaal alleen pending met max_transcripts-limiet.
    # Bij --all belooft het commando volledigheid; de cap breekt die belofte.
    skip_maintenance = (os.environ.get("KB_SWEEP_SKIP_MAINTENANCE") == "1"
                        and not maintenance_only)
    if maintenance_only:
        todo = []
    elif ignore_watermark:
        tdir = vault_root() / "01-raw" / "transcripts"
        todo = sorted(tdir.glob("*.jsonl")) if tdir.exists() else []
    else:
        todo = ss.pending()[:max_transcripts]

    # IMPORTANT 1: upfront model-bereikbaarheidsprobe — alleen als er werk is.
    # Een sweep tijdens een model-outage mag NOOIT transcripts als 'swept' markeren;
    # anders zijn ze permanent verloren (de .swept-watermark is append-only).
    if todo and not _model_reachable():
        s["model_unreachable"] = True
        _write_heartbeat(s)
        return s

    today = date.today().isoformat()
    existing, pool = [], []
    existing_body_keys = set()
    corpus = _shared_corpus() if todo else None
    if todo and corpus is None:
        existing = _dedup_items()
        existing_body_keys = {it.get("body_key") for it in existing if it.get("body_key")}
    elif corpus is not None:
        existing = corpus
        existing_body_keys = corpus.body_keys()

    # Reconcile-pool: bestaande memories met body/status/valid_from/vec,
    # waartegen nieuwe kandidaten op schrijfmoment worden gereconciled
    # (ADD/SUPERSEDE/NOOP). Bewust current+unverified: een nieuw feit mag ook
    # een nog niet geverifieerd ouder feit sluiten. De dedup-pool hierboven
    # omvat ALLE files (idempotentie van --all-rebuilds), maar laat flip-backs
    # tegen gesloten memories door via het era-venster in _dup_skip.
    # Fail-soft: zonder _reconcile (partial deploy) valt alles terug op ADD —
    # capture mag nooit stoppen op een ontbrekende reconcile-laag.
    try:
        import _maintenance as _mnt_pool
        import _reconcile
        _reconcile_fn = _reconcile.reconcile
        if corpus is not None:
            import _corpus
            pool = _corpus.PoolView(corpus)
        elif todo:
            pool = _mnt_pool.current_items(statuses=("current", "unverified"))
    except Exception:
        # Star-args on purpose: the fallback's contract is "always ADD,
        # never supersede" regardless of inputs. A fixed parameter list here
        # is how TASK-180 happened — reconcile() grew new_volatility, the
        # callsite passed it, and the fallback raised TypeError on every
        # candidate: zero writes, only an error counter.
        _reconcile_fn = lambda *_a, **_k: {"action": "ADD", "supersedes": []}  # noqa: E731
        pool = []

    # Eén balk over de transcripts -- de eenheid die de gebruiker kent ("54
    # wachtende transcripts") -- met daarbinnen step(0) per chunk. Die telt de
    # noemer niet op maar laat de regel wel bewegen, zodat een transcript van
    # veertig chunks met een LLM-aanroep per chunk niet minutenlang zwijgt.
    voortgang = Progress(len(todo), "transcripts verwerken")
    started = time.monotonic()
    done_count = 0
    for tp in todo:
        # Budget-stop TUSSEN transcripts, nooit erbinnen: een half verwerkt
        # transcript zou gemarkeerd worden als gedaan en de rest voorgoed
        # kwijtraken. Wat hier afvalt blijft pending voor de volgende run.
        # budget_reached noemt WELKE rem viel (truthy string), zodat een
        # budget-stop in de heartbeat te onderscheiden is van "klaar"
        # (TASK-158); pending_left zegt hoeveel er blijft liggen.
        if not ignore_watermark:
            bound = None
            if time_budget and time.monotonic() - started >= time_budget:
                bound = "time"
            elif chunk_budget and s["chunks_read"] >= chunk_budget:
                bound = "chunks"
            if bound:
                s["budget_reached"] = bound
                s["pending_left"] = len(todo) - done_count
                voortgang.note(
                    f"budget op ({bound}: "
                    f"{time_budget}s / {chunk_budget} chunks); "
                    f"{s['pending_left']} transcript(s) blijven pending")
                break
        try:
            transcript = ss.transcript_text(tp)
            valid_from = _session_date(tp.name, today)
            chunks = su.chunk(transcript)
            # Bij --all geen chunk-cap: de rebuild-belofte geldt voor het hele transcript.
            chunk_iter = chunks if ignore_watermark else chunks[:max_chunks]
            s["chunks_read"] += len(chunk_iter)
            s["chunks_skipped"] += max(0, len(chunks) - len(chunk_iter))
            written_for_tp = 0
            for chunk_nr, ch in enumerate(chunk_iter, 1):
                voortgang.step(0, note=f"{tp.stem[:38]} chunk {chunk_nr}/{len(chunk_iter)}")
                if max_memories_per_transcript and written_for_tp >= max_memories_per_transcript:
                    break
                for cand in _extract.extract_candidates(ch):
                    if max_memories_per_transcript and written_for_tp >= max_memories_per_transcript:
                        break
                    title = cand.get("title", "memory")
                    body = cand.get("body", "")
                    body_key = su.body_key(body)
                    if body_key in existing_body_keys:
                        s["duplicates"] += 1
                        continue
                    vec = _embed_with_retry(body)
                    # BUG 4: als embed None teruggeeft (backend down), sla kandidaat over;
                    # een geheugenbestand zonder vector is niet te dedupliceren.
                    if vec is None:
                        s["embed_failed"] += 1
                        continue
                    if _dup_skip(vec, valid_from, existing):
                        s["duplicates"] += 1
                        continue
                    # Write-time invalidatie (Mem0-patroon): NOOP -> niets
                    # schrijven; SUPERSEDE -> oude memory sluiten na schrijven.
                    volatility = _memory.coerce_volatility(
                        cand.get("volatility"), body)
                    rec = _reconcile_fn(body, valid_from, vec, pool,
                                        new_volatility=volatility)
                    if rec["action"] == "NOOP":
                        s["reconcile_noop"] += 1
                        # Vastleggen WAT er weggegooid wordt. De heartbeat telde
                        # alleen hoe vaak; zonder de inhoud is niet na te gaan
                        # of de seam goede kennis weggooit (TASK-155).
                        _memory.log_discard(
                            title, body,
                            covered_by=Path(rec.get("covered_by", "")).stem,
                            reason="reconcile: bestaande memory dekt dit al",
                            prompt_version=_reconcile_prompt_version())
                        continue
                    verdict = _judge.judge(body)
                    # Fail-safe: alleen bij expliciet hoog-zeker 'current' promoveren.
                    status = "current" if verdict.get("verdict") == "current" else "unverified"
                    # Collision-guard: bereken uniek pad VOOR het schrijven. Een
                    # bezette slug met IDENTIEKE body is geen collision om
                    # omheen te nummeren maar een her-capture; dan blijft het
                    # bestaande bestand staan en schrijven we niets.
                    path, bestaat_al = _memory.unique_memory_path(
                        title, created=today, body=body)
                    if bestaat_al:
                        s["duplicates"] += 1
                        continue
                    rendered = _memory.render(
                        title, body,
                        status=status,
                        evidence_basis="agent",
                        source_session=tp.name,
                        source_chunk=f"{chunk_nr}/{len(chunks)}",
                        created=today,
                        valid_from=valid_from,
                        memory_type=_memory.coerce_memory_type(cand.get("type")),
                        volatility=volatility,
                        importance=_memory.coerce_importance(verdict.get("importance")),
                        model_id=_producer_id(),
                        prompt_version=_extract.EXTRACT_PROMPT_VERSION,
                    )
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(rendered, encoding="utf-8")
                    # Superseden ALLEEN als de kandidaat zelf 'current' is
                    # gejudged: quarantaine-kennis (unverified) mag geen
                    # geverifieerd feit sluiten. Wordt de kandidaat later
                    # alsnog current, dan pakt de supersede-pass (vangnet,
                    # current-only) het paar op.
                    if status == "current":
                        for old in rec["supersedes"]:
                            if _memory.set_status(
                                    old["path"], "superseded",
                                    superseded_by=[path.stem],
                                    valid_until=valid_from,
                                    reason=("reconcile op schrijfmoment (promptversie "
                                            f"{_reconcile_prompt_version()}): "
                                            "nieuw feit vervangt dit")):
                                s["reconciled_superseded"] += 1
                                pool = _drop_from_pool(existing, pool, old["path"])
                    _note_written(existing, pool, path, title, status, today,
                                  valid_from, volatility, body, vec)
                    existing_body_keys.add(body_key)
                    s["written"] += 1
                    s[status] += 1
                    written_for_tp += 1
            ss.mark([tp.stem])
            s["processed"] += 1
        except Exception:
            s["errors"] += 1
        finally:
            done_count += 1
            voortgang.step()
            # Tussenstand na ELK transcript (TASK-246). pending_left hoort
            # erbij: zonder die regel meldt een afgebroken run nul resterend,
            # wat leest als "klaar". Bij een nette afronding is done_count
            # gelijk aan len(todo), dus dit laat de eindwaarde nul.
            s["pending_left"] = len(todo) - done_count
            _write_heartbeat(s, partial=True)
    voortgang.close(f"({s['written']} memories geschreven, "
                    f"{s['duplicates']} duplicaten)")

    if skip_maintenance:
        # Alleen de heartbeat; de rot-telling is een corpusscan en blijft op de
        # vorige waarde tot de maintenance-only aanroep. running=False blijft
        # gelden: de dream-watchdog leest daar het einde van de aanroep uit.
        _write_heartbeat(s, rescan_rot=False)
        return s

    # Fail-soft: een malformed memory-file mag de sweep-afronding (heartbeat,
    # onderhoudspas) niet blokkeren.
    try:
        s["expired"] = _expire_pass()
    except Exception:
        s["errors"] += 1

    # De onderhoudspas gebruikt het LLM; draai 'm NOOIT als het model onbereikbaar
    # is. Onvoorwaardelijke check (de capture-probe is gegate op 'todo' en vuurt niet
    # als er geen pending transcripts zijn) -> anders zinloze LLM-calls op een dode
    # judge. De judge-seams zijn al fail-safe-to-keep, dit is defense-in-depth.
    if not _model_reachable():
        s["model_unreachable"] = True
        _write_heartbeat(s)
        return s

    # Cross-memory onderhoud (v2): supersede, 2e-lijn-hercontrole, cluster-promotie.
    try:
        import _maintenance as _mnt
        # Exacte duplicaten EERST, en zonder LLM. Scheelt supersede_pass een
        # judge-aanroep per duplicaatpaar, en belangrijker: een identieke body
        # hoort niet aan een oordeel onderworpen te worden dat fout kan gaan.
        _run_pass(s, "exact_duplicates_closed", _mnt.exact_duplicate_pass)
        # Eén corpus-snapshot en één buurberekening voor de drie passes
        # (TASK-191): elk laadde voorheen alle ~1600 files en de hele
        # vectortabel opnieuw, en de buurprobe liep dubbel. De snapshot valt
        # NA exact_duplicate_pass (die sluit byte-duplicaten die er niet meer
        # in horen); elke pass pruned wat hij sloot. snapshot=None degradeert
        # elke pass naar zijn eigen load — de oude faal-isolatie blijft.
        try:
            snapshot = _mnt.current_items()
            nmap = _mnt.neighbour_map(
                snapshot, min(_mnt.SUPERSEDE_THRESHOLD, _mnt.CLUSTER_THRESHOLD))
        except Exception:
            snapshot, nmap = None, None
        _run_pass(s, "superseded",
                  lambda: _mnt.supersede_pass(items=snapshot, neighbours=nmap))
        _run_pass(s, "rechecked_retracted",
                  lambda: _mnt.recheck_pass(items=snapshot))
        _run_pass(s, "promote_marked",
                  lambda: _mnt.cluster_promote_pass(items=snapshot, neighbours=nmap))
        # Trap 1 of the autonomous review (TASK-195): unverified memories that
        # their own source supports get promoted. Only 'supported' promotes;
        # nothing is ever closed here. Capped per run so the sweep's tail stays
        # bounded; the backlog drains through kb-verify.py.
        try:
            import _groundcheck
            _run_pass(s, "verified_promoted", _groundcheck.verify_pass)
        except Exception as e:
            _note_pass_failure(s, "verified_promoted", e)
    except Exception as e:
        # De import zelf faalde: geen enkele pass heeft gedraaid.
        _note_pass_failure(s, "maintenance", e)

    # Gedeeld current_focus-blok (TASK-201): geschreven waar al het andere
    # zware werk woont -- off de hot path, lokaal model, wholesale vervangen.
    # Fail-soft: een dood model laat het vorige blok staan.
    try:
        import _focus
        _run_pass(s, "focus_updated", lambda: int(_focus.update_focus()))
    except Exception as e:
        _note_pass_failure(s, "focus_updated", e)

    _write_heartbeat(s)
    return s


def run_sweep(max_transcripts: int = 10, max_chunks: int = MAX_CHUNKS,
              max_memories_per_transcript: int = MAX_MEMORIES_PER_TRANSCRIPT,
              ignore_watermark: bool = False,
              chunk_budget: int = CHUNK_BUDGET,
              time_budget: int = TIME_BUDGET_SEC,
              maintenance_only: bool = False) -> dict:
    """Draai een sweep, maar alleen als dit proces de single-flight lock krijgt.

    De sweep verwerft het slot zelf in plaats van aan te nemen dat een launcher
    dat deed. Drie aanroepers bestaan -- sweep-launch, /kennisbank:rebuild-memory
    en index-launch -- en twee daarvan slaan de launcher over. Zolang alleen de
    launcher verwierf, gaven die twee bij afloop een slot vrij dat ze nooit namen
    en verdween het slot van een sweep die nog draaide.

    Krijgt hij de lock niet, dan is er al een sweep bezig en is niets doen het
    juiste antwoord. De heartbeat blijft dan ongemoeid: die van de draaiende
    sweep is actueler dan een lege van deze.
    """
    with ss.sweep_lock() as owned:
        if not owned:
            return {"enabled": True, "skipped": "lock", "processed": 0,
                    "written": 0, "errors": 0}
        return _run_sweep_locked(
            max_transcripts=max_transcripts, max_chunks=max_chunks,
            max_memories_per_transcript=max_memories_per_transcript,
            ignore_watermark=ignore_watermark, chunk_budget=chunk_budget,
            time_budget=time_budget, maintenance_only=maintenance_only)


def main(argv=None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    if "--help" in argv or "-h" in argv:
        # Zonder deze tak viel --help door de hand-geparste argv heen en STARTTE
        # het script een echte sweep op de vault. "Wat doet dit ook alweer?" hoort
        # geen schrijfactie te zijn.
        print("Usage: memory-sweep.py [--max N] [--max-per-transcript N] [--all]\n"
              f"  --max                 transcripts per run (default {10})\n"
              f"  --max-per-transcript  memories per transcript "
              f"(default {MAX_MEMORIES_PER_TRANSCRIPT})\n"
              "  --all                 negeer de watermark en de caps; verwerk alles\n"
              "  --maintenance-only    geen transcripts, alleen de onderhoudspasses\n"
              "  (KB_SWEEP_SKIP_MAINTENANCE=1: alleen transcripts, geen passes)\n"
              f"\nChunks per transcript: {MAX_CHUNKS} (KB_SWEEP_MAX_CHUNKS)\n"
              f"Budget per run: {CHUNK_BUDGET} chunks (KB_SWEEP_CHUNK_BUDGET)")
        return 0
    mx = 10
    # De module-default, niet 20: anders overschrijft de CLI-tak stilzwijgend de
    # gemeten waarde, en sweep-launch.py start de sweep juist via de CLI.
    mm = MAX_MEMORIES_PER_TRANSCRIPT
    if "--max" in argv:
        try:
            mx = int(argv[argv.index("--max") + 1])
        except Exception:
            mx = 10
    if "--max-per-transcript" in argv:
        try:
            mm = int(argv[argv.index("--max-per-transcript") + 1])
        except Exception:
            mm = MAX_MEMORIES_PER_TRANSCRIPT
    ignore = "--all" in argv
    s = run_sweep(max_transcripts=mx, max_memories_per_transcript=mm,
                  ignore_watermark=ignore, maintenance_only="--maintenance-only" in argv)
    if s.get("skipped") == "lock":
        print("memory-sweep: overgeslagen, er draait al een sweep")
    elif s.get("enabled"):
        print(
            f"memory-sweep: {s['processed']} transcripts, {s['written']} geschreven "
            f"({s['current']} current, {s['unverified']} unverified), "
            f"{s['duplicates']} dup, {s['reconcile_noop']} noop, "
            f"{s['reconciled_superseded']} superseded-at-write, "
            f"{s['expired']} expired, {s['errors']} fouten"
        )
    else:
        print("memory-sweep: uitgeschakeld (memory_capture=false)")
    if "--maintenance-only" in argv and (s.get("model_unreachable") or s.get("errors")):
        print("memory-sweep: onderhoud niet compleet", file=sys.stderr)
        return MAINTENANCE_INCOMPLETE
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(f"memory-sweep: overgeslagen ({e})", file=sys.stderr)
        sys.exit(MAINTENANCE_INCOMPLETE if "--maintenance-only" in sys.argv else 0)
