#!/usr/bin/env python3
"""Temporary KennisBank pause switch (stdlib-only).

Other tools (a firmware build, a test queue, a video render) can temporarily
shed KennisBank load when memory, CPU or GPU is scarce. A pause lives in
``<vault>/.claude/kb-pause.json`` and is scoped to one or more components:

- ``retrieve``    prompt-time retrieval hooks (kb-retrieve.py, kb-presearch.py)
- ``maintenance`` session-start background maintenance and notifications
- ``embed``       every embedding / model warm-up call
- ``mcp``         KennisBank MCP tool calls
- ``all``         every component above (default)

Pauses carry an expiry (``until``, epoch seconds) so a forgotten switch turns
itself off. Multiple owners coexist; ``kb-pause.py off --owner X`` removes only
X's pause. ``KENNISBANK_PAUSED=1`` (or a component name / comma list) overrides
everything for child processes without touching the vault.

The file is read on each check (a few hundred bytes) and ignored on any error:
a broken pause file must never break retrieval or a session.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

try:
    from _vaultpath import vault_root
except Exception:  # imported standalone from repo scripts/
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from _vaultpath import vault_root

COMPONENTS = ("retrieve", "maintenance", "embed", "mcp")
ALL = "all"
ENV_VAR = "KENNISBANK_PAUSED"
FILE_ENV = "KENNISBANK_PAUSE_FILE"
FILE_NAME = "kb-pause.json"


def pause_file(vault: "Path | None" = None) -> Path:
    override = os.environ.get(FILE_ENV, "").strip()
    if override:
        return Path(os.path.expanduser(os.path.expandvars(override)))
    root = Path(vault) if vault is not None else vault_root()
    return root / ".claude" / FILE_NAME


def normalize_components(raw) -> list[str]:
    if raw is None:
        return [ALL]
    if isinstance(raw, str):
        raw = [raw]
    out: list[str] = []
    for item in raw or []:
        for part in str(item).split(","):
            comp = part.strip().lower()
            if not comp:
                continue
            if comp == ALL:
                return [ALL]
            if comp not in COMPONENTS:
                raise ValueError(f"unknown component: {part} (choose from {', '.join(COMPONENTS)}, all)")
            if comp not in out:
                out.append(comp)
    return out or [ALL]


def _read(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    pauses = data.get("pauses") if isinstance(data, dict) else data
    if not isinstance(pauses, list):
        return []
    out = []
    for item in pauses:
        if not isinstance(item, dict):
            continue
        try:
            until = float(item.get("until", 0))
        except (TypeError, ValueError):
            continue
        comps = item.get("components")
        if not isinstance(comps, list) or not comps:
            comps = [ALL]
        comps = [str(c).strip().lower() for c in comps if str(c).strip()]
        if ALL in comps:
            comps = [ALL]
        out.append({
            "owner": str(item.get("owner") or "manual"),
            "until": until,
            "components": comps or [ALL],
            "reason": str(item.get("reason") or ""),
        })
    return out


def _write(path: Path, pauses: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"version": 1, "pauses": pauses}, indent=2, ensure_ascii=False) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=".kb-pause-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def active_pauses(vault: "Path | None" = None, now: "float | None" = None) -> list[dict]:
    now = time.time() if now is None else now
    return [p for p in _read(pause_file(vault)) if p["until"] > now]


def add_pause(owner: str, until: float, components=None, reason: str = "",
              vault: "Path | None" = None, now: "float | None" = None) -> dict:
    now = time.time() if now is None else now
    path = pause_file(vault)
    entries = active_pauses(vault, now)
    entry = {
        "owner": (owner or "manual").strip() or "manual",
        "until": float(until),
        "components": normalize_components(components),
        "reason": reason or "",
    }
    entries = [e for e in entries if e["owner"] != entry["owner"]]
    entries.append(entry)
    _write(path, entries)
    return entry


def clear_pause(owner: "str | None" = None, vault: "Path | None" = None) -> int:
    path = pause_file(vault)
    entries = _read(path)
    if owner is None:
        removed = len(entries)
        kept: list[dict] = []
    else:
        kept = [e for e in entries if e["owner"] != owner]
        removed = len(entries) - len(kept)
    if path.exists():
        _write(path, kept)
    return removed


def _env_paused(component: str) -> bool:
    raw = os.environ.get(ENV_VAR, "").strip().lower()
    if not raw or raw in ("0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on", ALL):
        return True
    comps = {part.strip() for part in raw.split(",") if part.strip()}
    return component in comps or ALL in comps


def is_paused(component: str = ALL, vault: "Path | None" = None,
              now: "float | None" = None) -> bool:
    if _env_paused(component):
        return True
    comp = (component or ALL).strip().lower()
    for entry in active_pauses(vault, now):
        comps = entry["components"]
        if ALL in comps or comp in comps:
            return True
    return False


def describe(vault: "Path | None" = None, now: "float | None" = None) -> str:
    """One short human line for the active pause(s), or '' when none."""
    now = time.time() if now is None else now
    entries = active_pauses(vault, now)
    if not entries:
        return ""
    when = time.strftime("%H:%M", time.localtime(min(e["until"] for e in entries)))
    reasons = sorted({e["reason"] for e in entries if e["reason"]})
    comps = sorted({c for e in entries for c in e["components"]})
    parts = [f"tot {when}"]
    if reasons:
        parts.append("; ".join(reasons))
    if ALL not in comps:
        parts.append("/".join(comps))
    return "gepauzeerd " + " — ".join(parts)


if __name__ == "__main__":
    # Tiny status convenience for scripts: exit 0 when paused, 1 when not.
    comp = sys.argv[1] if len(sys.argv) > 1 else ALL
    if is_paused(comp):
        text = describe()
        print(text or f"KennisBank: gepauzeerd ({comp})")
        raise SystemExit(0)
    raise SystemExit(1)
