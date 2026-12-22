#!/usr/bin/env python3
"""
import-cc-history.py — Importeer Claude Code history of native OMP-sessies als KennisBank-index.

Claude Code-bron: $HOME/.claude/projects/<cwd-slug>/<session-uuid>.jsonl.
OMP-bron: JSONL uit de actieve OMP session store. OMP-import schrijft uitsluitend
metadata naar $VAULT/01-raw/sessies/; het transcript blijft in de native store.

Per gesloten sessie komt er één raw-sessie-stub in $VAULT/01-raw/sessies/.
De OMP-stub bevat een `source_path` naar de native JSONL, geen prompt of transcripttekst.

Gebruik:
  python3 import-cc-history.py [--dry-run] [--verbose] [--json]
                               [--force] [--vault PATH] [--source PATH]
                               [--source-format {claude,omp}] [--projects-dir PATH]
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
from _session_stub import read_frontmatter  # noqa: E402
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


def render_omp_body(meta: dict, imported_at: str) -> str:
    """Write only session metadata; the OMP JSONL stays in its native store."""
    source_id = str(meta["session_id"])
    source_path = str(Path(meta["source_path"]).resolve())
    fm_lines = [
        "---",
        f"title: {json.dumps('OMP session ' + meta['date'], ensure_ascii=False)}",
        "type: raw-sessie",
        "source: omp-session",
        "source_format: omp",
        f"source_id: {json.dumps(source_id)}",
        f"source_path: {json.dumps(source_path, ensure_ascii=False)}",
        f"date: {meta['date']}",
        f"imported_at: {imported_at}",
        f"turns_user: {meta['user_turns']}",
        f"turns_assistant: {meta['assistant_turns']}",
        "tags: [omp-session, import-omp]",
        "status: raw",
    ]
    if meta.get("cwd"):
        fm_lines.append(f"cwd: {json.dumps(meta['cwd'], ensure_ascii=False)}")
    if meta.get("version") is not None:
        fm_lines.append(f"session_version: {json.dumps(meta['version'])}")
    if meta.get("models"):
        fm_lines.append(f"models: {json.dumps(meta['models'], ensure_ascii=False)}")
    fm_lines.append("---")
    body = "\n".join(fm_lines) + "\n\n" + "\n".join([
        f"# OMP session {meta['date']}",
        "",
        "## Doel",
        "Native OMP session; the source JSONL remains in OMP storage.",
        "",
        "## Samenvatting",
        f"Metadata stub for {meta['user_turns']} user and {meta['assistant_turns']} assistant turns.",
        "",
        "## Output",
        "",
        "## Nieuwe kennis",
        "_To be compiled by /wiki._",
        "",
        "## Vervolgacties",
        "",
        "## AI-verantwoording",
        f"- Model(len): {', '.join(meta['models']) if meta['models'] else 'onbekend'}",
        f"- Tool-use count: {meta['tool_use_count']}",
        "- Bron: OMP JSONL; niet gekopieerd naar de vault.",
        "",
    ])
    return body


def render_body(meta: dict, imported_at: str) -> str:
    if meta.get("source_format") == "omp":
        return render_omp_body(meta, imported_at)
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
    if meta.get("source_format") == "omp":
        suffix = re.sub(r"[^a-z0-9]", "", str(meta.get("session_id", "")).lower())
        return out_dir / f"raw-sessie-{meta['date']}-omp-{suffix}.md"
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
        description="Importeer Claude Code- of OMP-sessiehistory als metadata-stubs naar 01-raw/sessies/.")
    parser.add_argument("--vault", type=Path, default=VAULT_DEFAULT,
                        help=f"Vault root (default: {VAULT_DEFAULT})")
    parser.add_argument("--projects-dir", type=Path, default=CC_PROJECTS_DIR_DEFAULT,
                        help=f"CC projects directory (default: {CC_PROJECTS_DIR_DEFAULT})")
    parser.add_argument("--source", type=Path, default=None,
                        help="Bronmap met JSONL; voor Claude een platte archiefmap, voor OMP de sessiemap.")
    parser.add_argument("--source-format", choices=("claude", "omp"), default="claude",
                        help="Bronformaat (default: claude; OMP leest native sessie-opslag).")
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
        src_root = args.source if args.source is not None else omp_sessions_dir()
        # <project>/<session>.jsonl only: deeper files are subagent and advisor runs.
        flat = False
    elif args.source is not None:
        src_root = args.source
        flat = True
    else:
        src_root = args.projects_dir
        flat = False
    out_dir: Path = args.vault / "01-raw" / "sessies"

    if not src_root.exists():
        print(f"[error] bron-dir niet gevonden: {src_root}", file=sys.stderr)
        return 2

    jsonl_files = collect_jsonl(src_root, flat)
    active_skipped = 0
    if args.source_format == "omp":
        newest_by_id: dict[str, tuple[int, Path]] = {}
        for path in jsonl_files:
            header = read_header(path)
            if header is None:
                if args.verbose:
                    print(f"[skip] {path}: geen geldige OMP-sessionheader")
                continue
            session_id = str(header["id"])
            fingerprint = session_fingerprint(path)
            if fingerprint is None:
                continue
            previous = newest_by_id.get(session_id)
            if previous is None or fingerprint[1] > previous[0]:
                newest_by_id[session_id] = (fingerprint[1], path)
        live = live_session_ids(list(newest_by_id))
        if live is None:
            print("[error] OMP session lease check failed; no OMP stubs written", file=sys.stderr)
            return 2
        active_skipped = sum(1 for session_id in newest_by_id if session_id in live)
        jsonl_files = [path for session_id, (_, path) in newest_by_id.items() if session_id not in live]
    if args.limit:
        jsonl_files = jsonl_files[: args.limit]

    if not args.dry_run:
        out_dir.mkdir(parents=True, exist_ok=True)

    imported = 0
    skipped = active_skipped
    errors = 0
    files_out: list[str] = []
    errors_detail: list[dict] = []
    imported_at = _utcnow_iso()

    for jp in jsonl_files:
        before = session_fingerprint(jp) if args.source_format == "omp" else None
        if args.source_format == "claude" and _is_agent_invocation(jp):
            if args.verbose:
                print(f"[skip] {jp.name}: agent/plugin-aanroep, geen sessie")
            continue

        try:
            meta = parse_omp_session(jp) if args.source_format == "omp" else parse_session(jp)
        except Exception as e:
            errors += 1
            errors_detail.append({"path": str(jp), "stage": "parse", "error": str(e)})
            if args.verbose:
                print(f"[err] parse {jp}: {e}", file=sys.stderr)
            continue

        if meta is None:
            if args.verbose:
                print(f"[skip] {jp.name}: no user turns on the active branch")
            continue
        if args.source_format == "omp" and before != session_fingerprint(jp):
            skipped += 1
            if args.verbose:
                print(f"[skip] {jp.name}: OMP source changed during import; retry next run")
            continue

        target = target_path(out_dir, meta)
        # OMP moves a session file when its working directory changes: write the stub
        # again, or its source_path points at nothing and the session is never distilled.
        moved = (args.source_format == "omp" and target.exists()
                 and read_frontmatter(target).get("source_path") != str(jp.resolve()))
        if target.exists() and not args.force and not moved:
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
