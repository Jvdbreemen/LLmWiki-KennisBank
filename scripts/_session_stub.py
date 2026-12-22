#!/usr/bin/env python3
"""Small frontmatter reader for imported raw-session metadata stubs."""
from __future__ import annotations

import json
import re
from pathlib import Path


#: File names of OMP stubs, as import-cc-history.target_path() writes them. A
#: Claude stub can match too when its slug holds "omp", so callers still check
#: ``source_format``. Reading the frontmatter of every stub instead took 14 s on
#: 1858 stubs with a cold file cache, inside a session-start hook.
OMP_STUB_GLOB = "raw-sessie-*-omp-*.md"


def omp_stub_suffix(session_id: str) -> str:
    """The part of an OMP stub's file name that comes from the session id."""
    return re.sub(r"[^a-z0-9]", "", session_id.lower())


_KEY_VALUE = re.compile(r"^([A-Za-z0-9_-]+):\s*(.*?)\s*$")


def read_frontmatter(path: str | Path) -> dict:
    result: dict = {}
    try:
        with Path(path).open("r", encoding="utf-8", errors="replace") as stream:
            if stream.readline().strip() != "---":
                return result
            for _ in range(100):
                line = stream.readline()
                if not line or line.strip() == "---":
                    break
                match = _KEY_VALUE.match(line.rstrip("\r\n"))
                if not match:
                    continue
                key, raw = match.groups()
                if raw.startswith('"'):
                    try:
                        value = json.loads(raw)
                    except json.JSONDecodeError:
                        value = raw.strip('"')
                elif raw.startswith("'") and raw.endswith("'"):
                    value = raw[1:-1].replace("''", "'")
                elif raw in ("true", "false", "null"):
                    value = {"true": True, "false": False, "null": None}[raw]
                elif raw.isdigit():
                    value = int(raw)
                else:
                    value = raw
                result[key] = value
    except OSError:
        return {}
    return result


def find_omp_stub(vault: str | Path, session_id: str) -> Path | None:
    directory = Path(vault) / "01-raw" / "sessies"
    best: tuple[int, Path] | None = None
    try:
        candidates = directory.glob(f"raw-sessie-*-omp-{omp_stub_suffix(session_id)}.md")
        for path in candidates:
            metadata = read_frontmatter(path)
            if metadata.get("source_format") != "omp" or str(metadata.get("source_id")) != session_id:
                continue
            try:
                modified = path.stat().st_mtime_ns
            except OSError:
                modified = 0
            if best is None or modified > best[0]:
                best = (modified, path)
    except OSError:
        return None
    return best[1] if best else None
