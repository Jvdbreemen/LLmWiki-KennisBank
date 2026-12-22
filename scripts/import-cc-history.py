#!/usr/bin/env python3
"""
import-cc-history.py — Importeer Claude Code session-history naar de KennisBank.

Met --source-format omp: gesloten OMP-sessies (oh-my-pi) als stub met alleen
metadata; het transcript blijft in de opslag van OMP. Zie import_omp().

Bron: $HOME/.claude/projects/<cwd-slug>/<session-uuid>.jsonl
Eén jsonl-bestand bevat één sessie. Records hebben velden zoals:
  type:        permission-mode | attachment | file-history-snapshot |
               user | assistant | system | last-prompt | queue-operation
  message:     {role, content, model?, ...}        (alleen op user/assistant)
  timestamp:   ISO-8601 string (UTC, met Z)
  cwd:         absolute pad waar CC draaide
  sessionId:   UUID (matcht meestal de bestandsnaam)
  version:     CC-versie
  gitBranch:   actieve git-branch tijdens de turn

Per sessie schrijven we één raw-sessie-log naar
  $HOME/KennisBank/01-raw/sessies/raw-sessie-YYYY-MM-DD-<slug>.md

Gebruik:
  python3 import-cc-history.py [--dry-run] [--verbose] [--json]
                               [--force] [--vault PATH]
                               [--projects-dir PATH]
                               [--limit N]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _vaultpath import vault_root  # noqa: E402
from _common import _today_iso, _utcnow_iso, print_summary, slugify  # noqa: E402
from _transcript import extract_text, is_agent_invocation  # noqa: E402
from _session_stub import OMP_STUB_GLOB, omp_stub_suffix, read_frontmatter  # noqa: E402
from _omp_session import (  # noqa: E402
    active_entry_ids, iter_active_entries, live_session_ids, omp_sessions_dir,
    read_header, session_fingerprint,
)

CC_PROJECTS_DIR_DEFAULT = Path.home() / ".claude" / "projects"
VAULT_DEFAULT = vault_root()


# Shared with import-cc-history.py via _transcript so the two cannot drift.
_is_agent_invocation = is_agent_invocation


def parse_session(jsonl_path: Path) -> dict | None:
    """Parse één sessie-jsonl. Return None als er geen user-turn in zit."""
    first_user_text: str | None = None
    first_user_ts: str | None = None
    first_ts: str | None = None
    user_turns = 0
    assistant_turns = 0
    tool_use_count = 0
    tool_use_files: list[str] = []
    models: list[str] = []
    cwd: str | None = None
    session_id: str | None = None
    version: str | None = None
    git_branch: str | None = None

    try:
        with jsonl_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue

                ts = rec.get("timestamp")
                if ts and not first_ts:
                    first_ts = ts
                if cwd is None and rec.get("cwd"):
                    cwd = rec.get("cwd")
                if session_id is None and rec.get("sessionId"):
                    session_id = rec.get("sessionId")
                if version is None and rec.get("version"):
                    version = rec.get("version")
                if git_branch is None and rec.get("gitBranch"):
                    git_branch = rec.get("gitBranch")

                rtype = rec.get("type")
                msg = rec.get("message")
                if not isinstance(msg, dict):
                    continue

                role = msg.get("role")
                if rtype == "user" and role == "user":
                    user_turns += 1
                    if first_user_text is None:
                        text = extract_text(msg.get("content")).strip()
                        # Filter automatische tool_result-only turns
                        if text:
                            first_user_text = text
                            first_user_ts = ts
                elif rtype == "assistant" and role == "assistant":
                    assistant_turns += 1
                    model = msg.get("model")
                    if model and model not in models:
                        models.append(model)
                    content = msg.get("content")
                    if isinstance(content, list):
                        for block in content:
                            if not isinstance(block, dict):
                                continue
                            if block.get("type") == "tool_use":
                                tool_use_count += 1
                                inp = block.get("input")
                                if isinstance(inp, dict):
                                    for key in ("file_path", "path", "filePath"):
                                        v = inp.get(key)
                                        if isinstance(v, str) and v not in tool_use_files:
                                            tool_use_files.append(v)
    except OSError:
        return None

    if first_user_text is None or user_turns == 0:
        return None

    date_str = (first_user_ts or first_ts or "")[:10]
    if not re.match(r"\d{4}-\d{2}-\d{2}", date_str):
        try:
            date_str = datetime.fromtimestamp(jsonl_path.stat().st_mtime).date().isoformat()
        except OSError:
            date_str = _today_iso()

    project_slug = jsonl_path.parent.name
    cwd_display = cwd or project_slug

    return {
        "first_user_text": first_user_text,
        "date": date_str,
        "session_id": session_id or jsonl_path.stem,
        "user_turns": user_turns,
        "assistant_turns": assistant_turns,
        "tool_use_count": tool_use_count,
        "tool_use_files": tool_use_files[:20],
        "models": models,
        "cwd": cwd_display,
        "project_slug": project_slug,
        "version": version,
        "git_branch": git_branch,
        "source_path": str(jsonl_path),
    }


def parse_omp_session(jsonl_path: Path) -> dict | None:
    """Parse an OMP session's persisted active branch into metadata only."""
    header, active_ids = active_entry_ids(jsonl_path)
    if header is None:
        return None

    first_user_text: str | None = None
    first_user_ts: str | None = None
    first_ts = header.get("timestamp") if isinstance(header.get("timestamp"), str) else None
    user_turns = 0
    assistant_turns = 0
    tool_use_count = 0
    models: list[str] = []

    for entry in iter_active_entries(jsonl_path, active_ids):
        if entry.get("type") != "message":
            continue
        msg = entry.get("message")
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role not in ("user", "assistant"):
            continue
        content = msg.get("content")
        if role == "assistant" and isinstance(content, list):
            tool_use_count += sum(1 for block in content if isinstance(block, dict) and block.get("type") == "toolCall")
        text = extract_text(content).strip()
        if not text:
            continue
        timestamp = entry.get("timestamp")
        if isinstance(timestamp, str) and first_ts is None:
            first_ts = timestamp
        if role == "user":
            user_turns += 1
            if first_user_text is None:
                first_user_text = text
                first_user_ts = timestamp if isinstance(timestamp, str) else None
        else:
            assistant_turns += 1
            model = msg.get("model")
            if isinstance(model, str) and model not in models:
                models.append(model)

    if first_user_text is None:
        return None

    date_str = (first_user_ts or first_ts or "")[:10]
    if not re.match(r"\d{4}-\d{2}-\d{2}", date_str):
        try:
            date_str = datetime.fromtimestamp(jsonl_path.stat().st_mtime).date().isoformat()
        except OSError:
            date_str = _today_iso()

    session_id = str(header.get("id") or jsonl_path.stem)
    return {
        "first_user_text": first_user_text,
        "date": date_str,
        "session_id": session_id,
        "user_turns": user_turns,
        "assistant_turns": assistant_turns,
        "tool_use_count": tool_use_count,
        "models": models,
        "cwd": str(header.get("cwd") or ""),
        "project_slug": jsonl_path.parent.name,
        "version": header.get("version"),
        "source_path": str(jsonl_path),
        "source_format": "omp",
    }


def render_omp_frontmatter(meta: dict, fingerprint: tuple[int, int], imported_at: str) -> str:
    def q(value) -> str:
        return json.dumps(value, ensure_ascii=False)
    return "\n".join([
        "---",
        f"title: {q('OMP session ' + meta['date'])}",
        "type: raw-sessie",
        "source: omp-session",
        "source_format: omp",
        f"source_id: {q(meta['session_id'])}",
        f"source_path: {q(str(Path(meta['source_path']).resolve()))}",
        f"source_fingerprint: {q(fingerprint_text(fingerprint))}",
        f"date: {meta['date']}",
        f"imported_at: {imported_at}",
        f"turns_user: {meta['user_turns']}",
        f"turns_assistant: {meta['assistant_turns']}",
        f"tool_uses: {meta['tool_use_count']}",
        f"models: {q(meta['models'])}",
        f"cwd: {q(meta['cwd'])}",
        f"session_version: {q(meta['version'])}",
        "tags: [omp-session, import-omp]",
        "status: raw",
        "---",
    ]) + "\n"


def render_omp_body(meta: dict) -> str:
    """The part below the frontmatter: fixed text, so a later import can leave it alone."""
    return "\n".join([
        "",
        f"# OMP session {meta['date']}",
        "",
        "## Doel",
        "Native OMP session; the source JSONL remains in OMP storage.",
        "",
        "## Samenvatting",
        "Metadata stub; the counts are in the frontmatter.",
        "",
        "## Output",
        "",
        "## Nieuwe kennis",
        "_To be compiled by /wiki._",
        "",
        "## Vervolgacties",
        "",
        "## AI-verantwoording",
        "- Bron: OMP JSONL; niet gekopieerd naar de vault.",
        "",
    ])


def fingerprint_text(fingerprint: tuple[int, int]) -> str:
    return f"{fingerprint[0]}-{fingerprint[1]}"


def import_omp(root: Path, out_dir: Path, args) -> int:
    """Write or refresh one metadata stub per closed OMP session.

    Nothing is written before the lease check has run a second time: a session can
    be opened again while the others are being read."""
    summary = {"imported": 0, "skipped": 0, "errors": 0, "files": [], "errors_detail": []}
    quiet = args.json or not args.verbose

    newest: dict[str, tuple[Path, tuple[int, int]]] = {}
    # <project>/<session>.jsonl only: deeper files are subagent and advisor runs.
    for path in collect_jsonl(root, flat=False):
        header, fingerprint = read_header(path), session_fingerprint(path)
        if header is None or fingerprint is None:
            if not quiet:
                print(f"[skip] {path}: no valid OMP session header")
            continue
        known = newest.get(header["id"])
        if known is None or fingerprint[1] > known[1][1]:
            newest[header["id"]] = (path, fingerprint)

    # By id, not by name: the name holds the date of the first turn on the active
    # branch, and that can change when the session goes on.
    stubs: dict[str, tuple[Path, dict]] = {}
    for path in sorted(out_dir.glob(OMP_STUB_GLOB)):
        front = read_frontmatter(path)
        if front.get("source_format") == "omp":
            stubs.setdefault(str(front.get("source_id")), (path, front))

    todo = []
    for session_id, (path, fingerprint) in newest.items():
        front = stubs[session_id][1] if session_id in stubs else {}
        if (not args.force and front.get("source_path") == str(path.resolve())
                and front.get("source_fingerprint") == fingerprint_text(fingerprint)):
            summary["skipped"] += 1
            continue
        todo.append((session_id, path, fingerprint))
    if args.limit:
        todo = todo[: args.limit]

    def lease_failed() -> int:
        print("[error] OMP session lease check failed; no OMP stubs written", file=sys.stderr)
        return 2

    live = live_session_ids([item[0] for item in todo])
    if live is None:
        return lease_failed()
    staged = []
    for session_id, path, fingerprint in todo:
        if session_id in live:
            summary["skipped"] += 1
            continue
        try:
            meta = parse_omp_session(path)
        except Exception as e:
            summary["errors"] += 1
            summary["errors_detail"].append({"path": str(path), "stage": "parse", "error": str(e)})
            continue
        if meta is None:
            if not quiet:
                print(f"[skip] {path.name}: no user turns on the active branch")
            continue
        staged.append((session_id, path, fingerprint, meta))

    live = live_session_ids([item[0] for item in staged])
    if live is None:
        return lease_failed()
    imported_at = _utcnow_iso()
    for session_id, path, fingerprint, meta in staged:
        if session_id in live or session_fingerprint(path) != fingerprint:
            summary["skipped"] += 1
            if not quiet:
                print(f"[skip] {path.name}: in use or changed during the import; next run")
            continue
        target = out_dir / f"raw-sessie-{meta['date']}-omp-{omp_stub_suffix(session_id)}.md"
        body = render_omp_body(meta)
        try:
            if session_id in stubs:
                target = stubs[session_id][0]
                if not args.force:   # keep what was written below the frontmatter
                    body = target.read_text(encoding="utf-8").split("\n---\n", 1)[1]
            elif target.exists():
                raise OSError("a stub of another session has this name")
            if not args.dry_run:
                out_dir.mkdir(parents=True, exist_ok=True)
                # Beside the target and then in its place: an import that is cut off
                # must not leave half a stub where someone wrote notes.
                part = target.with_suffix(f".{os.getpid()}.tmp")   # an import by hand can run beside the nightly one
                part.write_text(render_omp_frontmatter(meta, fingerprint, imported_at) + body, encoding="utf-8")
                os.replace(part, target)
        except (OSError, IndexError) as e:
            target.with_suffix(f".{os.getpid()}.tmp").unlink(missing_ok=True)
            summary["errors"] += 1
            summary["errors_detail"].append({"path": str(target), "stage": "write", "error": str(e)})
            continue
        summary["imported"] += 1
        summary["files"].append(str(target))
        if not args.json:
            print(f"[+] {'dry-run' if args.dry_run else 'imported'} {target}")

    print_summary(summary, args.json)
    return 0 if summary["errors"] == 0 else 1


def render_body(meta: dict, imported_at: str) -> str:
    source_id = meta.get("session_id") or Path(meta["source_path"]).stem
    fm_lines = [
        "---",
        f"title: \"Sessie-log {meta['date']}\"",
        "type: raw-sessie",
        "source: cc-history",
        f"source_id: {source_id}",
        f"source_path: {meta['source_path']}",
        f"date: {meta['date']}",
        f"imported_at: {imported_at}",
        f"turns_user: {meta['user_turns']}",
        f"turns_assistant: {meta['assistant_turns']}",
        "tags: [claude-sessie, import-cc]",
        "status: raw",
    ]
    if meta.get("cwd"):
        fm_lines.append(f"cwd: {meta['cwd']}")
    if meta.get("git_branch"):
        fm_lines.append(f"git_branch: {meta['git_branch']}")
    if meta.get("version"):
        fm_lines.append(f"cc_version: {meta['version']}")
    fm_lines.append("---")

    doel = meta["first_user_text"].strip()
    if len(doel) > 500:
        doel = doel[:500].rstrip() + "..."

    samenvatting = (
        f"Imported from Claude Code session history. "
        f"{meta['user_turns']} user turns, {meta['assistant_turns']} assistant turns. "
        f"CWD: {meta['cwd']}. "
        f"Tool uses: {meta['tool_use_count']}."
    )

    models_line = ", ".join(meta["models"]) if meta["models"] else "onbekend"
    body = "\n".join(fm_lines) + "\n\n" + "\n".join([
        f"# Sessie-log {meta['date']}",
        "",
        "## Doel",
        doel,
        "",
        "## Samenvatting",
        samenvatting,
        "",
        "## Output",
        "",
        "## Nieuwe kennis",
        "_To be compiled by /wiki._",
        "",
        "## Vervolgacties",
        "",
        "## AI-verantwoording",
        f"- Model(len): {models_line}",
        f"- Tool-use count: {meta['tool_use_count']}",
        f"- CC-versie: {meta.get('version') or 'onbekend'}",
        "",
    ])
    return body


def target_path(out_dir: Path, meta: dict) -> Path:
    slug = slugify(meta["first_user_text"])
    # Append stable 8-char suffix so same-date same-title sessions don't collide.
    session_id = (meta.get("session_id") or "").strip()
    if session_id:
        suffix = re.sub(r"[^a-z0-9]", "", session_id.lower())[:8]
    else:
        suffix = ""
    if not suffix:
        seed = f"{meta.get('date','')}{meta.get('first_user_text','')[:200]}"
        suffix = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8]
    return out_dir / f"raw-sessie-{meta['date']}-{slug}-{suffix}.md"


def collect_jsonl(root: Path, flat: bool) -> list[Path]:
    """Verzamel jsonl-bestanden. flat=True: platte archiefmap (*.jsonl);
    flat=False: CC projects-layout (*/*.jsonl).

    NB: onder flat=True (een --source archiefmap) is jsonl_path.parent.name
    'transcripts' voor elke sessie, dus parse_session's project_slug wordt
    generiek 'transcripts'. Onschadelijk: render_body gebruikt cwd_display (de
    echte cwd uit het record) en target_path keyt op first_user_text+date+
    session_id. project_slug is alleen een fallback die voor gearchiveerde
    transcripts (die altijd een cwd-veld hebben) nooit wordt geraakt."""
    pattern = "*.jsonl" if flat else "*/*.jsonl"
    return sorted(root.glob(pattern))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Importeer Claude Code sessie-history naar 01-raw/sessies/."
    )
    parser.add_argument("--vault", type=Path, default=VAULT_DEFAULT,
                        help=f"Vault root (default: {VAULT_DEFAULT})")
    parser.add_argument("--projects-dir", type=Path, default=CC_PROJECTS_DIR_DEFAULT,
                        help=f"CC projects directory (default: {CC_PROJECTS_DIR_DEFAULT})")
    parser.add_argument("--source", type=Path, default=None,
                        help="Platte map met gearchiveerde *.jsonl-transcripts "
                             "(bv. $VAULT/01-raw/transcripts). Overschrijft --projects-dir.")
    parser.add_argument("--source-format", choices=("claude", "omp"), default="claude",
                        help="omp: gesloten OMP-sessies als metadata-stub (default: claude).")
    parser.add_argument("--dry-run", action="store_true",
                        help="Toon wat geschreven zou worden, schrijf niets.")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--json", action="store_true",
                        help="Output JSON-summary aan het eind.")
    parser.add_argument("--force", action="store_true",
                        help="Overschrijf bestaande target-bestanden.")
    parser.add_argument("--limit", type=int, default=0,
                        help="Beperk aantal te verwerken jsonl-bestanden (0 = alle).")
    args = parser.parse_args()

    if args.source_format == "omp":
        root = args.source if args.source is not None else omp_sessions_dir()
        if not root.exists():
            print(f"[error] bron-dir niet gevonden: {root}", file=sys.stderr)
            return 2
        return import_omp(root, args.vault / "01-raw" / "sessies", args)

    if args.source is not None:
        src_root: Path = args.source
        flat = True
    else:
        src_root = args.projects_dir
        flat = False
    out_dir: Path = args.vault / "01-raw" / "sessies"

    if not src_root.exists():
        print(f"[error] bron-dir niet gevonden: {src_root}", file=sys.stderr)
        return 2

    if not args.dry_run:
        out_dir.mkdir(parents=True, exist_ok=True)

    jsonl_files = collect_jsonl(src_root, flat)
    if args.limit:
        jsonl_files = jsonl_files[: args.limit]

    imported = 0
    skipped = 0
    errors = 0
    files_out: list[str] = []
    errors_detail: list[dict] = []
    imported_at = _utcnow_iso()

    for jp in jsonl_files:
        if _is_agent_invocation(jp):
            if args.verbose:
                print(f"[skip] {jp.name}: agent/plugin-aanroep, geen sessie")
            continue

        try:
            meta = parse_session(jp)
        except Exception as e:
            errors += 1
            errors_detail.append({"path": str(jp), "stage": "parse", "error": str(e)})
            if args.verbose:
                print(f"[err] parse {jp}: {e}", file=sys.stderr)
            continue

        if meta is None:
            if args.verbose:
                print(f"[skip] {jp.name}: no user turns")
            continue

        target = target_path(out_dir, meta)
        if target.exists() and not args.force:
            skipped += 1
            if args.verbose or not args.json:
                print(f"[skip] exists: {target}")
            continue

        body = render_body(meta, imported_at)

        if args.dry_run:
            imported += 1
            files_out.append(str(target))
            if args.verbose:
                print(f"[+] dry-run would write: {target} ({len(body)} bytes)")
            else:
                print(f"[+] dry-run {target}")
        else:
            try:
                target.write_text(body, encoding="utf-8")
                imported += 1
                files_out.append(str(target))
                if not args.json:
                    print(f"[+] imported {target}")
            except OSError as e:
                errors += 1
                errors_detail.append({"path": str(target), "stage": "write", "error": str(e)})
                if args.verbose:
                    print(f"[err] write {target}: {e}", file=sys.stderr)

    summary = {
        "imported": imported,
        "skipped": skipped,
        "errors": errors,
        "files": files_out,
        "errors_detail": errors_detail,
    }
    print_summary(summary, args.json)

    return 0 if errors == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
