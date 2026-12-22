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


def _profile() -> str:
    name = os.environ.get("OMP_PROFILE", os.environ.get("PI_PROFILE", "")).strip()
    return "" if name == "default" else name


def _config_root() -> Path:
    # OMP joins the value under the home directory, also when it starts with a slash.
    root = Path(os.path.normpath(f"{Path.home()}{os.sep}{os.environ.get('PI_CONFIG_DIR') or '.omp'}"))
    return root / "profiles" / _profile() if _profile() else root


def omp_agent_dir() -> Path:
    """The active agent directory. A named profile ignores PI_CODING_AGENT_DIR."""
    override = os.environ.get("PI_CODING_AGENT_DIR")
    if override and not _profile():
        return Path(override).expanduser().absolute()
    return _config_root() / "agent"


def omp_sessions_dir() -> Path:
    """OMP's rule: on Linux and macOS an existing XDG data directory replaces the
    agent directory, as long as that one is not relocated."""
    base = os.environ.get("XDG_DATA_HOME")
    if base and sys.platform.startswith(("linux", "darwin")) and omp_agent_dir() == _config_root() / "agent":
        root = Path(base) / "omp"
        root = root / "profiles" / _profile() if _profile() else root
        if root.is_dir():
            return root / "sessions"
    return omp_agent_dir() / "sessions"


def omp_available() -> bool:
    """False when ``omp`` is not on the PATH, so no lease can be checked."""
    return shutil.which("omp") is not None


def _header(path: str | Path) -> dict | None:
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
    return None


def read_header(path: str | Path) -> dict | None:
    """Read the OMP session header; the optional title slot is not the header."""
    try:
        return _header(path)
    except OSError:
        return None


def is_omp_session(path: str | Path) -> bool:
    """Raises OSError when the file cannot be read: that is not the answer no."""
    return _header(path) is not None


def _entries(path: str | Path) -> Iterator[tuple[str | None, dict]]:
    """Yield (None, header) and then (entry id, entry) in file order.

    Entries of the first file format have no id: they are one linear chain, and
    get a made-up id and the previous entry as parent, as OMP's own migration does.
    Yields nothing when the file does not start with a session header. A read
    error is raised: half a session must not pass for the whole one."""
    linear = False
    header_seen = False
    previous = None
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
