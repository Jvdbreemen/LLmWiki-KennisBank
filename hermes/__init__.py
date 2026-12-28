"""KennisBank integration for Hermes Agent.

A thin plugin bridge over the KennisBank Python lifecycle hooks in the active
vault (``KENNISBANK_VAULT`` -> machine pointer -> ``~/KennisBank``):

- ``on_session_start``: ``kb-session-start.py`` + ``kb-session-end-recover.py``;
  context is queued and delivered with the first prompt because Hermes has no
  context channel on session start.
- ``pre_llm_call``: ``kb-retrieve.py`` (UserPromptSubmit) plus queued session and
  presearch context, returned as ``{"context": ...}`` (appended to the user
  message, never the system prompt).
- ``pre_tool_call``: maps Hermes ``web_search`` / ``web_extract`` onto
  ``kb-presearch.py`` (PreToolUse WebSearch/WebFetch). Hermes has no context
  channel on tool calls, so that context is queued for the next prompt; a
  deny becomes ``{"action": "block", "message": ...}``.
- ``on_session_end``: ``kb-session-end.py`` (SessionEnd capture).
- ``post_compaction``: ``kb-checkpoint.py`` (compaction checkpoint).

Every handler is fail-open and bounded: a missing vault, interpreter, timeout or
error yields no context and never blocks a turn.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from threading import Lock

logger = logging.getLogger(__name__)

PLUGIN_DIR = Path(__file__).resolve().parent
MAX_CONTEXT_CHARS = 12000
MAX_INPUT_CHARS = 8000
WEB_TOOLS = {
    "web_search": "WebSearch",
    "websearch": "WebSearch",
    "search": "WebSearch",
    "web_extract": "WebFetch",
    "web_fetch": "WebFetch",
    "webfetch": "WebFetch",
    "fetch": "WebFetch",
}
_PENDING: dict[str, list[str]] = {}
_STARTED: set[str] = set()
_LOCK = Lock()


def _home() -> Path:
    return Path.home()


def vault_root() -> Path:
    raw = os.environ.get("KENNISBANK_VAULT", "").strip()
    if raw:
        return Path(os.path.expanduser(os.path.expandvars(raw)))
    try:
        pointer = Path(
            os.environ.get("KENNISBANK_VAULT_POINTER", "").strip()
            or (_home() / ".config" / "kennisbank" / "vault")
        )
        if pointer.is_file():
            first = pointer.read_text(encoding="utf-8", errors="replace").strip().splitlines()
            if first and first[0].strip():
                return Path(os.path.expanduser(os.path.expandvars(first[0].strip())))
    except OSError:
        pass
    return _home() / "KennisBank"


def _split_argv(text: str) -> list[str]:
    import shlex

    text = text.strip()
    if not text:
        return []
    if os.path.exists(text):
        return [text]
    parts = shlex.split(text, posix=(os.name != "nt"))
    if os.name == "nt":
        parts = [part.strip('"').strip("'") for part in parts]
    return parts or [text]


def _python_argv() -> list[str]:
    override = os.environ.get("KENNISBANK_PYTHON", "").strip()
    if override:
        return _split_argv(override) or [override]
    try:
        text = (PLUGIN_DIR / "python.txt").read_text(encoding="utf-8").strip()
        if text:
            return _split_argv(text.splitlines()[0]) or [sys.executable]
    except OSError:
        pass
    return [sys.executable]


def _scripts_dir() -> Path:
    return vault_root() / ".claude" / "scripts"


def _text(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(
            str(part.get("text", ""))
            for part in value
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def _queue(session_id: str, piece: str) -> None:
    if not piece.strip():
        return
    with _LOCK:
        _PENDING.setdefault(session_id or "__default__", []).append(piece.strip())


def _drain(session_id: str) -> str:
    with _LOCK:
        pieces = _PENDING.pop(session_id or "__default__", [])
    return "\n\n".join(pieces)[:MAX_CONTEXT_CHARS]


def _run(script: str, payload: dict, timeout: float = 8.0, args: list[str] | None = None) -> dict:
    """Run one KennisBank hook script; return hookSpecificOutput, or {} on any fault."""
    path = _scripts_dir() / script
    if not path.is_file():
        return {}
    env = dict(os.environ)
    env["KENNISBANK_VAULT"] = str(vault_root())
    env.setdefault("PYTHONIOENCODING", "utf-8")
    try:
        proc = subprocess.run(
            [*_python_argv(), str(path), *(args or [])],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
    except Exception as exc:  # noqa: BLE001 -- fail-open is the contract
        logger.debug("kennisbank hook %s did not run: %s", script, exc)
        return {}
    for line in reversed([l for l in (proc.stdout or "").splitlines() if l.strip()]):
        try:
            reply = json.loads(line)
        except ValueError:
            continue
        specific = reply.get("hookSpecificOutput") if isinstance(reply, dict) else None
        if isinstance(specific, dict):
            return specific
        if isinstance(reply, dict) and isinstance(reply.get("additionalContext"), str):
            return reply
    return {}


def _workspace(ctx) -> str:
    try:
        getter = getattr(ctx, "session_cwd", None)
        if callable(getter):
            value = getter()
            if value:
                return str(value)
    except Exception:  # noqa: BLE001
        pass
    return os.getcwd()


def _session_start(ctx, session_id: str) -> None:
    key = session_id or "__default__"
    with _LOCK:
        if key in _STARTED:
            return
        _STARTED.add(key)
    cwd = _workspace(ctx)
    base = {"hook_event_name": "SessionStart", "session_id": session_id, "cwd": cwd, "source": "startup"}
    recover = _run(
        "kb-session-end-recover.py", base, timeout=10.0,
        args=["--client", "hermes", "--emit-context"],
    ).get("additionalContext")
    start = _run("kb-session-start.py", base, timeout=25.0, args=["--client", "hermes"]).get("additionalContext")
    for piece in (recover, start):
        if piece:
            _queue(session_id, str(piece))


def register(ctx) -> None:
    def on_session_start(session_id: str = "", **kwargs) -> None:
        del kwargs
        try:
            _session_start(ctx, session_id)
        except Exception:  # noqa: BLE001
            logger.debug("kennisbank on_session_start failed", exc_info=True)
        return None

    def on_session_end(session_id: str = "", **kwargs) -> None:
        reason = str(kwargs.get("reason") or "exit")
        try:
            _run(
                "kb-session-end.py",
                {
                    "hook_event_name": "SessionEnd",
                    "session_id": session_id,
                    "cwd": _workspace(ctx),
                    "reason": reason,
                },
                timeout=25.0,
                args=["--client", "hermes"],
            )
        except Exception:  # noqa: BLE001
            logger.debug("kennisbank on_session_end failed", exc_info=True)
        with _LOCK:
            _STARTED.discard(session_id or "__default__")
            _PENDING.pop(session_id or "__default__", None)
        return None

    def pre_llm_call(user_message=None, is_first_turn: bool = False, session_id: str = "", **kwargs) -> dict | None:
        del kwargs
        try:
            if is_first_turn:
                _session_start(ctx, session_id)
            parts: list[str] = []
            prompt = _text(user_message).strip()[:MAX_INPUT_CHARS]
            if prompt:
                out = _run(
                    "kb-retrieve.py",
                    {
                        "hook_event_name": "UserPromptSubmit",
                        "prompt": prompt,
                        "session_id": session_id,
                        "cwd": _workspace(ctx),
                    },
                    timeout=8.0,
                )
                if out.get("additionalContext"):
                    parts.append(str(out["additionalContext"]))
            pending = _drain(session_id)
            if pending:
                parts.append(pending)
            joined = "\n\n".join(parts)[:MAX_CONTEXT_CHARS].strip()
            return {"context": joined} if joined else None
        except Exception:  # noqa: BLE001
            logger.debug("kennisbank pre_llm_call failed", exc_info=True)
            return None

    def pre_tool_call(tool_name: str = "", args=None, session_id: str = "", **kwargs) -> dict | None:
        del kwargs
        try:
            claude_tool = WEB_TOOLS.get(str(tool_name or "").strip().lower())
            if not claude_tool:
                return None
            args = args if isinstance(args, dict) else {}
            if claude_tool == "WebSearch":
                tool_input = {"query": str(args.get("query") or "")[:MAX_INPUT_CHARS]}
            else:
                url = args.get("url") or args.get("uri") or ""
                if not url and isinstance(args.get("urls"), list) and args["urls"]:
                    url = args["urls"][0]
                tool_input = {
                    "url": str(url or "")[:MAX_INPUT_CHARS],
                    "prompt": str(args.get("prompt") or args.get("query") or "")[:MAX_INPUT_CHARS],
                }
            out = _run(
                "kb-presearch.py",
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": claude_tool,
                    "tool_input": tool_input,
                    "session_id": session_id,
                    "cwd": _workspace(ctx),
                },
                timeout=8.0,
            )
            if out.get("permissionDecision") == "deny":
                reason = str(
                    out.get("permissionDecisionReason") or out.get("additionalContext") or ""
                ).strip() or "KennisBank denied this tool call."
                return {"action": "block", "message": reason}
            if out.get("additionalContext"):
                _queue(session_id, str(out["additionalContext"]))
            return None
        except Exception:  # noqa: BLE001
            logger.debug("kennisbank pre_tool_call failed", exc_info=True)
            return None

    def post_compaction(session_id: str = "", **kwargs) -> None:
        del kwargs
        try:
            _run(
                "kb-checkpoint.py",
                {
                    "hook_event_name": "PreCompact",
                    "session_id": session_id,
                    "cwd": _workspace(ctx),
                    "source": "compact",
                },
                timeout=8.0,
            )
        except Exception:  # noqa: BLE001
            logger.debug("kennisbank post_compaction failed", exc_info=True)
        return None

    for hook_name, callback in (
        ("on_session_start", on_session_start),
        ("on_session_end", on_session_end),
        ("pre_llm_call", pre_llm_call),
        ("pre_tool_call", pre_tool_call),
        ("post_compaction", post_compaction),
    ):
        try:
            ctx.register_hook(hook_name, callback)
        except Exception:  # noqa: BLE001 -- a missing optional hook must not disable the rest
            logger.debug("kennisbank: register_hook refused %s", hook_name, exc_info=True)
