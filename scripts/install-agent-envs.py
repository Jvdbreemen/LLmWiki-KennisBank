#!/usr/bin/env python3
"""Install and validate KennisBank integrations for local agent clients.

This helper is intentionally stdlib-only. setup.sh owns the vault scaffold and
Claude Code deploy; this script owns the cross-agent layer:

- Codex: command skills, compatibility prompts, AGENTS.md, one coordinated
  hook at session start and exit, prompt/tool hooks, and MCP config.
- OpenCode: skills, commands, AGENTS.md, plugin hook, MCP config.
- Hermes: MCP registration, namespaced skills, global instructions in SOUL.md.
- OMP: shared skills, MCP config, an always-apply instructions rule and the hook extension.
- Claude Code validation: verifies the files setup.sh installed.

All generated client config pins KENNISBANK_VAULT explicitly. That prevents a
non-default vault from silently falling back to ~/KennisBank in another agent.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 support.
    tomllib = None

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _copilot  # noqa: E402  (Copilot config layer, ADR-0003)
import _embeddings  # noqa: E402  (embed-model default, TASK-182)
import _frontmatter  # noqa: E402
import _hooks_manifest  # noqa: E402
import _omp  # noqa: E402  (OMP config layer)


AGENTS = ("claude", "codex", "opencode", "copilot", "hermes", "omp")
# The judge/extraction model every generated agent config pins. Defined once in
# _copilot.py (the only surface that must stay importable on its own) and aliased
# here so the four writers below cannot drift apart. See _llm.OLLAMA_DEFAULT_MODEL
# for why the size matters: it shares a GPU with the embedding model.
KB_LLM_MODEL_DEFAULT = _copilot.KB_LLM_MODEL_DEFAULT
# Same single-source rule for the embed model (TASK-182): the default lives in
# _embeddings; the writers below and the config fallback alias it so a future
# default flip cannot leave them drifting apart.
KB_EMBED_MODEL_DEFAULT = _embeddings.OLLAMA_DEFAULT_EMBED_MODEL
KB_START = "<!-- BEGIN LLmWiki-KennisBank -->"
KB_END = "<!-- END LLmWiki-KennisBank -->"

ROOT_COMMANDS = {
    "sessielog": "Create or update a KennisBank session log.",
    "wiki": "Compile raw sessions into wiki articles.",
    "intake": "Process files from the KennisBank inbox.",
    "stale": "Check for stale wiki articles.",
    "sessiestart": "Load KennisBank session-start context.",
    "import": "Import existing sessions or exports into KennisBank.",
    "reconcile": "Reconcile conflicting wiki information.",
    "uitdaag": "Challenge an idea using KennisBank context.",
    "brug": "Find bridges between KennisBank topics.",
    "weeklog": "Create a temporal activity week log with source references.",
    "timeline": "Create a chronological activity timeline.",
    "watdeedik": "Answer what you did on a date or during a period.",
    "destilleer": "Distill raw sessions into reusable knowledge.",
    "checkpoint": "Save, load or close a work-state checkpoint.",
    "kennisbank-upgrade": "Upgrade KennisBank tooling to the latest release.",
    "kennisbank-contribute": "Contribute local KennisBank tooling improvements upstream.",
}

NESTED_COMMAND_ALIASES = {
    "kennisbank/settings": "kennisbank-settings",
    "kennisbank/rebuild-index": "kennisbank-rebuild-index",
    "kennisbank/rebuild-memory": "kennisbank-rebuild-memory",
    "kennisbank/source-recall": "kennisbank-source-recall",
    "kennisbank/experience-recall": "kennisbank-experience-recall",
    "kennisbank/rebuild-source-index": "kennisbank-rebuild-source-index",
    "kennisbank/rebuild-experience": "kennisbank-rebuild-experience",
    "kennisbank/experience-proposal": "kennisbank-experience-proposal",
}

PROJECTION_COMMAND_ALIASES = (
    "kennisbank-source-recall",
    "kennisbank-experience-recall",
    "kennisbank-rebuild-source-index",
    "kennisbank-rebuild-experience",
    "kennisbank-experience-proposal",
)

MODEL_CHECK_TEXT = "KennisBank model smoke test. Antwoord exact met OK."
OPENROUTER_ENDPOINT = "https://openrouter.ai/api/v1"
OPENROUTER_DEFAULT_MODEL = "openai/gpt-5.2"


def _norm_path(raw: str | Path) -> Path:
    s = str(raw)
    if os.name == "nt":
        # Git Bash may pass /d/Users/... into native Python.
        m = re.match(r"^/([a-zA-Z])/(.*)$", s)
        if m:
            s = f"{m.group(1).upper()}:/{m.group(2)}"
    return Path(os.path.expanduser(os.path.expandvars(s)))


def _posix(p: Path) -> str:
    return str(p).replace("\\", "/")


def _is_windows_like() -> bool:
    return os.name == "nt" or sys.platform.startswith(("win", "msys", "cygwin"))


def _agent_python_argv() -> list[str]:
    return ["py", "-3"] if _is_windows_like() else ["python3"]


_MCP_SELECTION: list[str] | None = None
_MCP_PROBE = Path(__file__).with_name("_mcp_probe.py")


def _candidate_python_argv() -> list[list[str]]:
    candidates: list[list[str]] = []
    override = os.environ.get("KENNISBANK_PYTHON", "").strip()
    if override:
        try:
            candidates.append(shlex.split(override))
        except ValueError:
            candidates.append([override])
    if sys.executable:
        candidates.append([sys.executable])
    for env_name in ("VIRTUAL_ENV", "CONDA_PREFIX"):
        root = os.environ.get(env_name, "").strip()
        if root:
            name = "python.exe" if _is_windows_like() else "python"
            candidates.append([str(Path(root) / "bin" / name if not _is_windows_like()
                                   else Path(root) / name)])
    candidates.append(_agent_python_argv())
    if not _is_windows_like():
        candidates.append(["python"])
    unique: list[list[str]] = []
    seen: set[tuple[str, ...]] = set()
    for candidate in candidates:
        if not candidate:
            continue
        key = tuple(candidate)
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique


def _probe_python(argv: list[str], timeout: int | None = None) -> dict:
    timeout = timeout or _copilot.mcp_smoke_timeout()
    try:
        proc = subprocess.run(
            [*argv, str(_MCP_PROBE), "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError:
        return {"ok": False, "error_code": "interpreter_missing",
                "error": f"interpreter not found: {_shell_join(argv)}"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error_code": "probe_timeout",
                "error": f"runtime probe did not finish within {timeout}s: {_shell_join(argv)}"}
    output = (proc.stdout or "").strip().splitlines()
    try:
        result = json.loads(output[-1]) if output else {}
    except (ValueError, IndexError):
        result = {}
    if not isinstance(result, dict):
        result = {}
    if proc.returncode != 0 or not result.get("ok"):
        result.setdefault("ok", False)
        result.setdefault("error_code", "probe_failed")
        detail = result.get("error") or (proc.stderr or "").strip() or f"probe exit {proc.returncode}"
        result["error"] = detail
    result["argv"] = argv
    return result


def select_capable_interpreter(timeout: int | None = None) -> list[str]:
    """Select an interpreter that can import MCP and execute a vec0 query."""
    global _MCP_SELECTION
    if _MCP_SELECTION is not None:
        return list(_MCP_SELECTION)
    failures: list[str] = []
    for candidate in _candidate_python_argv():
        result = _probe_python(candidate, timeout=timeout)
        if result.get("ok"):
            _MCP_SELECTION = list(candidate)
            return list(_MCP_SELECTION)
        failures.append(
            f"{_shell_join(candidate)}: {result.get('error_code', 'probe_failed')}"
            f" ({result.get('error', 'onbekend')})"
        )
    attempted = ", ".join(_shell_join(c) for c in _candidate_python_argv())
    raise RuntimeError(
        "geen Python-interpreter kan zowel mcp als sqlite-vec/vec0 laden. "
        f"Pogingen: {attempted}. Details: {'; '.join(failures)}. "
        "Installeer in een geschikte virtual environment met "
        "`mcp==1.28.1` en `sqlite-vec==0.1.9`, en zet "
        "KENNISBANK_PYTHON naar die interpreter; voer daarna setup opnieuw uit."
    )


def _mcp_server_argv(vault: Path) -> list[str]:
    return [*select_capable_interpreter(), _posix(vault / ".claude" / "scripts" / "kb-mcp.py")]


def _shell_join(argv: list[str]) -> str:
    parts = []
    for arg in argv:
        s = str(arg)
        if _is_windows_like():
            if re.search(r'[\s"]', s):
                parts.append('"' + s.replace('"', '\\"') + '"')
            else:
                parts.append(s)
        else:
            parts.append(shlex.quote(s))
    return " ".join(parts)


def _home() -> Path:
    raw = os.environ.get("USERPROFILE") or os.environ.get("HOME") or str(Path.home())
    return _norm_path(raw)


def _codex_home() -> Path:
    # .strip() en de lege-check: os.environ.get met een default springt NIET in
    # bij een leeg gezette variabele, en _norm_path("") wordt Path(".") -- dan
    # schrijft setup de config in de werkmap. _copilot.py heeft deze guard al.
    raw = os.environ.get("CODEX_HOME", "").strip()
    return _norm_path(raw) if raw else _home() / ".codex"


def _opencode_home() -> Path:
    raw = os.environ.get("OPENCODE_CONFIG_DIR", "").strip()
    return _norm_path(raw) if raw else _home() / ".config" / "opencode"


def _hermes_home() -> Path:
    raw = os.environ.get("HERMES_HOME", "").strip()
    return _norm_path(raw) if raw else _home() / ".hermes"


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _copytree(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst, dirs_exist_ok=True)


def _replace_block(path: Path, block: str) -> bool:
    old = _read_text(path)
    pattern = re.compile(re.escape(KB_START) + r".*?" + re.escape(KB_END), re.S)
    if pattern.search(old):
        new = pattern.sub(lambda _m: block.strip(), old)
    else:
        sep = "\n\n" if old.strip() else ""
        new = old.rstrip() + sep + block.strip() + "\n"
    if new != old:
        _write_text(path, new)
        return True
    return False


def _agent_block(client: str, vault: Path) -> str:
    vault_s = _posix(vault)
    return f"""{KB_START}
# LLmWiki-KennisBank

This machine uses a non-default KennisBank vault:

`{vault_s}`

Operational rules:
- Always set or preserve `KENNISBANK_VAULT={vault_s}` for KennisBank scripts, hooks, MCP servers, skills, and commands.
- Do not use `C:\\Users\\rvdbr\\KennisBank` or `~/KennisBank` as the active vault on this machine unless the user explicitly changes the vault.
- Prefer the local KennisBank MCP server before external search when the task may depend on prior local knowledge.
- For an explicit question about what worked before, use reviewed `experience_recall` first; retrieve raw evidence with `source_recall` only on demand for verification or deeper support. Never turn either route into an automatic advisory.
- The local LLM backend is Ollama with `{KB_LLM_MODEL_DEFAULT}`; embeddings use `{KB_EMBED_MODEL_DEFAULT}` unless the vault config says otherwise.
- KennisBank hooks must fail open: missing Ollama, missing embeddings, or a script error may skip context injection, but must not block the agent.

Client: {client}
{KB_END}
"""


def _command_sources(repo: Path) -> list[tuple[str, Path, str]]:
    out: list[tuple[str, Path, str]] = []
    for stem, description in ROOT_COMMANDS.items():
        p = repo / "commands" / f"{stem}.md"
        if p.is_file():
            out.append((stem, p, description))
    for rel, alias in NESTED_COMMAND_ALIASES.items():
        p = repo / "commands" / f"{rel}.md"
        if p.is_file():
            out.append((alias, p, f"KennisBank command alias for {rel}."))
    return out


def _prompt_text(name: str, source: Path, description: str, target_agent: str) -> str:
    body = source.read_text(encoding="utf-8")
    return (
        "---\n"
        f"description: {description}\n"
        'argument-hint: "[ARGUMENTS]"\n'
        "---\n\n"
        f"Je voert de KennisBank-workflow `{name}` uit voor {target_agent}.\n"
        "Gebruik de actieve KENNISBANK_VAULT uit de agentconfig; val niet terug op "
        "`~/KennisBank` als die env-var bestaat.\n\n"
        f"{body.rstrip()}\n"
    )


def _command_skill_text(name: str, source: Path, description: str) -> str:
    """Render one Claude command as a cross-client, user-invocable skill."""
    body = source.read_text(encoding="utf-8")
    return (
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        'argument-hint: "[ARGUMENTS]"\n'
        "---\n\n"
        f"Run the KennisBank `{name}` workflow for the active coding agent.\n"
        "Use the active KENNISBANK_VAULT from the agent configuration; do not "
        "fall back to `~/KennisBank` when that environment variable exists.\n\n"
        f"{body.rstrip()}\n"
    )


def _install_shared_skills(repo: Path, skills_root: Path) -> list[Path]:
    installed = []
    src_root = repo / "skills"
    if not src_root.is_dir():
        return installed
    for sdir in sorted(src_root.iterdir()):
        if not (sdir / "SKILL.md").is_file():
            continue
        dst = skills_root / sdir.name
        _copytree(sdir, dst)
        installed.append(dst / "SKILL.md")
    return installed


def _install_command_skills(repo: Path, skills_root: Path) -> list[Path]:
    """Install command workflows as native Codex/Copilot skills.

    A hand-authored skill wins over a generated command skill with the same
    name so packaged scripts and richer instructions are never overwritten.
    """
    installed = []
    authored = {
        p.name
        for p in (repo / "skills").iterdir()
        if p.is_dir() and (p / "SKILL.md").is_file()
    } if (repo / "skills").is_dir() else set()
    for name, source, description in _command_sources(repo):
        if name in authored:
            continue
        dst = skills_root / name / "SKILL.md"
        _write_text(dst, _command_skill_text(name, source, description))
        installed.append(dst)
    return installed


def _soul_block(vault: Path) -> str:
    vault_s = _posix(vault)
    return f"""{KB_START}
# LLmWiki-KennisBank

Active vault: `{vault_s}`

Operational rules:
- Use `KENNISBANK_VAULT={vault_s}` for every KennisBank script, hook, MCP server, skill, and command on this machine.
- Never let a KennisBank tool resolve a different vault path than the one above, and never fall back to a product default.
- Prefer the local KennisBank MCP server before external search when the task may depend on prior local knowledge.
- For an explicit question about what worked before, use reviewed `experience_recall` first; retrieve raw evidence with `source_recall` only on demand for verification or deeper support. Never turn either route into an automatic advisory.
- If a reusable fact, preference, procedure, or decision appears during the session, capture it.
- The KennisBank vault is local-only: nothing leaves this machine unless the user explicitly chooses a cloud backend.
- Entry points: `/sessiestart` to load session-start context, `/sessielog` to create or update the session log.

{KB_END}
"""


def _install_soul_block(hermes_home: Path, vault: Path) -> dict:
    """Append or replace a marker-delimited KennisBank block in SOUL.md.

    Text outside the markers is never modified. A backup is written once before
    the first edit.
    """
    path = hermes_home / "SOUL.md"
    block = _soul_block(vault)
    old = _read_text(path)
    result: dict = {"path": str(path), "changed": False, "backup": None}

    if old.strip() and not any(path.parent.glob("SOUL.md.kennisbank-backup-*")):
        backup = path.parent / f"SOUL.md.kennisbank-backup-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
        _write_text(backup, old)
        result["backup"] = str(backup)

    pattern = re.compile(re.escape(KB_START) + r".*?" + re.escape(KB_END), re.S)
    if pattern.search(old):
        new = pattern.sub(lambda _m: block.strip(), old)
    else:
        sep = "\n\n" if old.strip() else ""
        new = old.rstrip() + sep + block.strip() + "\n"

    if new != old:
        _write_text(path, new)
        result["changed"] = True
    return result


def _hermes_foreign_skill_names(hermes_home: Path, namespace: str) -> dict[str, Path]:
    """Map skill name -> SKILL.md for every Hermes skill outside *namespace*.

    Hermes registers only the first skill it scans for a given name, so a copy
    we deploy under *namespace* would be a shadowed duplicate: present on disk,
    silently ignored, and confusing on the next upgrade.
    """
    found: dict[str, Path] = {}
    root = hermes_home / "skills"
    if not root.is_dir():
        return found
    for sibling in sorted(root.iterdir()):
        if not sibling.is_dir() or sibling.name == namespace:
            continue
        for skill_dir in sorted(sibling.iterdir()):
            other = skill_dir / "SKILL.md"
            if not other.is_file():
                continue
            data, _body = _frontmatter.parse_frontmatter(other.read_text(encoding="utf-8"))
            name = str(data.get("name", "")).strip()
            if name:
                found.setdefault(name, other)
    return found


def _install_hermes_skills(repo: Path, hermes_home: Path) -> tuple[list[Path], list[str]]:
    """Deploy repo skills into a namespaced Hermes skills directory.

    Returns (installed SKILL.md paths, warnings). A skill whose ``name`` already
    exists elsewhere in the Hermes skills tree is skipped and reported: the
    user's own skill keeps winning, and the repository copy is neither deployed
    nor left behind from an earlier install.
    """
    installed: list[Path] = []
    warnings: list[str] = []
    src_root = repo / "skills"
    if not src_root.is_dir():
        return installed, warnings

    namespace = "kennisbank"
    dst_root = hermes_home / "skills" / namespace
    dst_root.mkdir(parents=True, exist_ok=True)
    foreign = _hermes_foreign_skill_names(hermes_home, namespace)

    for sdir in sorted(src_root.iterdir()):
        src_skill = sdir / "SKILL.md"
        if not src_skill.is_file():
            continue
        data, _body = _frontmatter.parse_frontmatter(src_skill.read_text(encoding="utf-8"))
        name = str(data.get("name", "")).strip()
        dst = dst_root / sdir.name
        if name and name in foreign:
            warnings.append(
                f"Hermes skill name collision: '{name}' already exists at {foreign[name]}; "
                f"keeping that one and skipping the repository copy. Delete the existing "
                f"skill and re-run to switch to the repository version."
            )
            if dst.is_dir():
                shutil.rmtree(dst)
            continue
        _copytree(sdir, dst)
        installed.append(dst / "SKILL.md")

    # Validate frontmatter for every deployed skill.
    for path in installed:
        data, _body = _frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
        if not data.get("name"):
            warnings.append(f"Hermes skill missing frontmatter name: {path}")
        if not data.get("description"):
            warnings.append(f"Hermes skill missing frontmatter description: {path}")

    return installed, warnings


def install_codex(repo: Path, vault: Path) -> dict:
    codex = _codex_home()
    shared_skills = _home() / ".agents" / "skills"
    prompts = codex / "prompts"

    skills = _install_shared_skills(repo, shared_skills)
    skills.extend(_install_command_skills(repo, shared_skills))
    written_prompts = []
    for name, source, desc in _command_sources(repo):
        dst = prompts / f"{name}.md"
        _write_text(dst, _prompt_text(name, source, desc, "Codex"))
        written_prompts.append(dst)

    _replace_block(codex / "AGENTS.md", _agent_block("Codex", vault))
    _ensure_codex_hooks(codex / "hooks.json", vault)
    _ensure_codex_mcp(codex / "config.toml", vault)
    return {
        "skills": [str(p) for p in skills],
        "prompts": [str(p) for p in written_prompts],
        "agents_md": str(codex / "AGENTS.md"),
        "hooks": str(codex / "hooks.json"),
        "mcp": str(codex / "config.toml"),
    }


def _codex_command(script: str, vault: Path, event: str) -> str:
    script_path = vault / ".claude" / "scripts" / script
    argv = [*_agent_python_argv()]
    if script in {"kb-session-start.py", "kb-session-end.py"}:
        argv.extend([_posix(script_path), "--client", "codex"])
    elif script in _hooks_manifest.SILENT_HOOK_SCRIPTS:
        argv.extend([
            _posix(vault / ".claude" / "scripts" / "quiet-hook.py"),
            "--client",
            "codex",
            "--event",
            event,
            _posix(script_path),
        ])
    else:
        argv.append(_posix(script_path))
    return _shell_join(argv)


def _hook_group(
    script: str,
    vault: Path,
    event: str,
    matcher: str | None = None,
    timeout: int = 60,
) -> dict:
    group: dict = {
        "hooks": [{
            "type": "command",
            "command": _codex_command(script, vault, event),
            "timeout": timeout,
        }]
    }
    if matcher:
        group["matcher"] = matcher
    return group


def _ensure_codex_hooks(path: Path, vault: Path) -> None:
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
        if not isinstance(data, dict):
            raise ValueError(f"{path} must contain a JSON object")
    else:
        data = {}
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"{path}: hooks must be an object")

    session_groups = hooks.get("SessionStart")
    if isinstance(session_groups, list):
        kept_groups = []
        coordinator_seen = False
        for group in session_groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                kept_groups.append(group)
                continue
            entries = []
            for entry in group["hooks"]:
                command = str(entry.get("command", "")) if isinstance(entry, dict) else ""
                if any(
                    script in command
                    for script in _hooks_manifest.LEGACY_SESSION_START_SCRIPTS
                ):
                    continue
                if "kb-session-start.py" in command:
                    if coordinator_seen:
                        continue
                    coordinator_seen = True
                entries.append(entry)
            if entries:
                updated = dict(group)
                updated["hooks"] = entries
                kept_groups.append(updated)
        hooks["SessionStart"] = kept_groups

    stop_groups = hooks.get("Stop")
    if isinstance(stop_groups, list):
        kept_groups = []
        coordinator_seen = False
        for group in stop_groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                kept_groups.append(group)
                continue
            entries = []
            for entry in group["hooks"]:
                command = str(entry.get("command", "")) if isinstance(entry, dict) else ""
                if any(
                    script in command
                    for script in _hooks_manifest.LEGACY_SESSION_END_SCRIPTS
                ):
                    continue
                if "kb-session-end.py" in command:
                    if coordinator_seen:
                        continue
                    coordinator_seen = True
                entries.append(entry)
            if entries:
                updated = dict(group)
                updated["hooks"] = entries
                kept_groups.append(updated)
        hooks["Stop"] = kept_groups

    # Plafonds komen uit _hooks_manifest.TIMEOUTS: één bron voor alle clients.
    _t = _hooks_manifest.timeout
    desired = {
        "SessionStart": [
            ("kb-session-start.py", "startup|resume|clear|compact",
             _t("kb-session-start.py")),
        ],
        "UserPromptSubmit": [
            ("kb-retrieve.py", None, _t("kb-retrieve.py")),
        ],
        "Stop": [
            ("kb-session-end.py", None, _t("kb-session-end.py")),
        ],
        "PreToolUse": [
            ("kb-presearch.py", "web|web_search|WebSearch|WebFetch",
             _t("kb-presearch.py")),
        ],
    }
    for event, specs in desired.items():
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise ValueError(f"{path}: hooks.{event} must be a list")
        for script, matcher, timeout in specs:
            command = _codex_command(script, vault, event)
            found = False
            for group in groups:
                if not isinstance(group, dict):
                    continue
                for hook in group.get("hooks", []):
                    if isinstance(hook, dict) and script in str(hook.get("command", "")):
                        hook["command"] = command
                        hook.setdefault("type", "command")
                        hook["timeout"] = timeout
                        hook.pop("statusMessage", None)
                        if matcher:
                            group["matcher"] = matcher
                        found = True
            if not found:
                groups.append(_hook_group(
                    script,
                    vault,
                    event,
                    matcher=matcher,
                    timeout=timeout,
                ))
    _write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _is_kennisbank_hook_command(command: str) -> bool:
    normalized = str(command).replace("\\", "/").lower()
    if ".claude/scripts/" not in normalized:
        return False
    scripts = {script.lower() for _, script, _ in _hooks_manifest.hooks()}
    scripts.update(script.lower() for script in _hooks_manifest.LEGACY_SESSION_START_SCRIPTS)
    scripts.update(script.lower() for script in _hooks_manifest.LEGACY_SESSION_END_SCRIPTS)
    scripts.update({"import-copilot.py", "kb-copilot-capture.py"})
    return any(f"/{script}" in normalized for script in scripts)


def _toml_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _ensure_codex_mcp(path: Path, vault: Path) -> None:
    text = _read_text(path)
    argv = _mcp_server_argv(vault)
    args = ", ".join(_toml_quote(a) for a in argv[1:])
    block = f"""
[mcp_servers.kennisbank]
command = {_toml_quote(argv[0])}
args = [{args}]

[mcp_servers.kennisbank.env]
KB_LLM_ENDPOINT = "http://localhost:11434"
KB_LLM_MODEL = "{KB_LLM_MODEL_DEFAULT}"
KB_LLM_PROVIDERS = "ollama"
KENNISBANK_VAULT = "{_posix(vault)}"
""".strip()
    pattern = re.compile(
        r"\n?\[mcp_servers\.kennisbank\]\n.*?(?=\n\[(?!mcp_servers\.kennisbank(?:\.|\]))|\Z)",
        re.S,
    )
    if "[mcp_servers.kennisbank]" in text:
        new = pattern.sub(lambda _m: "\n" + block + "\n", text)
    else:
        new = text.rstrip() + "\n\n" + block + "\n"
    _write_text(path, new)


def install_opencode(repo: Path, vault: Path) -> dict:
    cfg = _opencode_home()
    shared_skills = _home() / ".agents" / "skills"
    commands = cfg / "commands"
    plugins = cfg / "plugins"

    skills = _install_shared_skills(repo, shared_skills)
    written_commands = []
    for name, source, desc in _command_sources(repo):
        dst = commands / f"{name}.md"
        _write_text(dst, _prompt_text(name, source, desc, "OpenCode"))
        written_commands.append(dst)

    _replace_block(cfg / "AGENTS.md", _agent_block("OpenCode", vault))
    plugin = _write_opencode_plugin(plugins / "kennisbank.js", vault)
    config = _ensure_opencode_config(_opencode_config_path(cfg), vault, plugin)
    return {
        "skills": [str(p) for p in skills],
        "commands": [str(p) for p in written_commands],
        "agents_md": str(cfg / "AGENTS.md"),
        "plugin": str(plugin),
        "mcp": str(config),
    }


OPENCODE_PLUGIN_TEMPLATE = r"""// Generated by LLmWiki-KennisBank. OpenCode lifecycle hook adapter.
// Maps OpenCode events onto the vault's KennisBank Python hooks:
//   chat.message / system.transform      -> kb-session-start.py + kb-retrieve.py
//   tool.execute.before (web tools)      -> kb-presearch.py
//   experimental.session.compacting      -> kb-checkpoint.py
//   event session.deleted                -> kb-session-end.py
//   event session.idle                   -> background index/notification jobs
// Every handler is fail-open and bounded; Python remains the single implementation.
import fs from "node:fs";
import path from "node:path";

const vault = __VAULT__;
const scripts = __SCRIPTS__;
const python = __PYTHON__;
const HOOK_ENV = {
  ...process.env,
  KENNISBANK_VAULT: vault,
  KB_LLM_PROVIDERS: process.env.KB_LLM_PROVIDERS || "ollama",
  KB_LLM_MODEL: process.env.KB_LLM_MODEL || __LLM_MODEL__,
  KB_LLM_ENDPOINT: process.env.KB_LLM_ENDPOINT || "http://localhost:11434",
};
const CONTEXT_MARKER = "<kennisbank-context>";
const SYSTEM_MARKER = "<kennisbank-instructions>";
const MAX_CONTEXT_CHARS = 12000;
const MAX_INPUT_CHARS = 8000;
const MAX_OUTPUT_CHARS = 65536;
const EMPTY = Object.freeze({ context: "", denied: false, reason: "" });
const WEB_TOOLS = {
  websearch: "WebSearch",
  search: "WebSearch",
  web_search: "WebSearch",
  webfetch: "WebFetch",
  fetch: "WebFetch",
  web_fetch: "WebFetch",
  web_extract: "WebFetch",
};
const MAINTENANCE = [
  "build-embed-index.py",
  "build-kb-index.py",
  "build-activity-index.py",
  "sweep-launch.py",
  "memory-notify.py",
  "distill-notify.py",
];

function bounded(value, limit) {
  return typeof value === "string" ? value.slice(0, limit) : "";
}

function partsText(parts) {
  if (!Array.isArray(parts)) return "";
  return parts
    .filter((part) => part && typeof part === "object" && part.type === "text")
    .map((part) => String(part.text || ""))
    .join("\n");
}

function isPaused(component) {
  const raw = String(process.env.KENNISBANK_PAUSED || "").trim().toLowerCase();
  if (raw && !["0", "false", "no", "off"].includes(raw)) {
    if (["1", "true", "yes", "on", "all"].includes(raw)) return true;
    const comps = raw.split(",").map((s) => s.trim());
    if (comps.includes(component) || comps.includes("all")) return true;
  }
  try {
    const data = JSON.parse(fs.readFileSync(path.join(vault, ".claude", "kb-pause.json"), "utf8"));
    const now = Date.now() / 1000;
    for (const entry of data.pauses || []) {
      if ((entry.until || 0) <= now) continue;
      const comps = Array.isArray(entry.components) && entry.components.length ? entry.components : ["all"];
      if (comps.includes("all") || comps.includes(component)) return true;
    }
  } catch {
    // no pause file
  }
  return false;
}

function instructions() {
  return `${SYSTEM_MARKER}
KennisBank is active for this OpenCode project (vault: ${vault}).
Use the kennisbank MCP tools (recall, source_recall, experience_recall,
what_did_i_do, timeline, weeklog, topic_timeline) before external search when a
task may depend on prior local knowledge. Workflows are skills such as
sessiestart and sessielog. Hooks are advisory and fail-open.
</${SYSTEM_MARKER}>`;
}

function parseHookOutput(raw) {
  for (const line of raw.slice(0, MAX_OUTPUT_CHARS).split(/\r?\n/).filter(Boolean)) {
    try {
      const value = JSON.parse(line);
      const specific = value.hookSpecificOutput && typeof value.hookSpecificOutput === "object" ? value.hookSpecificOutput : {};
      const context = bounded(specific.additionalContext ?? value.additionalContext ?? "", MAX_CONTEXT_CHARS);
      const denied = specific.permissionDecision === "deny";
      const reason = bounded(specific.permissionDecisionReason || context, MAX_CONTEXT_CHARS);
      if (context || denied) return { context, denied, reason };
    } catch {
      // ignore malformed output
    }
  }
  return EMPTY;
}

async function runHook(scriptName, payload, timeoutMs, extraArgs = []) {
  const script = path.join(scripts, scriptName);
  if (!fs.existsSync(script)) return EMPTY;
  let child;
  try {
    child = Bun.spawn([...python, script, ...extraArgs], {
      cwd: process.cwd(),
      stdin: "pipe",
      stdout: "pipe",
      stderr: "ignore",
      env: HOOK_ENV,
    });
    child.stdin.write(JSON.stringify(payload));
    child.stdin.end();
  } catch {
    return EMPTY;
  }
  let timer;
  try {
    const done = Promise.all([
      new Response(child.stdout).text().catch(() => ""),
      child.exited.catch(() => -1),
    ]).then(([output, exitCode]) => ({ output, exitCode, timedOut: false }));
    const timeout = new Promise((resolve) => {
      timer = setTimeout(() => resolve({ output: "", exitCode: -1, timedOut: true }), timeoutMs);
    });
    const result = await Promise.race([done, timeout]);
    if (timer) clearTimeout(timer);
    if (result.timedOut) {
      try { child.kill(); } catch { /* fail open */ }
      return EMPTY;
    }
    if (result.exitCode !== 0) return EMPTY;
    return parseHookOutput(result.output);
  } catch {
    return EMPTY;
  }
}

async function runScript(scriptName, timeoutMs = 120000) {
  const script = path.join(scripts, scriptName);
  if (!fs.existsSync(script)) return;
  try {
    const child = Bun.spawn([...python, script], {
      cwd: process.cwd(),
      stdin: "ignore",
      stdout: "ignore",
      stderr: "ignore",
      env: HOOK_ENV,
    });
    let timer;
    await Promise.race([
      child.exited.catch(() => -1),
      new Promise((resolve) => {
        timer = setTimeout(() => {
          try { child.kill(); } catch { /* fail open */ }
          resolve(-1);
        }, timeoutMs);
      }),
    ]);
    if (timer) clearTimeout(timer);
  } catch {
    // fail open
  }
}

export default async function KennisBankPlugin(input = {}) {
  const directory = input.directory || process.cwd();
  const REGISTRY = Symbol.for("kennisbank.opencode.instances");
  const registry = (globalThis[REGISTRY] ||= new Map());
  const token = {};
  registry.set(directory, [...(registry.get(directory) || []), token]);
  const active = () => (registry.get(directory) || []).at(-1) === token;

  const sessions = new Map();
  const stateFor = (id) => {
    const key = id || "__workspace__";
    let state = sessions.get(key);
    if (!state) {
      state = { started: false, pending: [] };
      sessions.set(key, state);
    }
    return state;
  };
  const queue = (id, text) => {
    if (!text) return;
    stateFor(id).pending.push(text);
  };
  async function ensureSession(id) {
    const state = stateFor(id);
    if (state.started) return;
    state.started = true;
    const base = { hook_event_name: "SessionStart", session_id: id, cwd: directory, source: "startup" };
    const [recover, start] = await Promise.all([
      runHook("kb-session-end-recover.py", base, 10000, ["--client", "opencode", "--emit-context"]),
      runHook("kb-session-start.py", base, 25000, ["--client", "opencode"]),
    ]);
    queue(id, recover.context);
    queue(id, start.context);
  }

  const hooks = {
    "shell.env": async (_hookInput, output) => {
      if (output && output.env) output.env.KENNISBANK_VAULT = vault;
      return undefined;
    },

    "chat.message": async (hookInput = {}, output = {}) => {
      const id = hookInput.sessionID;
      const prompt = partsText(output.parts).slice(0, MAX_INPUT_CHARS).trim();
      if (!prompt) return undefined;
      await ensureSession(id);
      if (isPaused("retrieve")) return undefined;
      const result = await runHook(
        "kb-retrieve.py",
        { hook_event_name: "UserPromptSubmit", session_id: id, cwd: directory, prompt },
        8000,
      );
      queue(id, result.context);
      return undefined;
    },

    "experimental.chat.system.transform": async (hookInput = {}, output = {}) => {
      const system = Array.isArray(output.system) ? output.system : (output.system = []);
      if (!system.some((item) => typeof item === "string" && item.includes(SYSTEM_MARKER))) {
        system.push(instructions());
      }
      const state = stateFor(hookInput.sessionID);
      if (state.pending.length) {
        const text = state.pending.join("\n\n").slice(0, MAX_CONTEXT_CHARS);
        state.pending = [];
        system.push(`${CONTEXT_MARKER}\n${text}\n</kennisbank-context>`);
      }
      return undefined;
    },

    "experimental.session.compacting": async (hookInput = {}, output = {}) => {
      const context = Array.isArray(output.context) ? output.context : (output.context = []);
      const result = await runHook(
        "kb-checkpoint.py",
        { hook_event_name: "PreCompact", session_id: hookInput.sessionID, cwd: directory, source: "compact" },
        8000,
      );
      if (result.context) context.push(`${CONTEXT_MARKER}\n${result.context}\n</kennisbank-context>`);
      return undefined;
    },

    "tool.execute.before": async (hookInput = {}, output = {}) => {
      const tool = String(hookInput.tool || "").toLowerCase().replace(/[^a-z0-9_]/g, "");
      const claudeTool = WEB_TOOLS[tool];
      if (!claudeTool || isPaused("retrieve")) return undefined;
      const args = output && output.args && typeof output.args === "object" ? output.args : {};
      const toolInput =
        claudeTool === "WebSearch"
          ? { query: bounded(args.query ?? args.q ?? "", MAX_INPUT_CHARS) }
          : {
              url: bounded(args.url ?? args.uri ?? "", MAX_INPUT_CHARS),
              prompt: bounded(args.prompt ?? args.query ?? "", MAX_INPUT_CHARS),
            };
      const result = await runHook(
        "kb-presearch.py",
        {
          hook_event_name: "PreToolUse",
          session_id: hookInput.sessionID,
          cwd: directory,
          tool_name: claudeTool,
          tool_input: toolInput,
        },
        8000,
      );
      if (result.denied) throw new Error(result.reason || "KennisBank denied this tool call.");
      queue(hookInput.sessionID, result.context);
      return undefined;
    },

    event: async ({ event } = {}) => {
      const data = event || {};
      const properties = data.properties && typeof data.properties === "object" ? data.properties : {};
      const id = properties.sessionID || properties.session_id || properties.info?.id;
      if (data.type === "session.created" && typeof id === "string") stateFor(id);
      if (data.type === "session.deleted" && typeof id === "string") {
        if (!isPaused("maintenance")) {
          await runHook(
            "kb-session-end.py",
            { hook_event_name: "SessionEnd", session_id: id, cwd: directory, reason: "deleted" },
            25000,
            ["--client", "opencode"],
          );
        }
        sessions.delete(id);
      }
      if (data.type === "session.idle" && !isPaused("maintenance")) {
        for (const script of MAINTENANCE) await runScript(script);
      }
      return undefined;
    },
  };

  const guarded = {};
  for (const [name, handler] of Object.entries(hooks)) {
    guarded[name] = async (...args) => {
      if (!active()) return undefined;
      try {
        return await handler(...args);
      } catch {
        return undefined;
      }
    };
  }
  guarded.dispose = async () => {
    const remaining = (registry.get(directory) || []).filter((entry) => entry !== token);
    if (remaining.length) registry.set(directory, remaining);
    else registry.delete(directory);
    sessions.clear();
  };
  return guarded;
}
"""


def _strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments outside strings so json.loads can read jsonc."""
    out = []
    i = 0
    in_str = False
    esc = False
    while i < len(text):
        ch = text[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < len(text) and text[i + 1] == "/":
            while i < len(text) and text[i] not in "\r\n":
                i += 1
            continue
        if ch == "/" and i + 1 < len(text) and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            i = len(text) if end == -1 else end + 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _opencode_config_path(cfg: Path) -> Path:
    for name in ("opencode.json", "opencode.jsonc"):
        candidate = cfg / name
        if candidate.is_file():
            return candidate
    return cfg / "opencode.json"


def _write_opencode_plugin(path: Path, vault: Path) -> Path:
    python_argv = _mcp_server_argv(vault)[:-1]
    text = (
        OPENCODE_PLUGIN_TEMPLATE
        .replace("__VAULT__", json.dumps(_posix(vault)))
        .replace("__SCRIPTS__", json.dumps(_posix(vault / ".claude" / "scripts")))
        .replace("__PYTHON__", json.dumps(python_argv))
        .replace("__LLM_MODEL__", json.dumps(KB_LLM_MODEL_DEFAULT))
    )
    _write_text(path, text)
    return path


def _ensure_opencode_config(path: Path, vault: Path, plugin: Path) -> Path:
    if path.exists():
        try:
            data = json.loads(_strip_jsonc(path.read_text(encoding="utf-8")) or "{}")
        except ValueError as exc:
            raise ValueError(f"{path} is not valid json/jsonc: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"{path} must contain a JSON object")
    else:
        data = {}
    data.setdefault("$schema", "https://opencode.ai/config.json")
    data["autoupdate"] = False
    data.setdefault("mcp", {})
    data["mcp"]["kennisbank"] = {
        "type": "local",
        "enabled": True,
        "command": _mcp_server_argv(vault),
        "environment": {
            "KENNISBANK_VAULT": _posix(vault),
            "KB_LLM_PROVIDERS": "ollama",
            "KB_LLM_MODEL": KB_LLM_MODEL_DEFAULT,
            "KB_LLM_ENDPOINT": "http://localhost:11434",
        },
    }
    data.setdefault("permission", {})
    data["permission"].setdefault("skill", {})
    for skill in ("autoresearch", "kennisbank-upgrade", "kennisbank-contribute"):
        data["permission"]["skill"].setdefault(skill, "allow")
    _write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return path


def _has_hermes_mcp_config(config_path: Path) -> bool:
    """Return True when config.yaml has an mcp_servers.kennisbank entry.

    Line scan instead of one large regex: the regex backtracked for minutes on
    a realistic multi-thousand-line Hermes config.yaml.
    """
    text = _read_text(config_path)
    if not text:
        return False
    in_mcp = False
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            in_mcp = line.strip() == "mcp_servers:" or line.strip().startswith("mcp_servers:")
            continue
        if in_mcp and line.strip().split(":", 1)[0] == "kennisbank":
            return True
    return False


def _hermes_plugin_dir(hermes_home: Path) -> Path:
    return hermes_home / "plugins" / "kennisbank"


def _install_hermes_plugin(repo: Path, hermes_home: Path, interpreter: "list[str] | None" = None) -> Path:
    """Copy the native Hermes hook plugin into $HERMES_HOME/plugins/kennisbank."""
    src = repo / "hermes"
    dst = _hermes_plugin_dir(hermes_home)
    dst.mkdir(parents=True, exist_ok=True)
    for name in ("plugin.yaml", "__init__.py"):
        source = src / name
        if source.is_file():
            _write_text(dst / name, source.read_text(encoding="utf-8"))
    if interpreter:
        _write_text(dst / "python.txt", _shell_join(interpreter) + "\n")
    return dst


def _migrate_hermes_legacy_hooks(config_path: Path) -> "str | None":
    """Remove the legacy KennisBank shell hook that the plugin now replaces.

    Only the exact pre_llm_call list consisting solely of a command containing
    ``kb-recall-hermes.py`` is removed. Unrelated user hooks are preserved and
    the config is backed up first. Returns the backup path when it changed.
    """
    text = _read_text(config_path)
    if not text or "kb-recall-hermes.py" not in text:
        return None
    pattern = re.compile(r"^  pre_llm_call:\n(?:^    .*\n)+", re.M)
    match = pattern.search(text)
    if not match:
        return None
    block = match.group(0)
    if block.count("- command:") != 1 or "kb-recall-hermes.py" not in block:
        return None
    new = text[:match.start()] + text[match.end():]
    if re.search(r"^hooks:\s*\n(?=\S|\Z)", new, re.M):
        new = re.sub(r"^hooks:\s*\n(?=\S|\Z)", "hooks: {}\n", new, count=1, flags=re.M)
    if new == text:
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = config_path.with_name(config_path.name + f".bak-{stamp}")
    try:
        backup.write_text(text, encoding="utf-8")
    except OSError:
        backup = None
    _write_text(config_path, new)
    return str(backup) if backup else ""


def install_hermes(repo: Path, vault: Path) -> dict:
    """Install the KennisBank integration for Hermes.

    Registers the stdio MCP server with `hermes mcp add`, using an interpreter
    that can load sqlite-vec/vec0. Never writes config.yaml by hand.
    """
    hermes_home = _hermes_home()
    config_path = hermes_home / "config.yaml"
    result: dict = {
        "hermes_home": str(hermes_home),
        "config_path": str(config_path),
    }

    installed_skills, skill_warnings = _install_hermes_skills(repo, hermes_home)
    result["skills"] = [str(p) for p in installed_skills]
    result["warnings"] = skill_warnings

    soul = _install_soul_block(hermes_home, vault)
    result["soul_md"] = soul["path"]
    result["soul_changed"] = soul["changed"]
    if soul.get("backup"):
        result["soul_backup"] = soul["backup"]

    plugin_dir = _install_hermes_plugin(repo, hermes_home)
    result["plugin"] = str(plugin_dir)

    hermes_bin = shutil.which("hermes")
    if hermes_bin is None:
        result["completed"] = False
        result["error"] = (
            "hermes binary not found on PATH; install Hermes first. "
            "Once installed, re-run: bash setup.sh --agents hermes"
        )
        return result

    try:
        interpreter = select_capable_interpreter()
    except RuntimeError as exc:
        result["completed"] = False
        result["error"] = str(exc)
        return result
    _install_hermes_plugin(repo, hermes_home, interpreter=interpreter)
    migrated = _migrate_hermes_legacy_hooks(config_path)
    if migrated is not None:
        result["legacy_hooks_migrated"] = migrated or "removed"

    vault_s = _posix(vault)
    env = {
        "KENNISBANK_VAULT": vault_s,
        "KB_LLM_PROVIDERS": "ollama",
        "KB_LLM_MODEL": KB_LLM_MODEL_DEFAULT,
        "KB_LLM_ENDPOINT": "http://localhost:11434",
    }
    server_config = {
        "command": interpreter[0],
        "args": [*interpreter[1:], _posix(vault / ".claude" / "scripts" / "kb-mcp.py")],
        "env": env,
        "connect_timeout": 60.0,
        "enabled": True,
    }

    proc_env = dict(os.environ)
    proc_env["HERMES_HOME"] = str(hermes_home)
    proc_env.update(env)
    config_argv = [
        hermes_bin,
        "config",
        "set",
        "mcp_servers.kennisbank",
        json.dumps(server_config, separators=(",", ":")),
    ]
    try:
        proc = subprocess.run(
            config_argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=proc_env,
            timeout=120,
        )
    except FileNotFoundError:
        result["completed"] = False
        result["error"] = f"hermes binary not found: {hermes_bin}"
        return result
    except subprocess.TimeoutExpired:
        result["completed"] = False
        result["error"] = "hermes config set timed out after 120s"
        return result

    result["command"] = _shell_join(config_argv)
    if proc.returncode != 0:
        result["completed"] = False
        detail = "\n".join(x for x in ((proc.stderr or "").strip(), (proc.stdout or "").strip()) if x)
        if len(detail) > 1200:
            detail = detail[:1200] + "..."
        result["error"] = f"hermes config set failed: {detail}"
        return result

    try:
        enable = subprocess.run(
            [hermes_bin, "plugins", "enable", "--no-allow-tool-override", "kennisbank"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=proc_env,
            timeout=60,
        )
        result["plugin_enabled"] = enable.returncode == 0
        if enable.returncode != 0:
            detail = (enable.stderr or enable.stdout or "").strip()[:400]
            result.setdefault("warnings", []).append(f"hermes plugins enable kennisbank failed: {detail}")
    except (OSError, subprocess.SubprocessError) as exc:
        result["plugin_enabled"] = False
        result.setdefault("warnings", []).append(f"hermes plugins enable kennisbank failed: {exc}")

    result["completed"] = True
    return result


def validate_hermes(vault: Path, selected: bool = True) -> list[str]:
    """Validate the Hermes MCP registration and enabled native plugin."""
    hermes_home = _hermes_home()
    config_path = hermes_home / "config.yaml"
    if not config_path.is_file():
        if not selected:
            return []
        return [f"missing Hermes config: {config_path}"]
    if not _has_hermes_mcp_config(config_path):
        if not selected:
            return []
        return [f"Hermes config lacks mcp_servers.kennisbank: {config_path}"]
    plugin_dir = _hermes_plugin_dir(hermes_home)
    missing_plugin = [name for name in ("plugin.yaml", "__init__.py") if not (plugin_dir / name).is_file()]
    if missing_plugin:
        if not selected:
            return []
        return [f"Hermes KennisBank plugin missing files: {', '.join(missing_plugin)} in {plugin_dir}"]

    # The Hermes CLI can spawn grandchildren that keep captured pipes open
    # (observed hanging from Python on Windows), so validation stays read-only
    # and file-based: config + plugin files were checked above.
    hermes_bin = shutil.which("hermes")
    if hermes_bin is None:
        return ["hermes binary not found on PATH"]
    return []

def install_copilot(repo: Path, vault: Path) -> dict:
    """Install the KennisBank integration for the standalone GitHub Copilot CLI.

    Delegates config mutation to the idempotent _copilot layer (ADR-0003 D1-D6):
    MCP registration, hook migration, global instructions and the custom agent
    profile. Commands become native personal skills in ~/.agents/skills.
    """
    skills = _install_shared_skills(repo, _home() / ".agents" / "skills")
    skills.extend(_install_command_skills(repo, _home() / ".agents" / "skills"))
    report = _copilot.install(vault, python_argv=_mcp_server_argv(vault)[:-1])
    res = report["results"]
    return {
        "skills": [str(p) for p in skills],
        "mcp": res["mcp"]["path"],
        "hooks": res["hooks"]["path"],
        "instructions": res["instructions"]["path"],
        "agent_profile": res["agent_profile"]["path"],
        "home": report["home"],
    }


def install_omp(repo: Path, vault: Path) -> dict:
    """Install the KennisBank integration for OMP (oh-my-pi).

    OMP reads the shared ~/.agents/skills set; _omp adds the MCP server and the
    instructions rule under the OMP agent directory. No lifecycle hooks.
    """
    skills = _install_shared_skills(repo, _home() / ".agents" / "skills")
    skills.extend(_install_command_skills(repo, _home() / ".agents" / "skills"))
    report = _omp.install(
        vault,
        python_argv=_mcp_server_argv(vault)[:-1],
        extension_src=repo / "omp" / "extension.js",
    )
    res = report["results"]
    out = {
        "skills": [str(p) for p in skills],
        "mcp": res["mcp"]["path"],
        "rule": res["rule"]["path"],
        "home": report["home"],
    }
    if res.get("extension"):
        out["extension"] = res["extension"]["path"]
    return out


def _hook_entries(data: dict):
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return
    for groups in hooks.values():
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            entries = group.get("hooks")
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if isinstance(entry, dict):
                    yield entry


def validate_files(repo: Path, vault: Path, agents: list[str]) -> list[str]:
    errors: list[str] = []
    for p in (
        vault / ".claude" / "scripts" / "kb-mcp.py",
        vault / ".claude" / "scripts" / "kb-retrieve.py",
        vault / ".claude" / "scripts" / "kb-presearch.py",
        vault / ".claude" / "scripts" / "quiet-hook.py",
        vault / ".claude" / "scripts" / "kb-session-start.py",
        vault / ".claude" / "scripts" / "build-activity-index.py",
        vault / ".claude" / "scripts" / "kb-activity.py",
        vault / ".claude" / "scripts" / "kb-activity-eval.py",
        vault / ".claude" / "kennisbank-embed.json",
        vault / ".claude" / "kennisbank-llm.json",
    ):
        if not p.is_file():
            errors.append(f"missing deployed file: {p}")

    if "claude" in agents:
        base = _home() / ".claude"
        # kennisbank-upgrade is checked as a skill below: setup.sh no longer
        # deploys a launcher command beside a same-named skill.
        for cmd in ("sessielog", "sessiestart", "weeklog", "timeline", "watdeedik"):
            if not (base / "commands" / f"{cmd}.md").is_file():
                errors.append(f"missing Claude command: {cmd}")
        for skill in ("autoresearch", "kennisbank-upgrade", "kennisbank-contribute"):
            if not (base / "skills" / skill / "SKILL.md").is_file():
                errors.append(f"missing Claude skill: {skill}")
        for rel in (
            "kennisbank/source-recall.md",
            "kennisbank/experience-recall.md",
            "kennisbank/rebuild-source-index.md",
            "kennisbank/rebuild-experience.md",
            "kennisbank/experience-proposal.md",
        ):
            if not (base / "commands" / rel).is_file():
                errors.append(f"missing Claude projection command: {rel}")
        settings = base / "settings.json"
        if settings.is_file():
            txt = settings.read_text(encoding="utf-8")
            data = _json_file(settings)
            script_names = {script for _, script, _ in _hooks_manifest.hooks()}
            kb_entries = [
                entry
                for entry in _hook_entries(data)
                if any(
                    name in str(entry.get("command", ""))
                    for name in script_names
                )
            ]
            for need in (
                "kb-retrieve.py",
                "kb-presearch.py",
                "kb-session-start.py",
                "kb-session-end.py",
            ):
                if need not in txt:
                    errors.append(f"missing Claude hook for {need}")
            if "KENNISBANK_VAULT" not in txt:
                errors.append("Claude settings.json lacks KENNISBANK_VAULT env")
            session_blob = json.dumps(
                data.get("hooks", {}).get("SessionStart", []),
                ensure_ascii=False,
            )
            if any(
                name in session_blob
                for name in _hooks_manifest.LEGACY_SESSION_START_SCRIPTS
            ):
                errors.append("Claude still contains legacy KennisBank SessionStart hooks")
            end_blob = json.dumps(
                data.get("hooks", {}).get("SessionEnd", []),
                ensure_ascii=False,
            )
            if any(
                name in end_blob
                for name in _hooks_manifest.LEGACY_SESSION_END_SCRIPTS
            ):
                errors.append("Claude still contains legacy KennisBank exit hooks")
            if end_blob.count("kb-session-end.py") != 1:
                errors.append("Claude must contain exactly one KennisBank exit coordinator")
            if any("statusMessage" in entry for entry in kb_entries):
                errors.append("Claude KennisBank hooks still contain statusMessage")
        else:
            errors.append(f"missing Claude settings.json: {settings}")

    if "codex" in agents:
        codex = _codex_home()
        for skill in (
            "autoresearch",
            "kennisbank-upgrade",
            "kennisbank-contribute",
            "sessielog",
            "sessiestart",
        ):
            if not (_home() / ".agents" / "skills" / skill / "SKILL.md").is_file():
                errors.append(f"missing Codex shared skill: {skill}")
        for prompt in ("sessielog", "sessiestart", "kennisbank-upgrade", "weeklog", "timeline", "watdeedik"):
            if not (codex / "prompts" / f"{prompt}.md").is_file():
                errors.append(f"missing Codex prompt alias: {prompt}")
        for alias in PROJECTION_COMMAND_ALIASES:
            if not (codex / "prompts" / f"{alias}.md").is_file():
                errors.append(f"missing Codex projection prompt: {alias}")
            if not (_home() / ".agents" / "skills" / alias / "SKILL.md").is_file():
                errors.append(f"missing Codex projection skill: {alias}")
        for p in (codex / "AGENTS.md", codex / "hooks.json", codex / "config.toml"):
            if not p.is_file():
                errors.append(f"missing Codex config file: {p}")
        codex_config = _read_text(codex / "config.toml")
        if codex_config.count("[mcp_servers.kennisbank]") != 1:
            errors.append("Codex config.toml must contain exactly one [mcp_servers.kennisbank] block")
        if codex_config.count("[mcp_servers.kennisbank.env]") != 1:
            errors.append("Codex config.toml must contain exactly one [mcp_servers.kennisbank.env] block")
        if tomllib is not None:
            try:
                tomllib.loads(codex_config)
            except Exception as e:
                errors.append(f"Codex config.toml is not valid TOML: {e}")
        for need in ("mcp_servers.kennisbank", _posix(vault)):
            combined = codex_config
            if need not in combined:
                errors.append(f"Codex config lacks {need}")
        codex_data = _json_file(codex / "hooks.json")
        kb_entries = [
            entry
            for entry in _hook_entries(codex_data)
            if _is_kennisbank_hook_command(str(entry.get("command", "")))
        ]
        coordinators = [
            entry
            for entry in kb_entries
            if "kb-session-start.py" in str(entry.get("command", ""))
        ]
        if len(coordinators) != 1:
            errors.append("Codex must contain exactly one KennisBank SessionStart coordinator")
        if any(
            name in str(entry.get("command", ""))
            for entry in kb_entries
            for name in _hooks_manifest.LEGACY_SESSION_START_SCRIPTS
        ):
            errors.append("Codex still contains legacy KennisBank SessionStart hooks")
        end_coordinators = [
            entry
            for entry in kb_entries
            if "kb-session-end.py" in str(entry.get("command", ""))
        ]
        if len(end_coordinators) != 1:
            errors.append("Codex must contain exactly one KennisBank exit coordinator")
        if any(
            name in str(entry.get("command", ""))
            for entry in kb_entries
            for name in _hooks_manifest.LEGACY_SESSION_END_SCRIPTS
        ):
            errors.append("Codex still contains legacy KennisBank exit hooks")

    if "opencode" in agents:
        cfg = _opencode_home()
        for cmd in ("sessielog", "sessiestart", "kennisbank-upgrade", "weeklog", "timeline", "watdeedik"):
            if not (cfg / "commands" / f"{cmd}.md").is_file():
                errors.append(f"missing OpenCode command: {cmd}")
        for alias in PROJECTION_COMMAND_ALIASES:
            if not (cfg / "commands" / f"{alias}.md").is_file():
                errors.append(f"missing OpenCode projection command: {alias}")
        oc_config = _opencode_config_path(cfg)
        for p in (cfg / "AGENTS.md", cfg / "plugins" / "kennisbank.js", oc_config):
            if not p.is_file():
                errors.append(f"missing OpenCode config file: {p}")
        for need in ("kb-mcp.py", "KennisBankPlugin", _posix(vault)):
            combined = _read_text(oc_config) + "\n" + _read_text(cfg / "plugins" / "kennisbank.js")
            if need not in combined:
                errors.append(f"OpenCode config lacks {need}")

    if "copilot" in agents:
        for skill in (
            "autoresearch",
            "kennisbank-upgrade",
            "kennisbank-contribute",
            "sessielog",
            "sessiestart",
        ):
            if not (_home() / ".agents" / "skills" / skill / "SKILL.md").is_file():
                errors.append(f"missing Copilot shared skill: {skill}")
        for alias in PROJECTION_COMMAND_ALIASES:
            if not (_home() / ".agents" / "skills" / alias / "SKILL.md").is_file():
                errors.append(f"missing Copilot projection skill: {alias}")
        if not (vault / ".claude" / "scripts" / "kb-copilot-capture.py").is_file():
            errors.append(f"missing Copilot capture hook script: {vault / '.claude' / 'scripts' / 'kb-copilot-capture.py'}")
        errors.extend(_copilot.validate_config(vault))

    if "omp" in agents:
        for skill in ("kennisbank-upgrade", "kennisbank-contribute", "sessielog", "sessiestart"):
            if not (_home() / ".agents" / "skills" / skill / "SKILL.md").is_file():
                errors.append(f"missing OMP shared skill: {skill}")
        errors.extend(_omp.validate_config(vault))

    if "hermes" in agents:
        errors.extend(validate_hermes(vault, selected=True))
        hermes_home = _hermes_home()
        soul_path = hermes_home / "SOUL.md"
        if not soul_path.is_file():
            errors.append(f"missing Hermes SOUL.md: {soul_path}")
        elif KB_START not in soul_path.read_text(encoding="utf-8"):
            errors.append(f"Hermes SOUL.md lacks the KennisBank instruction block: {soul_path}")
        repo_skills = repo / "skills"
        if repo_skills.is_dir():
            foreign = _hermes_foreign_skill_names(hermes_home, "kennisbank")
            for skill_dir in sorted(repo_skills.iterdir()):
                src_skill = skill_dir / "SKILL.md"
                if not src_skill.is_file():
                    continue
                data, _body = _frontmatter.parse_frontmatter(src_skill.read_text(encoding="utf-8"))
                name = str(data.get("name", "")).strip()
                if name and name in foreign:
                    # Install skipped it on purpose: the user's skill keeps winning.
                    continue
                deployed = hermes_home / "skills" / "kennisbank" / skill_dir.name / "SKILL.md"
                if not deployed.is_file():
                    errors.append(f"missing Hermes skill: {deployed}")
                    continue
                data, _body = _frontmatter.parse_frontmatter(deployed.read_text(encoding="utf-8"))
                if not data.get("name"):
                    errors.append(f"Hermes skill missing frontmatter name: {deployed}")
                if not data.get("description"):
                    errors.append(f"Hermes skill missing frontmatter description: {deployed}")
    return errors


def validate_mcp_runtime(vault: Path, timeout: int | None = None) -> list[str]:
    """Validate that the configured stdio MCP server can initialize."""
    timeout = timeout or _copilot.mcp_smoke_timeout()
    script = vault / ".claude" / "scripts" / "kb-mcp.py"
    if not script.is_file():
        return [f"missing KennisBank MCP server script: {script}"]

    try:
        server_argv = _mcp_server_argv(vault)
    except Exception as exc:
        return [str(exc)]
    py = server_argv[:-1]
    if not py:
        return ["KennisBank MCP interpreter selection returned an empty command"]

    payload = {
        "command": server_argv[0],
        "args": server_argv[1:],
        "env": {
            "KENNISBANK_VAULT": _posix(vault),
            "KB_LLM_PROVIDERS": "ollama",
            "KB_LLM_MODEL": KB_LLM_MODEL_DEFAULT,
            "KB_LLM_ENDPOINT": "http://localhost:11434",
        },
    }
    client_code = r'''
import anyio
import json
import os
import sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main():
    cfg = json.loads(sys.argv[1])
    env = dict(os.environ)
    env.update(cfg.get("env") or {})
    params = StdioServerParameters(
        command=cfg["command"],
        args=cfg["args"],
        env=env,
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            missing = {"recall", "source_recall", "experience_recall", "capture",
                       "shortest_path", "what_did_i_do", "timeline", "weeklog", "topic_timeline"} - names
            if missing:
                raise SystemExit("missing MCP tools: " + ", ".join(sorted(missing)))
            # Presence is not enough: dispatch the ordinary route and both
            # deeper routes exactly as a configured client will. Every call
            # uses an empty query so none of them reaches the embedder: once a
            # user enables the explicit routes, a real query embeds through
            # Ollama with a 30 s HTTP timeout per address, and a stalled Ollama
            # then held this smoke for 37-64 s (TASK-260). An empty query still
            # loads each gateway and its settings gate, and must come back as a
            # structured fail-open status rather than raising.
            ordinary = await session.call_tool("recall", {"query": "", "k": 1})
            if getattr(ordinary, "isError", False):
                raise SystemExit("ordinary recall smoke returned an MCP error")
            statuses = {}
            for name, arguments in (
                ("experience_recall", {"query": "", "mode": "explicit", "k": 1}),
                ("source_recall", {"query": "", "mode": "explicit", "k": 1}),
            ):
                result = await session.call_tool(name, arguments)
                if getattr(result, "isError", False):
                    raise SystemExit(name + " smoke returned an MCP error")
                text = "".join(getattr(item, "text", "") for item in result.content)
                try:
                    payload = json.loads(text)
                except Exception:
                    raise SystemExit(name + " smoke returned non-JSON content")
                status = str(payload.get("status") or "")
                if status not in {"disabled", "invalid", "ok", "no_hit", "unavailable",
                                  "evidence_unavailable"}:
                    raise SystemExit(name + " smoke returned unsafe status: " + status)
                statuses[name] = status
            print("MCP handshake/call smoke OK: " + ", ".join(
                name + "=" + statuses.get(name, "ok") for name in
                ("recall", "experience_recall", "source_recall")))

anyio.run(main)
'''
    env = dict(os.environ)
    env.update(payload["env"])
    try:
        proc = subprocess.run(
            [*py, "-c", client_code, json.dumps(payload)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
        )
    except FileNotFoundError:
        return [f"KennisBank MCP python interpreter not found: {_shell_join(py)}"]
    except subprocess.TimeoutExpired:
        return [
            f"KennisBank MCP handshake did not finish within {timeout}s: "
            f"{_shell_join(server_argv)}. The install itself completed; on a busy "
            "machine re-run setup.sh, or raise KENNISBANK_MCP_SMOKE_TIMEOUT."
        ]
    if proc.returncode != 0:
        detail = "\n".join(x for x in (proc.stderr.strip(), proc.stdout.strip()) if x).strip()
        if len(detail) > 1200:
            detail = detail[:1200] + "..."
        if "No module named mcp" in detail or "No module named 'mcp'" in detail:
            return [
                "KennisBank MCP dependency missing or broken for "
                f"{_shell_join(py)}; run: {_shell_join([*py, '-m', 'pip', 'install', 'mcp==1.28.1', 'sqlite-vec==0.1.9'])}"
                f" ({detail})"
            ]
        return [f"KennisBank MCP handshake failed for {_shell_join(server_argv)}: {detail}"]
    return []


def _json_file(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _secrets_path() -> Path:
    raw = os.environ.get("KENNISBANK_SECRETS_FILE", "").strip()
    if raw:
        return _norm_path(raw)
    return _home() / ".config" / "kennisbank" / "secrets.json"


def _write_user_secret(name: str, value: str) -> Path:
    path = _secrets_path()
    data = _json_file(path)
    data[name] = value
    _write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def _read_user_secret(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if value:
        return value
    data = _json_file(_secrets_path())
    return str(data.get(name, "")).strip()


def configure_llm(
    vault: Path,
    provider: str,
    model: str | None = None,
    api_key_env: str = "OPENROUTER_API_KEY",
    api_key_value: str | None = None,
) -> dict:
    provider = provider.lower().strip()
    cfg_path = vault / ".claude" / "kennisbank-llm.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg = _json_file(cfg_path)
    if provider == "ollama":
        cfg.update({
            "providers": ["ollama"],
            "model": model or cfg.get("model") or KB_LLM_MODEL_DEFAULT,
            "endpoint": "http://localhost:11434",
        })
        cfg.pop("api_key_env", None)
    elif provider == "openrouter":
        cfg.update({
            "providers": ["openrouter"],
            "model": model or cfg.get("model") or OPENROUTER_DEFAULT_MODEL,
            "endpoint": OPENROUTER_ENDPOINT,
            "api_key_env": api_key_env or "OPENROUTER_API_KEY",
        })
        if api_key_value:
            _write_user_secret(cfg["api_key_env"], api_key_value)
    else:
        raise ValueError(f"unknown LLM provider: {provider}")
    _write_text(cfg_path, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    return cfg


def _resolve_llm_config(vault: Path) -> dict:
    cfg = _json_file(vault / ".claude" / "kennisbank-llm.json")
    providers = cfg.get("providers") or ["ollama"]
    if isinstance(providers, str):
        providers = [p.strip() for p in providers.split(",") if p.strip()]
    return {
        "providers": providers,
        "model": os.environ.get("KB_LLM_MODEL") or cfg.get("model") or KB_LLM_MODEL_DEFAULT,
        "endpoint": os.environ.get("KB_LLM_ENDPOINT") or cfg.get("endpoint") or "http://localhost:11434",
        "api_key_env": os.environ.get("KB_LLM_API_KEY_ENV") or cfg.get("api_key_env") or "OPENROUTER_API_KEY",
        "models": cfg.get("models") if isinstance(cfg.get("models"), dict) else {},
    }


def _resolve_embed_config(vault: Path) -> dict:
    cfg = _json_file(vault / ".claude" / "kennisbank-embed.json")
    return {
        "provider": os.environ.get("KB_EMBED_PROVIDER") or cfg.get("provider") or "ollama",
        "model": os.environ.get("KB_EMBED_MODEL") or cfg.get("model") or KB_EMBED_MODEL_DEFAULT,
        "endpoint": os.environ.get("KB_EMBED_ENDPOINT") or cfg.get("endpoint") or "http://localhost:11434",
    }


def validate_models(vault: Path, timeout: int = 45) -> list[str]:
    errors: list[str] = []
    llm = _resolve_llm_config(vault)
    emb = _resolve_embed_config(vault)
    llm_providers = [str(p).lower() for p in llm["providers"]]
    needs_ollama = emb["provider"] == "ollama" or "ollama" in llm_providers

    def run(payload: dict) -> tuple[int, str, str]:
        proc = subprocess.run(
            ["ollama", "show", payload["model"]],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def ollama_json(path: str, payload: dict) -> dict:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            "http://localhost:11434" + path,
            data=data,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    if needs_ollama:
        try:
            subprocess.run(
                ["ollama", "list"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=True,
            )
        except FileNotFoundError:
            return ["ollama executable not found"]
        except subprocess.TimeoutExpired:
            return ["ollama list timed out"]
        except subprocess.CalledProcessError as e:
            return [f"ollama list failed: {(e.stderr or e.stdout).strip()}"]

    if emb["provider"] == "ollama":
        rc, _out, err = run(emb)
        if rc != 0:
            errors.append(f"ollama model missing/unavailable for embedding: {emb['model']} "
                          f"({err.strip()}); run: ollama pull {emb['model']}")
        try:
            body = ollama_json("/api/embeddings", {"model": emb["model"], "prompt": "kennisbank"})
            if not body.get("embedding"):
                errors.append(f"embedding smoke returned no vector for {emb['model']}")
        except Exception as e:
            errors.append(f"embedding smoke failed for {emb['model']}: {e}")

    if "ollama" in llm_providers:
        model = llm["models"].get("ollama") or llm["model"]
        rc, _out, err = run({"model": model})
        if rc != 0:
            errors.append(f"ollama model missing/unavailable for llm: {model} ({err.strip()})")
        try:
            body = ollama_json(
                "/api/generate",
                {"model": model, "prompt": MODEL_CHECK_TEXT, "stream": False, "options": {"temperature": 0}},
            )
            content = body.get("response") or ""
            if "OK" not in content:
                errors.append(f"llm smoke did not return OK for {model}: {content.strip()[:120]}")
        except Exception as e:
            errors.append(f"llm smoke failed for {model}: {e}")

    if "openrouter" in llm_providers:
        model = llm["models"].get("openrouter") or llm["model"] or OPENROUTER_DEFAULT_MODEL
        key_env = llm["api_key_env"] or "OPENROUTER_API_KEY"
        key = _read_user_secret(key_env)
        if not key:
            errors.append(f"OpenRouter API key missing: set {key_env} or store it with setup")
        else:
            endpoint = (llm["endpoint"] or OPENROUTER_ENDPOINT).rstrip("/")
            try:
                payload = json.dumps({
                    "model": model,
                    "messages": [{"role": "user", "content": MODEL_CHECK_TEXT}],
                    "max_tokens": 8,
                    "temperature": 0,
                }).encode("utf-8")
                req = urllib.request.Request(
                    f"{endpoint}/chat/completions",
                    data=payload,
                    headers={
                        "Authorization": f"Bearer {key}",
                        "Content-Type": "application/json",
                        "X-OpenRouter-Title": "LLmWiki-KennisBank setup validation",
                    },
                )
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                content = body["choices"][0]["message"].get("content") or ""
                if "OK" not in content:
                    errors.append(f"OpenRouter smoke did not return OK for {model}: {content[:120]}")
            except Exception as e:
                errors.append(f"OpenRouter smoke failed for {model}: {e}")
    return errors


def write_vault_pointer(vault: Path) -> Path:
    """Record the active vault for plugin launchers (scripts/_vaultpath.py)."""
    override = os.environ.get("KENNISBANK_VAULT_POINTER", "").strip()
    path = Path(override) if override else _home() / ".config" / "kennisbank" / "vault"
    _write_text(path, _posix(vault) + "\n")
    return path


def parse_agents(raw: str | None) -> list[str]:
    if not raw:
        return ["claude", "codex"]
    vals = [v.strip().lower() for v in raw.replace(";", ",").split(",") if v.strip()]
    if "all" in vals:
        return list(AGENTS)
    bad = [v for v in vals if v not in AGENTS]
    if bad:
        raise SystemExit(f"unknown agent(s): {', '.join(bad)}. Known: {', '.join(AGENTS)}, all")
    return vals


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=str(Path(__file__).resolve().parents[1]))
    ap.add_argument("--vault", required=True)
    ap.add_argument("--agents", default="claude,codex")
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--validate", action="store_true")
    ap.add_argument("--configure-llm", action="store_true")
    ap.add_argument("--llm-provider", choices=["ollama", "openrouter"])
    ap.add_argument("--llm-model")
    ap.add_argument("--llm-api-key-env", default="OPENROUTER_API_KEY")
    ap.add_argument("--skip-models", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    repo = _norm_path(args.repo)
    vault = _norm_path(args.vault)
    agents = parse_agents(args.agents)
    result: dict = {
        "repo": str(repo),
        "vault": str(vault),
        "agents": agents,
        "installed_at": datetime.now(timezone.utc).isoformat(),
        "install": {},
        "validation_errors": [],
    }
    try:
        needs_mcp = any(a in agents for a in ("codex", "opencode", "copilot", "hermes", "omp"))
        if needs_mcp and (args.install or args.validate):
            selected = select_capable_interpreter()
            result["mcp_python"] = _shell_join(selected)
        if args.configure_llm:
            key_value = os.environ.get("KENNISBANK_OPENROUTER_API_KEY_TO_STORE", "")
            result["llm_config"] = configure_llm(
                vault,
                args.llm_provider or "ollama",
                model=args.llm_model,
                api_key_env=args.llm_api_key_env,
                api_key_value=key_value or None,
            )
        if args.install:
            result["vault_pointer"] = str(write_vault_pointer(vault))
            if "codex" in agents:
                result["install"]["codex"] = install_codex(repo, vault)
            if "opencode" in agents:
                result["install"]["opencode"] = install_opencode(repo, vault)
            if "copilot" in agents:
                result["install"]["copilot"] = install_copilot(repo, vault)
            if "hermes" in agents:
                result["install"]["hermes"] = install_hermes(repo, vault)
            if "omp" in agents:
                result["install"]["omp"] = install_omp(repo, vault)
        if args.validate:
            result["validation_errors"].extend(validate_files(repo, vault, agents))
            if any(a in agents for a in ("codex", "opencode", "copilot", "omp")):
                result["validation_errors"].extend(validate_mcp_runtime(vault))
            if not args.skip_models:
                result["validation_errors"].extend(validate_models(vault))
    except Exception as e:
        result["validation_errors"].append(str(e))

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        if result.get("mcp_python"):
            print(f"KennisBank MCP interpreter: {result['mcp_python']}")
        for client, info in result["install"].items():
            print(f"{client}: installed")
            for key, val in info.items():
                if isinstance(val, list):
                    print(f"  {key}: {len(val)}")
                else:
                    print(f"  {key}: {val}")
        if result["validation_errors"]:
            print("validation: FAIL")
            for err in result["validation_errors"]:
                print(f"  - {err}")
        elif args.validate:
            print("validation: PASS")
    return 1 if result["validation_errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
