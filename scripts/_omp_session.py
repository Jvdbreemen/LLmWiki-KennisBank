#!/usr/bin/env python3
"""Read OMP's native session JSONL without copying it into the vault."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Iterator


def omp_agent_dir() -> Path:
    """Return the active OMP agent directory, honoring named profiles."""
    if "OMP_PROFILE" in os.environ:
        profile = os.environ["OMP_PROFILE"]
    else:
        profile = os.environ.get("PI_PROFILE", "")
    config_root = Path(os.environ.get("PI_CONFIG_DIR") or ".omp").expanduser()
    if not config_root.is_absolute():
        config_root = Path.home() / config_root
    if profile.strip() and profile.strip() != "default":
        return config_root / "profiles" / profile / "agent"
    return Path(os.environ.get("PI_CODING_AGENT_DIR") or (config_root / "agent"))


def _xdg_agent_dir() -> Path | None:
    """OMP's XDG data directory, used on Linux and macOS once it exists.

    OMP looks there only while the agent directory is the default one."""
    base = os.environ.get("XDG_DATA_HOME")
    if not base or not sys.platform.startswith(("linux", "darwin")):
        return None
    if os.environ.get("PI_CONFIG_DIR") or os.environ.get("PI_CODING_AGENT_DIR"):
        return None
    root = Path(base) / "omp"
    profile = os.environ.get("OMP_PROFILE", os.environ.get("PI_PROFILE", "")).strip()
    if profile and profile != "default":
        root = root / "profiles" / profile
    return root if root.is_dir() else None


def omp_sessions_dir() -> Path:
    return (_xdg_agent_dir() or omp_agent_dir()) / "sessions"


def omp_available() -> bool:
    """False when ``omp`` is not on the PATH, so no lease can be checked."""
    return shutil.which("omp") is not None


def read_header(path: str | Path) -> dict | None:
    """Read the OMP session header; the optional title slot is not the header."""
    try:
        with Path(path).open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    return None
                if not isinstance(record, dict):
                    return None
                if record.get("type") == "title":
                    continue
                return record if record.get("type") == "session" and isinstance(record.get("id"), str) else None
    except OSError:
        return None
    return None


def is_omp_session(path: str | Path) -> bool:
    return read_header(path) is not None


def _entries(path: str | Path) -> Iterator[tuple[str | None, dict]]:
    """Yield (None, header) and then (entry id, entry) in file order.

    Entries of the first file format have no id: they are one linear chain, and
    get a made-up id and the previous entry as parent, as OMP's own migration does.
    Yields nothing when the file does not start with a session header."""
    linear = False
    header_seen = False
    previous = None
    try:
        with Path(path).open("r", encoding="utf-8", errors="replace") as stream:
            for number, line in enumerate(stream):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict) or record.get("type") == "title":
                    continue
                if not header_seen:
                    if record.get("type") != "session" or not isinstance(record.get("id"), str):
                        return
                    header_seen = True
                    linear = record.get("version") in (None, 1)
                    yield None, record
                    continue
                if record.get("type") == "session":
                    continue
                entry_id = record.get("id")
                if not isinstance(entry_id, str) or not entry_id:
                    if not linear:
                        continue
                    entry_id = f"line-{number}"
                    record = {**record, "parentId": previous}
                previous = entry_id
                yield entry_id, record
    except OSError:
        return


def active_entry_ids(path: str | Path) -> tuple[dict | None, set[str]]:
    """Return the header and the ids on the active branch.

    OMP stores an append-only entry tree. The last entry decides the leaf: its
    ``activeLeafId`` when it has that key (written on entries beside the active
    branch; null means no leaf), otherwise the entry itself. Following parentId
    from the leaf leaves abandoned branches out.
    """
    header = None
    parents: dict[str, str | None] = {}
    leaf_id: str | None = None
    newest_self: str | None = None
    for entry_id, record in _entries(path):
        if entry_id is None:
            header = record
            continue
        parent_id = record.get("parentId")
        parents[entry_id] = parent_id if isinstance(parent_id, str) else None
        leaf_id = record.get("activeLeafId", entry_id)
        if leaf_id == entry_id:
            newest_self = entry_id
    if leaf_id is not None and (not isinstance(leaf_id, str) or leaf_id not in parents):
        leaf_id = newest_self

    active: set[str] = set()
    while leaf_id and leaf_id not in active and leaf_id in parents:
        active.add(leaf_id)
        leaf_id = parents[leaf_id]
    return header, active


def iter_active_entries(path: str | Path, active_ids: set[str]) -> Iterator[dict]:
    """Yield active-branch entries in physical (root-to-leaf) order."""
    seen: set[str] = set()
    for entry_id, record in _entries(path) if active_ids else ():
        if entry_id in active_ids and entry_id not in seen:
            seen.add(entry_id)
            yield record


def session_fingerprint(path: str | Path) -> tuple[int, int] | None:
    try:
        stat = Path(path).stat()
    except OSError:
        return None
    return stat.st_size, stat.st_mtime_ns


def version_key(session_id: str, fingerprint: tuple[int, int]) -> str:
    size, mtime_ns = fingerprint
    return f"omp:{session_id}:{size}:{mtime_ns}"


def parse_version_key(value: str) -> tuple[str, int, int] | None:
    if not value.startswith("omp:"):
        return None
    try:
        session_part, size_part, mtime_part = value.rsplit(":", 2)
        session_id = session_part[4:]
        if not session_id:
            return None
        return session_id, int(size_part), int(mtime_part)
    except (ValueError, TypeError):
        return None


def version_matches(path: str | Path, key: str) -> bool:
    parsed = parse_version_key(key)
    return parsed is not None and session_fingerprint(path) == parsed[1:]


def live_session_ids(session_ids: list[str], timeout: int = 20) -> set[str] | None:
    """Ask OMP which ids are, or may be, in use; None means the check failed."""
    unique = list(dict.fromkeys(s for s in session_ids if s))
    if not unique:
        return set()
    executable = shutil.which("omp")
    if not executable:
        return None

    held: set[str] = set()
    for start in range(0, len(unique), 80):
        batch = unique[start:start + 80]
        try:
            result = subprocess.run(
                [executable, "session", "lease", "--json", "--", *batch],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, check=False,
            )
            if result.returncode != 0:
                return None
            data = json.loads(result.stdout)
            if not isinstance(data, dict) or not isinstance(data.get("held"), list):
                return None
            unknown = data.get("unknown", [])
            if not isinstance(unknown, list):
                return None
            # A session OMP could not probe is not known to be closed.
            held.update(value for value in data["held"] + unknown if isinstance(value, str))
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
            return None
    return held
