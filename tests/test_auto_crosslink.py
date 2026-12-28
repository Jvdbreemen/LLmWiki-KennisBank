"""A graph node may carry source_file: null, and the crosslinker must skip it.

graphify's link layer writes tag and reference nodes with an explicit
``"source_file": null``. ``dict.get(key, "")`` returns None for those -- the
default only applies when the key is ABSENT -- so the next ``.startswith``
raised ``AttributeError: 'NoneType' object has no attribute 'startswith'`` and
every run after a ``graphify --update`` died. Reported against a vault of 2076
nodes, 232 of them without a source file (PR #169).
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _loader import load_script  # noqa: E402


class NullSourceFileTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_script("auto-crosslink.py")
        self.tmp = tempfile.TemporaryDirectory(prefix="kb-crosslink-")
        self.vault = Path(self.tmp.name)
        (self.vault / "02-wiki").mkdir(parents=True)
        self.mod.VAULT_ROOT = self.vault
        self.addCleanup(self.tmp.cleanup)

    def _article(self, name: str, body: str) -> Path:
        p = self.vault / "02-wiki" / name
        p.write_text(body, encoding="utf-8")
        return p

    def _graph(self):
        """One article node, one wiki neighbour, one link-layer tag node."""
        node_map = {
            "n1": {"source_file": "02-wiki/bron.md"},
            "n2": {"source_file": "02-wiki/buur.md"},
            "tag1": {"source_file": None},          # the link layer's own node
        }
        links = [
            {"source": "n1", "target": "tag1", "confidence_score": 0.99,
             "relation": "heeft_tag"},
            {"source": "n1", "target": "n2", "confidence_score": 0.90,
             "relation": "zie_ook"},
        ]
        return node_map, links

    def test_a_node_without_a_source_file_is_skipped_instead_of_crashing(self):
        article = self._article("bron.md", "# Bron\n\nTekst.\n")
        node_map, links = self._graph()
        self.mod.process_file(article, node_map, links, dry_run=False)
        self.assertIn("[[buur]]", article.read_text(encoding="utf-8"))

    def test_the_null_node_never_becomes_a_backlink(self):
        article = self._article("bron.md", "# Bron\n\nTekst.\n")
        node_map, links = self._graph()
        node_map["tag1"]["name"] = "journalistiek"
        self.mod.process_file(article, node_map, links, dry_run=False)
        text = article.read_text(encoding="utf-8")
        self.assertNotIn("journalistiek", text)
        self.assertEqual(text.count("Zie ook:"), 1)

    def test_a_dry_run_over_a_null_node_writes_nothing(self):
        before = "# Bron\n\nTekst.\n"
        article = self._article("bron.md", before)
        node_map, links = self._graph()
        self.mod.process_file(article, node_map, links, dry_run=True)
        self.assertEqual(article.read_text(encoding="utf-8"), before)

    def test_suggestions_are_deterministic_and_do_not_write(self):
        article = self._article("bron.md", "# Bron\n\nTekst.\n")
        node_map = {
            "n1": {"source_file": "02-wiki/bron.md"},
            "n2": {"source_file": "02-wiki/buur.md"},
            "n3": {"source_file": "02-wiki/andere.md"},
        }
        links = [
            {"source": "n1", "target": "n2", "confidence_score": 0.9,
             "relation": "references"},
            {"source": "n1", "target": "n3", "confidence_score": 0.9,
             "relation": "references"},
        ]
        before = article.read_text(encoding="utf-8")
        first = self.mod.suggestions_for_file(article, node_map, links)
        second = self.mod.suggestions_for_file(article, node_map, list(reversed(links)))
        self.assertEqual(first, second)
        self.assertEqual([item["stem"] for item in first], ["andere", "buur"])
        self.assertEqual(article.read_text(encoding="utf-8"), before)

    def test_suggestion_cli_json_reports_zero_writes(self):
        article = self._article("bron.md", "# Bron\n\nTekst.\n")
        graph_path = self.vault / "graph.json"
        graph_path.write_text(json.dumps({
            "nodes": [
                {"id": "n1", "source_file": "02-wiki/bron.md"},
                {"id": "n2", "source_file": "02-wiki/buur.md"},
            ],
            "links": [{"source": "n1", "target": "n2", "confidence_score": 0.9}],
        }), encoding="utf-8")
        self.mod.GRAPH_PATH = graph_path
        output = io.StringIO()
        argv = sys.argv
        sys.argv = ["auto-crosslink.py", "--suggest", "--json", str(article)]
        try:
            with contextlib.redirect_stdout(output):
                self.mod.main()
        finally:
            sys.argv = argv
        result = json.loads(output.getvalue())
        self.assertEqual(result["writes"], 0)
        self.assertEqual(result["suggestions"][0]["stem"], "buur")
        self.assertNotIn("Zie ook", article.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()


class ConceptHubRegressionTest(unittest.TestCase):
    """TASK-257: concept nodes must not become backlinks to their extractor article."""

    def setUp(self):
        self.mod = load_script("auto-crosslink.py")
        self.tmp = tempfile.TemporaryDirectory(prefix="kb-crosslink-hub-")
        self.vault = Path(self.tmp.name)
        (self.vault / "02-wiki").mkdir(parents=True)
        self.mod.VAULT_ROOT = self.vault
        self.addCleanup(self.tmp.cleanup)

    def _article(self, name: str, body: str = "# Artikel\n\nTekst.\n") -> Path:
        p = self.vault / "02-wiki" / name
        p.write_text(body, encoding="utf-8")
        return p

    def _doc(self, fid: str, path: str, label: str | None = None):
        return {"id": fid, "source_file": f"02-wiki/{path}",
                "file_type": "document", "label": label or fid}

    def _concept(self, cid: str, label: str, extractor: str):
        return {"id": cid, "label": label, "file_type": "concept",
                "source_file": f"02-wiki/{extractor}"}

    def test_three_observed_hubs_do_not_link_to_extractor_articles(self):
        ev = self._article("verwijderquery-vindt-alleen-wat-getagd-is.md")
        gat = self._article("gate-op-bestaande-data.md")
        ts = self._article("tussenstand-schrijven-tijdens-het-werk.md")
        hits = [self._article(n) for n in (
            "oralhistoryagent-billingblok.md",
            "exit-codes-uitleg.md",
            "halve-sweep.md",
        )]
        node_map = {
            "doc:oralhistoryagent-billingblok": self._doc(
                "doc:oralhistoryagent-billingblok", "oralhistoryagent-billingblok.md"),
            "doc:exit-codes-uitleg": self._doc(
                "doc:exit-codes-uitleg", "exit-codes-uitleg.md"),
            "doc:halve-sweep": self._doc(
                "doc:halve-sweep", "halve-sweep.md"),
            # extractor articles: real document nodes
            "doc:verwijderquery": self._doc(
                "doc:verwijderquery", "verwijderquery-vindt-alleen-wat-getagd-is.md",
                "Verwijderquery vindt alleen wat getagd is"),
            "doc:gate": self._doc(
                "doc:gate", "gate-op-bestaande-data.md", "Gate op bestaande data"),
            "doc:tussenstand": self._doc(
                "doc:tussenstand", "tussenstand-schrijven-tijdens-het-werk.md",
                "Tussenstand schrijven tijdens het werk"),
            # concept nodes carrying the source_file of the article that first named them
            "c:oral": self._concept(
                "c:oral", "OralHistoryAgent",
                "verwijderquery-vindt-alleen-wat-getagd-is.md"),
            "c:exit": self._concept(
                "c:exit", "Exit-codes die niet betekenen wat ze lijken",
                "gate-op-bestaande-data.md"),
            "c:sweep": self._concept(
                "c:sweep", "Half uitgevoerde sweep",
                "tussenstand-schrijven-tijdens-het-werk.md"),
        }
        # A matching article title for the Exit-codes concept (AC #2).
        node_map["doc:exit-codes"] = self._doc(
            "doc:exit-codes", "exit-codes-die-niet-betekenen-wat-ze-lijken.md",
            "Exit-codes die niet betekenen wat ze lijken")
        links = [
            {"source": "doc:oralhistoryagent-billingblok", "target": "c:oral",
             "confidence_score": 0.95, "relation": "references"},
            {"source": "doc:exit-codes-uitleg", "target": "c:exit",
             "confidence_score": 0.95, "relation": "references"},
            {"source": "doc:halve-sweep", "target": "c:sweep",
             "confidence_score": 0.95, "relation": "references"},
        ]
        for article in hits:
            rows = self.mod.suggestions_for_file(article, node_map, links)
            targets = [row["path"] for row in rows]
            for extractor in (ev, gat, ts):
                self.assertNotIn(f"02-wiki/{extractor.name}", targets,
                                 f"{article.name} mag niet naar extractor {extractor.name} linken")
        # The concept that is the title of an existing article links to that article.
        exit_rows = self.mod.suggestions_for_file(hits[1], node_map, links)
        self.assertEqual([row["stem"] for row in exit_rows],
                         ["exit-codes-die-niet-betekenen-wat-ze-lijken"])

    def test_document_node_edges_still_work(self):
        a = self._article("bron.md")
        node_map = {
            "doc:bron": self._doc("doc:bron", "bron.md"),
            "doc:buur": self._doc("doc:buur", "buur.md"),
        }
        links = [{"source": "doc:bron", "target": "doc:buur",
                  "confidence_score": 0.9, "relation": "zie_ook"}]
        rows = self.mod.suggestions_for_file(a, node_map, links)
        self.assertEqual([row["stem"] for row in rows], ["buur"])
