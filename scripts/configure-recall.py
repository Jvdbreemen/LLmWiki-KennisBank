#!/usr/bin/env python3
"""Explicit setup/upgrade consent for the two on-demand recall routes."""
from __future__ import annotations

import argparse
import sys

import _settings

ROUTES = ("source_explicit_recall", "experience_explicit_recall")


def configure(choice: str, *, ask=input) -> None:
    if choice not in {"ask", "enable", "preserve"}:
        raise ValueError("Recall choice must be ask, enable, or preserve")
    # Even preservation must not let setup's later migration overwrite malformed
    # settings. Runtime readers still retain their existing fail-open behavior.
    _settings.load_strict()
    if all(_settings.get(key, False) for key in ROUTES):
        print("Recall routes: already enabled; existing choices preserved.")
        return
    prompted = choice == "ask"
    if prompted:
        print("Optional recall: source evidence and reviewed experience lessons, only on demand.")
        print("This does not enable automatic advice, capture, or index building.")
        try:
            answer = ask("Enable both new explicit recall routes? [y/N] ")
        except EOFError:
            answer = ""
        choice = "enable" if answer.strip().lower() in {"y", "yes", "j", "ja"} else "preserve"
    if choice == "enable":
        _settings.set_many({key: True for key in ROUTES})
        print("Recall routes: enabled on demand; automatic advice remains off.")
        print("Enabling routes does not prepare their indexes. Check projection health with doctor.sh;")
        print("source needs rebuild-source-index; experience needs reviewed records and a separately authorized projection build.")
    else:
        print("Recall routes: existing choices preserved; missing settings default to OFF.")
        if not prompted:
            print("Optional upgrade choice: enable both new explicit recall routes? [y/N] (default: No).")
            print("Unattended setup does not answer this question. Use /kennisbank:settings or --recall-routes enable to opt in.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--choice", choices=("ask", "enable", "preserve"), default="preserve")
    args = parser.parse_args()
    try:
        configure(args.choice)
    except (OSError, ValueError) as exc:
        print(f"Recall configuration refused; settings were not replaced: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
