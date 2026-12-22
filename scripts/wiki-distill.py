#!/usr/bin/env python3
"""wiki-distill.py - the wiki step of /destilleer, run without a session driving it.

Stripped transcript -> one extraction call -> per candidate: find-similar -> UPDATE (append only)
or NEW article from the template -> provenance as [[raw-sessie-...]] -> kb-normalize -> kb-lint
-> revert what the lint rejects -> fill the import stub -> watermark (distill-notify --mark)
for the transcripts that went through.

The model is whatever _llm.generate() resolves (the KB_LLM_* settings: local ollama first,
cloud only when configured), so a nightly job can run this with no interactive session.

Safety rules, each with a test in tests/test_wiki_distill.py:
- An existing article is never rewritten: new key points are appended under
  "## Aanvullingen (<date>)" and every old line must still be there, in order (append_only).
  safe-edit.py is not used because it refuses in any vault with an unrelated dirty file.
- The lint is fail-closed: an article with missing/dangling provenance, or a lint that cannot
  be read, is reverted (new file removed, updated file restored with git).
- Child processes get a closed stdin: distill-notify.py reads stdin first and hangs on an open one.
- A transcript is marked as distilled only when it went through; a failed one is offered again.

Usage:
  wiki-distill.py --pending [--minutes 60 | --deadline 04:40] [--max-articles 30] [--dry-run]
  wiki-distill.py --stems <stem> [<stem> ...]
Stdlib only. Exit 0 when the step ran (also when nothing was pending), 1 on an operational error.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _vaultpath import vault_root  # noqa: E402

DIGEST_CHARS = 40000
MAX_ARTICLES_PER_STEM = 3
MIN_TEXT = 4000
LLM_TIMEOUT = 900.0

SYSTEM = ("Je bent de redacteur van een persoonlijke kennisbank (Nederlands, geen em dashes). Je haalt uit een "
          "werksessie alleen DUURZAME kennis: patronen, oorzaken, beslissingen met reden, feiten die later nog "
          "kloppen. Geen taakstatus, geen dagverslag, geen geheimen. Elk kernpunt staat op zichzelf en is controleerbaar. "
          "Verzin niets: wat niet in de tekst staat, laat je weg. Antwoord met uitsluitend JSON.")

EXTRACT = """Hieronder staat de platte gesprekstekst van een sessie (stem: {stem}).
Geef JSON met precies deze velden:
{{"summary": "2-4 zinnen: wat gebeurde er in deze sessie",
 "articles": [{{"title": "korte zelfstandige titel (onderwerp, geen zin over de sessie)",
               "definitie": "2-3 zinnen",
               "context": "1-3 zinnen waarom dit ertoe doet",
               "kernpunten": ["1-6 zelfstandige, concrete punten"],
               "tags": ["2-5 kleine letters"],
               "verbanden": ["titels van verwante onderwerpen, mag leeg"]}}]}}
Maximaal {n} artikelen, alleen onderwerpen met blijvende waarde. Is er niets blijvends: "articles": [].

TEKST:
{text}"""

NEWPOINTS = """Bestaand wiki-artikel:
{old}

Kandidaat-kernpunten uit een nieuwe sessie:
{cand}

Welke kandidaat-punten voegen echt iets toe dat het artikel nog NIET zegt (ook niet in andere woorden)?
Antwoord JSON: {{"new": ["exact de tekst van de punten die nieuw zijn"]}}. Is er niets nieuws: {{"new": []}}."""


# ---------------------------------------------------------------- LLM
def json_from(text):
    """The first complete JSON object in the model answer (fences and prose around it tolerated), or None."""
    import _llmjson
    return _llmjson.first_object(text) if text else None


def llm_json(prompt, system=SYSTEM, timeout=LLM_TIMEOUT):
    """The configured provider chain (_llm.generate); the JSON object or None."""
    import _llm
    return json_from(_llm.generate(prompt, system, timeout))


# ---------------------------------------------------------------- text helpers
def slugify(title: str) -> str:
    s = title.lower()
    for a, b in (("ë", "e"), ("é", "e"), ("è", "e"), ("ï", "i"), ("ö", "o"), ("ü", "u"), ("á", "a"), ("ó", "o")):
        s = s.replace(a, b)
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:90].strip("-")


def digest(text: str, limit: int = DIGEST_CHARS) -> str:
    """Head + evenly sampled middle + tail, so a long session is represented end to end."""
    if len(text) <= limit:
        return text
    head, tail = text[: limit // 4], text[-limit // 4:]
    mid = text[len(head): len(text) - len(tail)]
    k = 8
    step, part = max(1, len(mid) // k), (limit - len(head) - len(tail)) // k
    return head + "\n[...]\n" + "\n[...]\n".join(mid[i * step: i * step + part] for i in range(k)) + "\n[...]\n" + tail


def clean_points(points) -> list[str]:
    out = []
    for p in points or []:
        p = re.sub(r"\s+", " ", str(p)).replace("—", ",").replace("–", "-").strip()
        if 15 <= len(p) <= 500 and p not in out:
            out.append(p)
    return out


def label(p: str, n: int = 70) -> str:
    """Short provenance label: the first clause, cut at a word boundary, never mid-word."""
    p = re.split(r";", p, maxsplit=1)[0].strip() if len(p) > n else p
    if len(p) > n:
        p = p[:n].rsplit(" ", 1)[0].rstrip(" ,.-") + "..."
    return p.replace(":", " -")


def render_new(art: dict, prov_stem: str, today: str, known: set | None = None) -> str:
    pts = clean_points(art.get("kernpunten"))
    tags = [re.sub(r"[^a-z0-9-]", "", str(t).lower()) for t in (art.get("tags") or [])][:5]
    tags = [t for t in tags if t] or ["distill"]
    title = re.sub(r"\s+", " ", str(art["title"])).replace('"', "'").strip()
    verb = [v for v in (art.get("verbanden") or []) if isinstance(v, str) and v.strip()][:4]
    known = known or set()
    lines = [f"---\ntitle: \"{title}\"\ntype: wiki\ntags: [{', '.join(tags)}]\nstatus: concept\ncreated: {today}\nupdated: {today}\nauthor: wiki-distill\n---\n",
             f"# {title}\n", "## Definitie", str(art.get("definitie", "")).strip() + "\n", "## Context", str(art.get("context", "")).strip() + "\n",
             "## Kernpunten"] + [f"- {p}" for p in pts] + ["", "## Verbanden"]
    lines += [f"- Zie ook: [[{slugify(v)}]]" if slugify(v) in known else f"- Zie ook: {v}" for v in verb] or ["- Zie ook:"]
    lines += ["", "## Bronnen", "", "## Sessie-herkomst"] + [f"- {label(p)}: [[{prov_stem}]]" for p in pts]
    return "\n".join(lines) + "\n"


def append_only(old: str, new: str) -> bool:
    """True when `new` is `old` plus additions: every old line still present, in order (updated: may change)."""
    ol = [l for l in old.splitlines() if not l.startswith("updated:")]
    it = iter(l for l in new.splitlines() if not l.startswith("updated:"))
    return all(any(l == x for x in it) for l in ol)


def render_update(old: str, new_points: list[str], prov_stem: str, today: str) -> str:
    """Append only: new points under '## Aanvullingen (today)' (today's section is extended, not repeated),
    provenance lines at the end."""
    head = f"## Aanvullingen ({today})"
    bullets = "\n".join(f"- {p}" for p in new_points) + "\n"
    prov = "\n".join(f"- {label(p)}: [[{prov_stem}]]" for p in new_points) + "\n"
    m = re.search(rf"^{re.escape(head)}\s*$", old, re.M)
    if m:
        nxt = re.search(r"^## ", old[m.end():], re.M)
        end = m.end() + nxt.start() if nxt else len(old)
        body = old[:end].rstrip("\n") + "\n" + bullets + ("\n" + old[end:] if nxt else "")
    else:
        s = re.search(r"^## Sessie-herkomst\s*$", old, re.M)
        add = "\n" + head + "\n" + bullets
        if s:
            body = old[: s.start()].rstrip("\n") + "\n" + add + "\n" + old[s.start():]
        else:
            body = old.rstrip("\n") + "\n" + add + "\n## Sessie-herkomst\n"
    body = body.rstrip("\n") + "\n" + prov
    return re.sub(r"^updated:.*$", f"updated: {today}", body, count=1, flags=re.M)


# ---------------------------------------------------------------- vault glue
def run_py(vault: Path, script: str, *args: str, timeout: int = 300):
    """Run a vault script with a CLOSED stdin (distill-notify.py reads stdin first and hangs on an open one)."""
    env = {**os.environ, "KENNISBANK_VAULT": str(vault), "PYTHONIOENCODING": "utf-8"}
    r = subprocess.run([sys.executable, "-I", str(vault / ".claude" / "scripts" / script), *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env=env, timeout=timeout, stdin=subprocess.DEVNULL,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return r.returncode, r.stdout


def strip_text(vault: Path, stem: str) -> str | None:
    from _omp_session import live_session_ids, parse_version_key, version_matches
    from _session_stub import find_omp_stub, read_frontmatter

    version = parse_version_key(stem)
    if version is not None:
        session_id, _, _ = version
        stub = find_omp_stub(vault, session_id)
        if stub is None:
            return None
        metadata = read_frontmatter(stub)
        if metadata.get("source_format") != "omp" or str(metadata.get("source_id")) != session_id:
            return None
        source = metadata.get("source_path")
        if not isinstance(source, str):
            return None
        src = Path(source)
        live = live_session_ids([session_id])
        if live is None or session_id in live or not version_matches(src, stem):
            return None
        rc, out = run_py(vault, "strip-transcript.py", str(src), timeout=300)
        live_after = live_session_ids([session_id])
        if rc != 0 or live_after is None or session_id in live_after or not version_matches(src, stem):
            return None
        return out

    src = vault / "01-raw" / "transcripts" / f"{stem}.jsonl"
    if not src.exists():
        return ""
    rc, out = run_py(vault, "strip-transcript.py", str(src), timeout=300)
    return out if rc == 0 else ""


def find_stub(vault: Path, stem: str):
    """Return the provenance stub for an archived or OMP transcript version."""
    from _omp_session import parse_version_key
    from _session_stub import find_omp_stub

    version = parse_version_key(stem)
    if version is not None:
        stub = find_omp_stub(vault, version[0])
        return stub.stem if stub else None
    sid8 = stem.rsplit("-", 1)[-1]
    best = None
    for p in sorted((vault / "01-raw" / "sessies").glob("raw-sessie-*.md"), reverse=True):
        head = p.read_text(encoding="utf-8", errors="replace")[:700]
        if f"{stem}.jsonl" in head:
            return p.stem
        if best is None and re.search(rf"^source_id:\s*\"?{sid8}", head, re.M):
            best = p.stem
    return best


def similar(vault: Path, query: str) -> dict:
    rc, out = run_py(vault, "find-similar.py", query, timeout=180)
    try:
        return json.loads(out)
    except Exception:  # noqa: BLE001
        return {"path": None, "score": 0.0, "above_threshold": False}


def lint_hard(vault: Path) -> set[str]:
    """Stems with missing/dangling provenance. kb-lint --json: {"warnings": [{"file","type","detail"}]}. Raises when unreadable."""
    rc, out = run_py(vault, "kb-lint.py", "--json", timeout=300)
    try:
        d = json.loads(out)
    except Exception:  # noqa: BLE001
        raise RuntimeError("kb-lint --json gave no JSON: cannot vouch for the new articles")
    return {Path(w["file"]).stem for w in d.get("warnings", []) if isinstance(w, dict) and w.get("type") in ("missing", "dangling")}


def git_revert(vault: Path, stem: str, was_new: bool) -> None:
    f = vault / "02-wiki" / f"{stem}.md"
    if was_new:
        f.unlink(missing_ok=True)
    else:
        subprocess.run(["git", "-C", str(vault), "checkout", "--", f"02-wiki/{stem}.md"], capture_output=True, timeout=60, stdin=subprocess.DEVNULL)


def enrich_stub(vault: Path, res: dict) -> None:
    """Fill the import stub's placeholder with the summary and the articles written from it."""
    prov = res.get("prov")
    if not prov or not res.get("summary"):
        return
    p = vault / "01-raw" / "sessies" / f"{prov}.md"
    from _session_stub import read_frontmatter
    if read_frontmatter(p).get("source_format") == "omp":
        return
    t = p.read_text(encoding="utf-8", errors="replace")
    if "_To be compiled by /wiki._" not in t:
        return
    arts = res["new"] + res["updated"]
    block = "Wiki-destillatie: " + (", ".join(f"[[{a}]]" for a in arts) if arts else "geen blijvende kennis gevonden") + "."
    t = t.replace("_To be compiled by /wiki._", block, 1)
    t = re.sub(r"(## Samenvatting\n)Imported from Claude Code session history\.[^\n]*", lambda m: m.group(1) + res["summary"], t, count=1)
    p.write_text(t, encoding="utf-8")


# ---------------------------------------------------------------- the step
def process_stem(vault, stem, today, budget, say, llm, sim, dry_run=False, text=None) -> dict:
    res = {"stem": stem, "new": [], "updated": [], "skipped": [], "ok": False}
    text = strip_text(vault, stem) if text is None else text
    if text is None:
        res["note"] = "OMP source is live, changed, or unavailable; version remains pending"
        return res
    if len(text) < MIN_TEXT:
        res.update(ok=True, note=f"too small ({len(text)} chars), nothing to distil")
        return res
    prov = find_stub(vault, stem)
    if not prov:
        res["note"] = "no raw-sessie stub for this transcript: provenance impossible (run import-cc-history.py first)"
        return res
    obj = llm(EXTRACT.format(stem=stem, n=MAX_ARTICLES_PER_STEM, text=digest(text)))
    if not isinstance(obj, dict):
        res["note"] = "extraction failed: no JSON from the model"
        return res
    res["summary"] = str(obj.get("summary", ""))[:600]
    wiki = vault / "02-wiki"
    arts = [a for a in (obj.get("articles") or [])[:MAX_ARTICLES_PER_STEM] if isinstance(a, dict)]
    known = {p.stem for p in wiki.glob("*.md")} | {slugify(str(a.get("title", ""))) for a in arts}
    for art in arts:
        pts = clean_points(art.get("kernpunten"))
        slug = slugify(str(art.get("title", "")))
        if not slug or not pts:
            continue
        if budget["left"] <= 0:
            res["skipped"].append(f"{slug} (article budget)")
            res["over_budget"] = True
            continue
        hit = sim(vault, f"{art['title']}. {art.get('definitie', '')}")
        if hit.get("above_threshold") and hit.get("path"):
            path = Path(hit["path"]) if Path(hit["path"]).is_absolute() else vault / hit["path"]
            old = path.read_text(encoding="utf-8", errors="replace")
            nw = llm(NEWPOINTS.format(old=old[:9000], cand=json.dumps(pts, ensure_ascii=False)))
            fresh = [p for p in clean_points(nw.get("new")) if p in pts] if isinstance(nw, dict) else []
            if not fresh:
                res["skipped"].append(f"{path.stem} (nothing new)")
                continue
            new_text = render_update(old, fresh, prov, today)
            if not append_only(old, new_text):
                res["skipped"].append(f"{path.stem} (append-only check failed)")
                continue
            if not dry_run:
                path.write_text(new_text, encoding="utf-8")
            res["updated"].append(path.stem)
            budget["left"] -= 1
        else:
            target = wiki / f"{slug}.md"
            if target.exists():
                res["skipped"].append(f"{slug} (exists)")
                continue
            if not dry_run:
                target.write_text(render_new(art, prov, today, known), encoding="utf-8")
            res["new"].append(slug)
            budget["left"] -= 1
    if not dry_run:
        for s in res["new"] + res["updated"]:
            run_py(vault, "kb-normalize.py", str(wiki / f"{s}.md"), timeout=60)
    if res.get("over_budget"):      # not marked: the next run offers the rest again
        res["note"] = "article limit reached; transcript stays pending"
        return res
    res["ok"] = True
    res["prov"] = prov
    return res


def distill(vault: Path, stems: list[str], deadline: dt.datetime | None = None, max_articles: int = 30, dry_run: bool = False,
            say=print, llm=llm_json, sim=similar, lint=lint_hard) -> dict:
    today = dt.date.today().isoformat()
    budget = {"left": max_articles}
    results, mark = [], []
    for stem in stems:
        if deadline and dt.datetime.now() >= deadline:
            say(f"wiki-distill: deadline reached, {len(stems) - len(results)} transcripts stay pending")
            break
        if budget["left"] <= 0:
            say(f"wiki-distill: article limit reached, {len(stems) - len(results)} transcripts stay pending")
            break
        t0 = time.time()
        try:
            r = process_stem(vault, stem, today, budget, say, llm, sim, dry_run)
        except Exception as ex:  # noqa: BLE001
            r = {"stem": stem, "ok": False, "new": [], "updated": [], "skipped": [], "note": f"error: {str(ex)[:120]}"}
        say(f"wiki-distill: {stem} ok={r['ok']} new={r['new']} updated={r['updated']} ({time.time() - t0:.0f}s) {r.get('note', '')}")
        results.append(r)
    touched = {s for r in results for s in r["new"] + r["updated"]}
    reverted = []
    if touched and not dry_run:
        try:
            bad = lint(vault) & touched
        except Exception as ex:  # noqa: BLE001  fail closed: an article nobody could check does not stay
            say(f"wiki-distill: lint unavailable ({ex}); reverting everything this run wrote")
            bad = set(touched)
        for r in results:
            for key, was_new in (("new", True), ("updated", False)):
                for s in list(r[key]):
                    if s in bad:
                        git_revert(vault, s, was_new)
                        r[key].remove(s)
                        reverted.append(s)
        if reverted:
            say(f"wiki-distill: lint rejected and reverted {reverted}")
    if not dry_run:
        for r in results:
            if r["ok"]:
                try:
                    enrich_stub(vault, r)
                except Exception as ex:  # noqa: BLE001
                    say(f"wiki-distill: stub enrich failed for {r['stem']}: {ex}")
                mark.append(r["stem"])
        if mark:
            try:
                rc, _ = run_py(vault, "distill-notify.py", "--mark", *mark, timeout=60)
                if rc != 0:
                    raise RuntimeError(f"rc={rc}")
            except Exception as ex:  # noqa: BLE001
                say(f"wiki-distill: watermark NOT written ({ex}); offered again next run: {mark}")
                mark = []
        if touched - set(reverted):
            (vault / "graphify-out").mkdir(exist_ok=True)
            (vault / "graphify-out" / ".needs-rebuild").touch()
    return {"results": results, "marked": mark, "reverted": reverted,
            "new": sum(len(r["new"]) for r in results), "updated": sum(len(r["updated"]) for r in results)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--pending", action="store_true", help="every transcript not yet in the .distilled watermark (newest first)")
    g.add_argument("--stems", nargs="+", help="these transcript stems")
    ap.add_argument("--with-omp", action="store_true",
                    help="also closed OMP sessions; their unredacted text goes to the configured model")
    ap.add_argument("--minutes", type=float, help="stop starting new transcripts after this many minutes")
    ap.add_argument("--deadline", help="HH:MM today (or tomorrow when already past): stop starting new transcripts")
    ap.add_argument("--max-articles", type=int, default=30)
    ap.add_argument("--dry-run", action="store_true", help="extract and report; write nothing, mark nothing")
    a = ap.parse_args(argv)
    vault = vault_root()
    stems, unchecked = a.stems, False
    if stems and not a.with_omp and any(s.startswith("omp:") for s in stems):
        ap.error("an OMP session needs --with-omp: its unredacted text goes to the configured model")
    if a.pending:
        rc, out = run_py(vault, "distill-notify.py", "--list-pending", *(["--with-omp"] if a.with_omp else []), timeout=120)
        if rc not in (0, 3):   # 3: OMP could not be checked, the archive is listed
            print("wiki-distill: cannot list pending transcripts", file=sys.stderr)
            return 1
        stems, unchecked = list(reversed(out.split())), rc == 3
    deadline = None
    if a.minutes:
        deadline = dt.datetime.now() + dt.timedelta(minutes=a.minutes)
    if a.deadline:
        h, m = (int(x) for x in a.deadline.split(":"))
        deadline = dt.datetime.now().replace(hour=h, minute=m, second=0, microsecond=0)
        if deadline < dt.datetime.now():
            deadline += dt.timedelta(days=1)
    out = distill(vault, stems, deadline, a.max_articles, a.dry_run)
    print(f"wiki-distill: {out['new']} new, {out['updated']} updated, {len(out['marked'])} marked, {len(out['reverted'])} reverted")
    if unchecked:
        print("wiki-distill: OMP could not say which sessions are closed; they stay pending", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
