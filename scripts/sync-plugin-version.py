#!/usr/bin/env python3
"""Keep the plugin version sites in sync with the latest CHANGELOG release.

Version sites: package.json, .claude-plugin/plugin.json and the plugin entry in
.claude-plugin/marketplace.json. The latest `## [x.y.z]` heading in CHANGELOG.md
is the release source of truth.

Usage:
  python scripts/sync-plugin-version.py --check          # exit 1 on mismatch
  python scripts/sync-plugin-version.py --write X.Y.Z    # set all three sites
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SITES = ("package.json", ".claude-plugin/plugin.json", ".claude-plugin/marketplace.json")


def latest_changelog_version(text: str) -> str | None:
    for line in text.splitlines():
        m = re.match(r"^## \[(\d+\.\d+\.\d+)\]", line.strip())
        if m:
            return m.group(1)
    return None


def read_versions(repo: Path = REPO) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for rel in SITES:
        try:
            data = json.loads((repo / rel).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            out[rel] = None
            continue
        if rel.endswith("marketplace.json"):
            plugins = data.get("plugins") or []
            out[rel] = plugins[0].get("version") if plugins and isinstance(plugins[0], dict) else None
        else:
            out[rel] = data.get("version")
    return out


def write_version(version: str, repo: Path = REPO) -> None:
    for rel in SITES:
        p = repo / rel
        data = json.loads(p.read_text(encoding="utf-8"))
        if rel.endswith("marketplace.json"):
            data["plugins"][0]["version"] = version
        else:
            data["version"] = version
        p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--write", metavar="VERSION")
    args = ap.parse_args(argv)
    if args.write:
        write_version(args.write)
        print(f"plugin version set to {args.write}")
        return 0
    changelog = (REPO / "CHANGELOG.md").read_text(encoding="utf-8") if (REPO / "CHANGELOG.md").is_file() else ""
    expected = latest_changelog_version(changelog)
    versions = read_versions()
    problems = []
    if expected is None:
        problems.append("no [x.y.z] heading in CHANGELOG.md")
    for rel, value in versions.items():
        if value is None:
            problems.append(f"{rel}: missing or unreadable")
        elif expected is not None and value != expected:
            problems.append(f"{rel}: {value} != CHANGELOG {expected}")
    if problems:
        for problem in problems:
            print(f"FAIL {problem}")
        return 1
    print(f"plugin version in sync: {expected}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
