#!/usr/bin/env python3
"""Generate the plugin-root skills from commands/ and skills/ (single source).

The marketplace plugin exposes skills at the repository root (`skills/`), which
OMP discovers directly. Hand-authored skills live there already; every command
workflow in `commands/*.md` and the nested aliases in `commands/kennisbank/*.md`
is rendered into `skills/<name>/SKILL.md` with the exact text the setup
installer deploys to ~/.agents/skills.

Usage:
  python scripts/build-plugin-skills.py          # write missing/outdated files
  python scripts/build-plugin-skills.py --check  # exit 1 when out of sync
"""
from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _installer():
    spec = importlib.util.spec_from_file_location("_install_agent_envs", REPO / "scripts" / "install-agent-envs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def expected_files(installer) -> dict[Path, str]:
    authored = {
        p.name
        for p in (REPO / "skills").iterdir()
        if p.is_dir() and (p / "SKILL.md").is_file()
    }
    out: dict[Path, str] = {}
    for name, source, description in installer._command_sources(REPO):
        if name in authored:
            continue
        out[REPO / "plugin-skills" / name / "SKILL.md"] = installer._command_skill_text(name, source, description)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true", help="fail when skills/ drifts from commands/")
    args = ap.parse_args(argv)
    installer = _installer()
    expected = expected_files(installer)
    stale: list[str] = []
    for path, text in expected.items():
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            stale.append(str(path.relative_to(REPO)))
            if not args.check:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
    if args.check:
        if stale:
            print("plugin skills out of sync; run scripts/build-plugin-skills.py:")
            for rel in stale:
                print(f"  - {rel}")
            return 1
        print(f"plugin skills in sync ({len(expected)} generated)")
        return 0
    print(f"plugin skills written ({len(stale)} updated, {len(expected)} generated)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
