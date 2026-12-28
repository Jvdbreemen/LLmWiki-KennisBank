#!/usr/bin/env python3
"""Pause or resume KennisBank work from any script.

Examples:
  python3 kb-pause.py on --owner otgw-build --minutes 90 --reason "firmware build"
  python3 kb-pause.py on --owner render --until 2026-12-28T18:00:00 --component retrieve,embed
  python3 kb-pause.py status
  python3 kb-pause.py off --owner otgw-build
  python3 kb-pause.py off --all

The pause is stored in <vault>/.claude/kb-pause.json and expires automatically.
Exit code is 0 for on/off/status; a status with active pauses prints them.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _pause  # noqa: E402


def _parse_until(raw: str) -> float:
    text = raw.strip()
    try:
        return float(text)
    except ValueError:
        pass
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        return datetime.fromisoformat(iso).timestamp()
    except ValueError as exc:
        raise SystemExit(f"invalid --until value: {raw!r} (use epoch seconds or ISO 8601)") from exc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Temporarily pause KennisBank retrieval/embedding/maintenance.")
    sub = ap.add_subparsers(dest="command", required=True)

    on = sub.add_parser("on", help="activate or replace a pause for one owner")
    on.add_argument("--owner", default="manual", help="who owns this pause (default: manual)")
    on.add_argument("--minutes", type=float, default=None, help="duration in minutes (default 60)")
    on.add_argument("--until", default=None, help="expiry as epoch seconds or ISO 8601")
    on.add_argument("--component", action="append", default=None,
                    help="retrieve, maintenance, embed, mcp or all (repeatable or comma-separated)")
    on.add_argument("--reason", default="", help="short reason shown in hook notices")

    off = sub.add_parser("off", help="remove a pause for one owner, or all with --all")
    off.add_argument("--owner", default=None)
    off.add_argument("--all", action="store_true")

    status = sub.add_parser("status", help="show active pauses")
    status.add_argument("--json", action="store_true")

    ap.add_argument("--vault", default=None, help="override the resolved vault")
    args = ap.parse_args(argv)
    vault = Path(args.vault) if args.vault else None

    if args.command == "on":
        now = time.time()
        if args.until is not None:
            until = _parse_until(args.until)
        else:
            minutes = args.minutes if args.minutes is not None else 60.0
            if minutes <= 0:
                raise SystemExit("--minutes must be positive")
            until = now + minutes * 60.0
        if until <= now:
            raise SystemExit("--until must be in the future")
        try:
            entry = _pause.add_pause(
                args.owner, until, args.component, args.reason, vault=vault, now=now
            )
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        print(
            f"KennisBank gepauzeerd: owner={entry['owner']} "
            f"components={','.join(entry['components'])} tot {datetime.fromtimestamp(until).isoformat(timespec='minutes')}"
        )
        return 0

    if args.command == "off":
        if args.all:
            removed = _pause.clear_pause(None, vault=vault)
        else:
            owner = args.owner or "manual"
            removed = _pause.clear_pause(owner, vault=vault)
        print(f"KennisBank pauze opgeheven ({removed} verwijderd)")
        return 0

    entries = _pause.active_pauses(vault)
    if args.json:
        print(json.dumps({"pauses": entries}, indent=2, ensure_ascii=False))
        return 0
    if not entries:
        print("KennisBank: niet gepauzeerd")
        return 0
    print(_pause.describe(vault))
    for entry in entries:
        until = datetime.fromtimestamp(entry["until"]).isoformat(timespec="minutes")
        print(
            f"  - owner={entry['owner']} tot {until} "
            f"components={','.join(entry['components'])}"
            + (f" reason={entry['reason']}" if entry["reason"] else "")
        )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
