"""scripts/wiki-distill.py: the unattended wiki step. No model, no network: the model, find-similar and
the lint are injected; the vault is a temp dir."""
from __future__ import annotations

import datetime as dt
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))


def _load():
    spec = importlib.util.spec_from_file_location("wiki_distill", str(SCRIPTS_DIR / "wiki-distill.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


W = _load()
OLD = ("---\ntitle: \"T\"\ntype: wiki\nupdated: 2026-01-01\n---\n\n# T\n\n## Kernpunten\n- oud punt\n\n"
       "## Sessie-herkomst\n- oud punt: [[raw-sessie-a]]\n")
ART = {"title": "Test onderwerp", "definitie": "Een definitie.", "context": "Waarom.", "tags": ["Test", "x y"],
       "kernpunten": ["Dit is een voldoende lang kernpunt met \u2014 een streep", "Tweede kernpunt dat ook lang genoeg is"],
       "verbanden": ["Ander"]}


class HelpersTest(unittest.TestCase):
    def test_new_article_has_all_template_sections_and_wikilink_provenance(self):
        md = W.render_new(ART, "raw-sessie-2026-11-30-x-abcd1234", "2026-11-30", {"ander"})
        for sec in ("## Definitie", "## Context", "## Kernpunten", "## Verbanden", "## Bronnen", "## Sessie-herkomst"):
            self.assertIn(sec, md)
        self.assertIn(": [[raw-sessie-2026-11-30-x-abcd1234]]", md)
        self.assertNotIn("\u2014", md)
        self.assertIn("tags: [test, xy]", md)
        self.assertIn("- Zie ook: [[ander]]", md)

    def test_update_keeps_every_old_line_and_extends_todays_section(self):
        upd = W.render_update(OLD, ["nieuw punt dat lang genoeg is"], "raw-sessie-b", "2026-11-30")
        self.assertTrue(W.append_only(OLD, upd))
        self.assertLess(upd.index("## Aanvullingen"), upd.index("## Sessie-herkomst"))
        self.assertTrue(upd.rstrip().endswith("[[raw-sessie-b]]"))
        self.assertIn("updated: 2026-11-30", upd)
        upd2 = W.render_update(upd, ["tweede nieuw punt dat ook lang genoeg is"], "raw-sessie-c", "2026-11-30")
        self.assertEqual(upd2.count("## Aanvullingen (2026-11-30)"), 1)
        self.assertTrue(W.append_only(upd, upd2))

    def test_append_only_rejects_a_removed_or_rewritten_line(self):
        upd = W.render_update(OLD, ["nieuw punt dat lang genoeg is"], "raw-sessie-b", "2026-11-30")
        self.assertFalse(W.append_only(OLD, upd.replace("- oud punt\n", "")))
        self.assertFalse(W.append_only(OLD, upd.replace("- oud punt\n", "- ander punt\n")))

    def test_label_is_cut_at_a_word_boundary(self):
        self.assertEqual(W.label("Eerste deel; tweede deel dat veel te lang is voor een label en dus wegvalt hier nog meer tekst"), "Eerste deel")
        lab = W.label("een heel lang punt zonder puntkomma " * 4)
        self.assertTrue(lab.endswith("...") and len(lab) <= 76)

    def test_digest_is_bounded_and_keeps_the_tail(self):
        d = W.digest("a" * 100000 + "TAIL")
        self.assertLessEqual(len(d), W.DIGEST_CHARS + 100)
        self.assertTrue(d.endswith("TAIL"))

    def test_json_from_fenced_and_prose(self):
        self.assertEqual(W.json_from('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(W.json_from('Hier: {"a": 2} klaar'), {"a": 2})

    def test_lint_reads_the_real_json_shape_and_fails_closed(self):
        real = ('{"articles": 3, "warnings": [{"file": "a.md", "type": "missing", "detail": "x"},'
                '{"file": "b.md", "type": "path-only", "detail": "y"}, {"file": "c.md", "type": "dangling", "detail": "z"}]}')
        orig = W.run_py
        try:
            W.run_py = lambda v, s, *a, timeout=0: (0, real)
            self.assertEqual(W.lint_hard(Path(".")), {"a", "c"})
            W.run_py = lambda v, s, *a, timeout=0: (1, "not json")
            with self.assertRaises(RuntimeError):
                W.lint_hard(Path("."))
        finally:
            W.run_py = orig


class StdinTest(unittest.TestCase):
    def test_run_py_does_not_hang_on_a_script_that_reads_stdin(self):
        """distill-notify.py reads stdin first: an inherited open stdin hung the nightly run for 60 s."""
        with tempfile.TemporaryDirectory() as tmp:
            v = Path(tmp) / "v"
            (v / ".claude" / "scripts").mkdir(parents=True)
            (v / ".claude" / "scripts" / "distill-notify.py").write_text("import sys\nsys.stdin.read()\nprint('marked')\n", encoding="utf-8")
            driver = Path(tmp) / "driver.py"
            driver.write_text(
                "import sys, subprocess, importlib.util\nsubprocess.CREATE_NO_WINDOW = 0\n"
                "spec = importlib.util.spec_from_file_location('wd', %r)\nm = importlib.util.module_from_spec(spec)\n"
                "sys.path.insert(0, %r)\nspec.loader.exec_module(m)\n"
                "from pathlib import Path\nrc, out = m.run_py(Path(%r), 'distill-notify.py', '--mark', 'x', timeout=20)\nprint(rc, out.strip())\n"
                % (str(SCRIPTS_DIR / "wiki-distill.py"), str(SCRIPTS_DIR), str(v)), encoding="utf-8")
            p = subprocess.Popen([sys.executable, str(driver)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)   # stdin stays open
            try:
                p.wait(timeout=15)          # communicate() would close stdin and hide the hang
                self.assertEqual(p.stdout.read().strip(), "0 marked")
            except subprocess.TimeoutExpired:
                p.kill()
                self.fail("run_py hung on an open stdin")


class DistillTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self.tmp.name) / "v"
        (self.vault / "02-wiki").mkdir(parents=True)
        (self.vault / "01-raw" / "sessies").mkdir(parents=True)
        (self.vault / "01-raw" / "sessies" / "raw-sessie-2026-11-30-x-abcd1234.md").write_text(
            "---\nsource_id: abcd1234-0\nsource_path: C:\\x\\2026-11-30-s-abcd1234.jsonl\n---\n## Samenvatting\n"
            "Imported from Claude Code session history. 3 turns.\n## Nieuwe kennis\n_To be compiled by /wiki._\n", encoding="utf-8")
        self.calls, self.marked = [], []
        self._orig = W.run_py

        def fake(v, script, *a, timeout=0):
            self.calls.append(script)
            if script == "distill-notify.py":
                self.marked.extend(a[1:])
            return 0, ""
        W.run_py = fake
        self._strip = W.strip_text
        self.deadline = dt.datetime.now() + dt.timedelta(hours=1)

    def tearDown(self):
        W.run_py = self._orig
        W.strip_text = self._strip
        self.tmp.cleanup()

    def _run(self, stems, llm, sim=None, lint=lambda v: set(), deadline=None):
        sim = sim or (lambda v, q: {"path": None, "score": 0.0, "above_threshold": False})
        return W.distill(self.vault, stems, deadline or self.deadline, 30, False, say=lambda m: None, llm=llm, sim=sim, lint=lint)

    def test_new_article_stub_and_watermark(self):
        W.strip_text = lambda v, s: "x" * 6000
        out = self._run(["2026-11-30-s-abcd1234"], lambda p, **k: {"summary": "samenvatting", "articles": [ART]})
        self.assertEqual(out["new"], 1)
        self.assertTrue((self.vault / "02-wiki" / "test-onderwerp.md").exists())
        self.assertEqual(self.marked, ["2026-11-30-s-abcd1234"])
        self.assertNotIn("_To be compiled", (self.vault / "01-raw" / "sessies" / "raw-sessie-2026-11-30-x-abcd1234.md").read_text(encoding="utf-8"))

    def test_the_article_limit_marks_only_what_was_written(self):
        W.strip_text = lambda v, s: "x" * 6000
        titles = iter(range(100))
        llm = lambda p, **k: {"summary": "s", "articles": [{**ART, "title": f"Onderwerp {next(titles)}"} for _ in range(2)]}
        sim = lambda v, q: {"path": None, "score": 0.0, "above_threshold": False}
        stems = [f"2026-11-30-s{i}-abcd1234" for i in range(3)]
        out = W.distill(self.vault, stems, self.deadline, 2, False, say=lambda m: None, llm=llm, sim=sim, lint=lambda v: set())
        self.assertEqual((out["new"], self.marked), (2, stems[:1]))
        self.marked.clear()
        out = W.distill(self.vault, stems, self.deadline, 1, False, say=lambda m: None, llm=llm, sim=sim, lint=lambda v: set())
        self.assertEqual((out["new"], self.marked), (1, []))

    def test_a_lint_rejected_article_is_removed(self):
        W.strip_text = lambda v, s: "x" * 6000
        out = self._run(["2026-11-30-s-abcd1234"], lambda p, **k: {"summary": "s", "articles": [ART]}, lint=lambda v: {"test-onderwerp"})
        self.assertFalse((self.vault / "02-wiki" / "test-onderwerp.md").exists())
        self.assertEqual(out["reverted"], ["test-onderwerp"])

    def test_a_broken_lint_reverts_everything(self):
        W.strip_text = lambda v, s: "x" * 6000

        def boom(v):
            raise RuntimeError("no json")
        out = self._run(["2026-11-30-s-abcd1234"], lambda p, **k: {"summary": "s", "articles": [ART]}, lint=boom)
        self.assertFalse((self.vault / "02-wiki" / "test-onderwerp.md").exists())
        self.assertEqual(out["new"], 0)

    def test_failed_extraction_is_not_marked_but_a_small_transcript_is(self):
        W.strip_text = lambda v, s: "y" * 6000 if "big" in s else "kort"
        out = self._run(["2026-11-30-big-abcd1234", "2026-11-30-small-eeee0000"], lambda p, **k: None)
        self.assertNotIn("2026-11-30-big-abcd1234", self.marked)
        self.assertIn("2026-11-30-small-eeee0000", self.marked)

    def test_an_existing_article_is_extended_in_a_dirty_vault(self):
        ex = self.vault / "02-wiki" / "bestaand.md"
        ex.write_text(OLD, encoding="utf-8")
        W.strip_text = lambda v, s: "q" * 6000
        point = "Nieuw punt dat lang genoeg is voor de lijst"

        def llm(p, **k):
            if "Welke kandidaat" in p:
                return {"new": [point]}
            return {"summary": "s", "articles": [{"title": "Bestaand", "definitie": "d", "context": "c", "kernpunten": [point], "tags": ["t"]}]}
        out = self._run(["2026-11-30-s-abcd1234"], llm, sim=lambda v, q: {"path": str(ex), "score": 0.9, "above_threshold": True})
        got = ex.read_text(encoding="utf-8")
        self.assertEqual(out["updated"], 1)
        self.assertTrue(W.append_only(OLD, got))
        self.assertIn("Nieuw punt", got)

    def test_a_destructive_update_is_refused_and_the_article_stays_as_it_was(self):
        ex = self.vault / "02-wiki" / "bestaand.md"
        ex.write_text(OLD, encoding="utf-8")
        W.strip_text = lambda v, s: "q" * 6000
        point = "Nieuw punt dat lang genoeg is voor de lijst"

        def llm(p, **k):
            if "Welke kandidaat" in p:
                return {"new": [point]}
            return {"summary": "s", "articles": [{"title": "Bestaand", "definitie": "d", "context": "c", "kernpunten": [point], "tags": ["t"]}]}
        orig = W.render_update
        W.render_update = lambda old, pts, prov, today: old.replace("- oud punt\n", "")      # a bug that drops a line
        try:
            out = self._run(["2026-11-30-s-abcd1234"], llm, sim=lambda v, q: {"path": str(ex), "score": 0.9, "above_threshold": True})
        finally:
            W.render_update = orig
        self.assertEqual(out["updated"], 0)
        self.assertEqual(ex.read_text(encoding="utf-8"), OLD)

    def test_nothing_starts_after_the_deadline(self):
        W.strip_text = lambda v, s: "x" * 6000
        out = self._run(["2026-11-30-s-abcd1234"], lambda p, **k: {"summary": "s", "articles": [ART]},
                        deadline=dt.datetime.now() - dt.timedelta(seconds=1))
        self.assertEqual(out["results"], [])
        self.assertEqual(self.marked, [])


if __name__ == "__main__":
    unittest.main()
