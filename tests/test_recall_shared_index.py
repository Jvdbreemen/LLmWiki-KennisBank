"""One index connection per prompt, and no scan twice.

The prompt hook searches kb-index.db twice with the same query vector: the wiki
block and the memory block. Each search used to open its own read-only
connection, a third one answered index_is_gated(), and both searches ran the
same brute-force vec0 KNN over every layer. ``kb-recall.shared_index()`` lets
the hook do all of it on one connection.

The contract these tests pin is OUTPUT IDENTITY, not speed: inside the shared
block wiki_hits() and memory_hits() must return exactly what they return
outside it (order, score, cos, fts), for every fusion mode and with or without
query text. Speed is then a matter of counting connections opened on
kb-index.db and KNN statements run. Per prompt that was 3 and 2. It is 1 and,
depending on the layout of the index (see tests/test_vec_layout.py and
tests/test_bit_layout.py):

  - layout 3, a bit vector next to every float vector: the wiki search
    scans the floats of its layer (its pool is the whole layer, 4096, which
    no shortlist serves); the memory search takes 1 KNN over the bits of its
    layer, followed by one statement that reads the exact distance of the
    shortlisted documents. The memory floats are not scanned, unless its pool
    holds two documents at exactly the same distance: that layer is then
    scanned after all. The vault fixture has such a pair in its memory layer
    (two documents with the query's own vector), so its count is 2 float
    scans; the same vault without the pair scans the wiki floats only;
  - layout 2, vectors stored per layer: 2 KNN over the floats, each inside
    one layer's partition, for a pool of 4096 (wiki) and 20 (memory);
  - layout 1, an index from before that: 1 KNN over every layer, shared by
    both searches.

Every test class runs on all three layouts. The base classes are layout 2 as
commit 95fbfd4 made it, the ``...OldLayoutTest`` classes layout 1 as v0.41.0
made it (both from the frozen statements in tests/_legacy_index.py), and the
``...BitLayoutTest`` classes the layout the module under test makes.

Real index, fake vectors, no embedding model. The vectors have 8 dimensions
because layout 3 needs a multiple of 8; the last four are zero, so every
cosine is that of the first four.

The bit vectors are used only in the setting they were measured in (2560
dimensions and a layer of more than 2000 vectors, see
``_kbindex.SHORTLIST_MIN_DIM`` and ``SHORTLIST_MIN_LAYER``). The
``...BitLayoutTest`` classes lift those conditions to show the mechanism on
this small fixture, and each has a test with the constants as shipped: an
index of 8 dimensions and a dozen documents is then searched by scanning the
floats, as on layout 2.
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import _kbindex  # noqa: E402
from tests import _legacy_index as legacy  # noqa: E402

DIM = 8
PAD = [0.0] * 4
EMBED_ID = "ollama:test"
QUERY = [0.9, 0.3, 0.2, 0.1] + PAD
PROMPT = "retrieval hook question about the index"
# Needles for the statement trace. Chosen from the fixed part of each
# statement: Python before 3.11 traces the SQL without its bound values.
KNN_SQL = "FROM vec_docs WHERE embedding MATCH"        # a scan of float vectors
BIT_SQL = "FROM vec_docs WHERE embedding_bit MATCH"    # a scan of bit vectors
RESCORE_SQL = "vec_distance_L2(embedding"              # exact distances by doc_id
LAYER_SQL = "AND layer ="
META_SQL = "FROM meta WHERE key"
COUNT_SQL = "count(*) FROM docs"

# (stem, vector, body). Cosines against QUERY run from 1.0 down to below both
# floors (wiki 0.50, memory 0.45); the far documents still carry a query term,
# so the lexical arm has something the vector arm would have dropped.
WIKI_DOCS = [
    ("w-near", [0.9, 0.3, 0.2, 0.1], "retrieval hook design for the wiki layer"),
    ("w-close", [0.8, 0.4, 0.2, 0.1], "index maintenance notes"),
    ("w-mid", [0.5, 0.5, 0.5, 0.1], "retrieval latency measurements"),
    ("w-side", [0.6, 0.1, 0.7, 0.2], "question templates"),
    ("w-far", [0.0, 0.1, 0.2, 0.9], "gardening, and the retrieval of lost tools"),
    ("w-off", [-0.5, 0.1, 0.9, 0.0], "cooking"),
]
MEMORY_DOCS = [
    ("m-near", [0.88, 0.32, 0.2, 0.12], "retrieval hook bug from an earlier session"),
    ("m-close", [0.7, 0.5, 0.3, 0.1], "lesson about the index"),
    ("m-mid", [0.6, 0.2, 0.6, 0.3], "hook timeout lesson"),
    ("m-side", [0.75, 0.2, 0.1, 0.5], "question phrasing preference"),
    ("m-far", [0.1, 0.0, 0.1, 0.95], "retrieval of something else entirely"),
    ("m-off", [-0.3, 0.9, 0.1, 0.0], "unrelated"),
]
WIKI_DOCS = [(stem, vector + PAD, body) for stem, vector, body in WIKI_DOCS]
MEMORY_DOCS = [(stem, vector + PAD, body) for stem, vector, body in MEMORY_DOCS]


def _load_script(filename: str, name: str):
    spec = importlib.util.spec_from_file_location(name, str(SCRIPTS_DIR / filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _memory_md(stem: str, body: str, status: str = "current") -> str:
    return (
        f'---\ntitle: "{stem}"\ntype: memory\nstatus: {status}\n'
        'evidence_basis: cc-sessie\nsource_session: ""\n'
        "created: 2026-06-01\nupdated: 2026-06-01\ntags: []\n---\n\n"
        + body + "\n"
    )


class IndexSpy:
    """Counts the connections opened on kb-index.db and records their SQL.

    Patched over ``sqlite3.connect`` rather than over a kb-recall function: the
    hook used to load a second kb-recall module for the memory block, and a
    wrapper on one module object would not have seen that one's connections.
    """

    def __init__(self):
        self.connections: list = []
        self.statements: list = []
        self._connect = sqlite3.connect

    def connect(self, database, *args, **kwargs):
        conn = self._connect(database, *args, **kwargs)
        if "kb-index.db" in str(database):
            self.connections.append(conn)
            conn.set_trace_callback(self.statements.append)
        return conn

    @property
    def opens(self) -> int:
        return len(self.connections)

    def count(self, needle: str) -> int:
        return sum(1 for s in self.statements if needle in s)

    @property
    def knn(self) -> int:
        """Candidate statements: a KNN over float vectors or over bit vectors."""
        return self.count(KNN_SQL) + self.count(BIT_SQL)

    @property
    def scans(self) -> tuple:
        """(float KNN, bit KNN, exact distances read) statements."""
        return (self.count(KNN_SQL), self.count(BIT_SQL), self.count(RESCORE_SQL))

    def watch(self):
        return patch.object(sqlite3, "connect", self.connect)


class VaultCase(unittest.TestCase):
    """A temporary vault with a real two-layer index and the files behind it."""

    #: Layout of the index under test, and what a wiki search plus a memory
    #: search with one query vector then cost on one shared connection.
    LAYOUT = 2
    KNN_SHARED = 2      # one scan per layer, each inside its partition
    COUNTS_SHARED = 0   # the corpus size is not needed for a single layer
    COUNTS_APART = 0
    #: (float KNN, bit KNN, exact distances read) of that same pair.
    SCANS_SHARED = (2, 0, 0)
    KNN_APART = 2       # the same pair on connections of their own
    IN_A_LAYER = 2      # statements of the pair that name one layer

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-shared-"))
        self.vault = self.tmp / "vault"
        (self.vault / ".claude").mkdir(parents=True)
        (self.vault / "02-wiki").mkdir()
        (self.vault / "09-memory").mkdir()
        self._vault_env = patch.dict(os.environ, {"KENNISBANK_VAULT": str(self.vault)})
        self._vault_env.start()
        for key in ("KB_MEMORY_FTS", "KB_RANK_COUPLING", "KB_MEMORY_THRESHOLD",
                    "KB_LAYER_POOL", "KB_LAYER_SHORTLIST"):
            os.environ.pop(key, None)

        conn = _kbindex.connect()
        upsert = legacy.make_index(conn, self.LAYOUT, DIM, EMBED_ID)
        self.assertEqual(_kbindex.vec_layout(conn), self.LAYOUT)
        _kbindex.set_unit_norm(conn, True)
        for n, (stem, vector, body) in enumerate(WIKI_DOCS):
            path = self.vault / "02-wiki" / f"{stem}.md"
            path.write_text(f"# {stem}\n\n{body}\n", encoding="utf-8")
            upsert(conn, path=str(path), layer="wiki", status="current",
                   body=body, vector=vector, file_hash=f"w{n}",
                   title=stem, created="2026-06-01")
        for n, (stem, vector, body) in enumerate(MEMORY_DOCS):
            path = self.vault / "09-memory" / f"{stem}.md"
            path.write_text(_memory_md(stem, body), encoding="utf-8")
            upsert(conn, path=str(path), layer="memory", status="current",
                   body=body, vector=vector, file_hash=f"m{n}",
                   title=stem, created="2026-06-01")
        # Stale index row: the index still says current, the file says
        # retracted. kb-recall drops it after the live status check.
        gone = self.vault / "09-memory" / "m-retracted.md"
        gone.write_text(_memory_md("m-retracted", "retrieval hook, withdrawn",
                                   status="retracted"), encoding="utf-8")
        upsert(conn, path=str(gone), layer="memory", status="current",
               body="retrieval hook, withdrawn", vector=QUERY,
               file_hash="mr", title="m-retracted", created="2026-06-01")
        # Not current in the index either: search() filters this one itself.
        old = self.vault / "09-memory" / "m-superseded.md"
        old.write_text(_memory_md("m-superseded", "retrieval hook, replaced",
                                  status="superseded"), encoding="utf-8")
        upsert(conn, path=str(old), layer="memory", status="superseded",
               body="retrieval hook, replaced", vector=QUERY,
               file_hash="ms", title="m-superseded", created="2026-06-01")
        conn.close()

        import _embeddings as emb
        self.emb = emb
        self._embed_id = patch.object(emb, "embed_id", lambda: EMBED_ID)
        self._embed_id.start()

    def tearDown(self):
        self._embed_id.stop()
        self._vault_env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def index_file(self) -> Path:
        return self.vault / ".claude" / "kb-index.db"

    def set_meta(self, key: str, value: str) -> None:
        conn = _kbindex.connect()
        _kbindex.meta_set(conn, key, value)
        conn.close()


class SearchMemoTest(unittest.TestCase):
    """_kbindex.search(memo=...): the same rows, fewer statements."""

    LAYOUT = 2
    KNN_SHARED = 2
    COUNTS_SHARED = 0
    SCANS_SHARED = (2, 0, 0)
    IN_A_LAYER = 2

    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for key in ("KB_MEMORY_FTS", "KB_LAYER_POOL", "KB_LAYER_SHORTLIST"):
            os.environ.pop(key, None)
        self.conn = _kbindex.connect(":memory:")
        upsert = legacy.make_index(self.conn, self.LAYOUT, DIM, EMBED_ID)
        _kbindex.set_unit_norm(self.conn, True)
        for n, (stem, vector, body) in enumerate(WIKI_DOCS):
            upsert(self.conn, path=f"{stem}.md", layer="wiki",
                   status="current", body=body, vector=vector,
                   file_hash=f"w{n}", title=stem, created="2026-06-01")
        for n, (stem, vector, body) in enumerate(MEMORY_DOCS):
            upsert(self.conn, path=f"{stem}.md", layer="memory",
                   status="current", body=body, vector=vector,
                   file_hash=f"m{n}", title=stem, created="2026-06-01")
        self.statements: list = []
        self.conn.set_trace_callback(self.statements.append)

    def tearDown(self):
        self.conn.close()

    def _knn(self) -> int:
        return sum(1 for s in self.statements if KNN_SQL in s or BIT_SQL in s)

    def _scans(self) -> tuple:
        return tuple(sum(1 for s in self.statements if needle in s)
                     for needle in (KNN_SQL, BIT_SQL, RESCORE_SQL))

    def _pair(self, memo=None, vector=QUERY, text="retrieval hook",
              fusion="minmax", wiki_k=3, memory_k=3):
        extra = {} if memo is None else {"memo": memo}
        return (
            _kbindex.search(self.conn, query_vector=vector, query_text=text,
                            k=wiki_k, layers=("wiki",), min_cos=0.5,
                            fusion=fusion, **extra),
            _kbindex.search(self.conn, query_vector=vector, query_text=text,
                            k=memory_k, layers=("memory",), min_cos=0.45,
                            fusion=fusion, **extra),
        )

    def test_memo_returns_the_same_rows_for_every_fusion(self):
        for fusion in ("rrf", "cos", "minmax"):
            for text in ("", "retrieval hook"):
                with self.subTest(fusion=fusion, text=text):
                    plain = self._pair(text=text, fusion=fusion)
                    shared = self._pair(memo=_kbindex.SearchMemo(self.conn),
                                        text=text, fusion=fusion)
                    self.assertTrue(plain[0] and plain[1], "vacuous fixture")
                    self.assertEqual(shared, plain)

    def test_two_searches_share_what_they_have_in_common(self):
        self._pair()
        self.assertEqual(self._knn(), 2, "baseline: one KNN per search")
        self.statements.clear()
        memo = _kbindex.SearchMemo(self.conn)
        self._pair(memo=memo)
        # Layout 1: both searches ask the same question of every layer, 1 KNN.
        # Layout 2: each asks its own layer, 2 KNN, and no corpus count at all.
        # Layout 3: the same two, over the bits, each with its exact distances.
        self.assertEqual(self._knn(), self.KNN_SHARED)
        self.assertEqual(self._scans(), self.SCANS_SHARED)
        self.assertEqual(
            sum(1 for s in self.statements if LAYER_SQL in s), self.IN_A_LAYER)
        self.assertEqual(
            sum(1 for s in self.statements if COUNT_SQL in s), self.COUNTS_SHARED)
        self.assertEqual(
            sum(1 for s in self.statements if META_SQL in s), 1,
            "search() reads one stamp, unit_norm, and reads it once")
        self.statements.clear()
        self._pair(memo=memo)
        self.assertEqual(self._scans(), (0, 0, 0), "the same pair again scans nothing")

    def test_another_pool_size_runs_its_own_knn(self):
        """The pool depends on k. A memo never answers a LIMIT it did not run."""
        plain = self._pair(wiki_k=3, memory_k=8)
        self.statements.clear()
        shared = self._pair(memo=_kbindex.SearchMemo(self.conn),
                            wiki_k=3, memory_k=8)
        self.assertEqual(shared, plain)
        self.assertEqual(self._knn(), 2)

    def test_another_query_vector_is_never_answered_from_the_memo(self):
        other = [0.0, 0.1, 0.2, 0.9] + PAD
        memo = _kbindex.SearchMemo(self.conn)
        self._pair(memo=memo, fusion="cos", text="")
        self.assertEqual(self._pair(memo=memo, vector=other, fusion="cos", text=""),
                         self._pair(vector=other, fusion="cos", text=""))

    def test_a_memo_of_another_connection_is_refused(self):
        other = _kbindex.connect(":memory:")
        try:
            memo = _kbindex.SearchMemo(other)
            with self.assertRaises(ValueError):
                _kbindex.search(self.conn, query_vector=QUERY, memo=memo)
        finally:
            other.close()


class SharedIndexTest(VaultCase):
    """kb-recall.shared_index(): same hits, one connection, no scan twice."""

    def setUp(self):
        super().setUp()
        self.kb = _load_script("kb-recall.py", "kb_recall")

    def _hits(self, text, fusion, wiki_k=3, memory_k=3):
        return (
            self.kb.wiki_hits(QUERY, query_text=text, k=wiki_k, expand=True,
                              min_cos=0.5, fusion=fusion),
            self.kb.memory_hits(QUERY, query_text=text, k=memory_k,
                                min_cos=0.45, fusion=fusion),
        )

    def _shared_hits(self, *args, **kwargs):
        with self.kb.shared_index():
            return self._hits(*args, **kwargs)

    def test_shared_hits_equal_separate_hits(self):
        for fusion in ("rrf", "cos", "minmax"):
            for text in ("", PROMPT):
                with self.subTest(fusion=fusion, text=text):
                    wiki, memory = separate = self._hits(text, fusion)
                    self.assertTrue(wiki, "vacuous: no wiki hit in the fixture")
                    self.assertTrue(memory, "vacuous: no memory hit in the fixture")
                    self.assertTrue(all(h["layer"] == "wiki" for h in wiki))
                    self.assertTrue(all(h["layer"] == "memory" for h in memory))
                    self.assertEqual(self._shared_hits(text, fusion), separate)

    def test_the_fixture_exercises_both_arms(self):
        """Guard on the test above: equality over an empty lexical arm, or over
        hits without a cosine, would prove less than it claims."""
        wiki, memory = self._hits(PROMPT, "minmax")
        self.assertTrue(any(h["fts"] for h in wiki))
        self.assertTrue(all(h["cos"] is not None for h in memory))
        self.assertNotIn("m-retracted", [Path(h["path"]).stem for h in memory])
        self.assertNotIn("m-superseded", [Path(h["path"]).stem for h in memory])

    def test_shared_hits_equal_with_the_memory_lexical_arm_on(self):
        with patch.dict(os.environ, {"KB_MEMORY_FTS": "1"}):
            for fusion in ("rrf", "cos", "minmax"):
                with self.subTest(fusion=fusion):
                    separate = self._hits(PROMPT, fusion)
                    self.assertTrue(any(h["fts"] for h in separate[1]))
                    self.assertEqual(self._shared_hits(PROMPT, fusion), separate)

    def test_shared_hits_equal_when_the_layers_ask_for_another_k(self):
        separate = self._hits(PROMPT, "minmax", wiki_k=2, memory_k=8)
        self.assertEqual(
            self._shared_hits(PROMPT, "minmax", wiki_k=2, memory_k=8), separate)

    def test_one_connection_where_it_was_three_and_no_scan_twice(self):
        before = IndexSpy()
        with before.watch():
            self.assertTrue(self.kb.index_is_gated())
            self._hits(PROMPT, "minmax")
        self.assertEqual((before.opens, before.knn), (3, self.KNN_APART),
                         "baseline moved: the unshared path is no longer 3 and 2")
        self.assertEqual((before.count(META_SQL), before.count(COUNT_SQL)),
                         (6, self.COUNTS_APART))

        spy = IndexSpy()
        with spy.watch():
            with self.kb.shared_index():
                self.assertTrue(self.kb.index_is_gated())
                self._hits(PROMPT, "minmax")
        self.assertEqual((spy.opens, spy.knn), (1, self.KNN_SHARED))
        self.assertEqual(spy.scans, self.SCANS_SHARED)
        self.assertEqual(spy.count(LAYER_SQL), self.IN_A_LAYER,
                         "from layout 2 on every KNN stays inside one layer")
        # Two stamps, embed_id and unit_norm, each read once.
        self.assertEqual((spy.count(META_SQL), spy.count(COUNT_SQL)),
                         (2, self.COUNTS_SHARED))

    def test_a_call_outside_a_block_closes_its_connection(self):
        spy = IndexSpy()
        with spy.watch():
            self.assertTrue(self.kb.index_is_gated())
            self._hits(PROMPT, "cos")
        self.assertEqual(spy.opens, 3)
        for conn in spy.connections:
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")

    def test_the_shared_connection_is_closed_and_not_reused_afterwards(self):
        spy = IndexSpy()
        with spy.watch():
            with self.kb.shared_index():
                self._hits(PROMPT, "cos")
            self.assertEqual(spy.opens, 1)
            with self.assertRaises(sqlite3.ProgrammingError):
                spy.connections[0].execute("SELECT 1")
            self._hits(PROMPT, "cos")
        self.assertEqual(spy.opens, 3, "a call after the block must open its own")

    def test_the_connection_is_closed_when_the_block_raises(self):
        spy = IndexSpy()
        with spy.watch():
            with self.assertRaises(RuntimeError):
                with self.kb.shared_index():
                    self._hits(PROMPT, "cos")
                    raise RuntimeError("caller went wrong")
        self.assertEqual(spy.opens, 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            spy.connections[0].execute("SELECT 1")
        self.assertTrue(self._hits(PROMPT, "cos")[0])

    def test_nested_blocks_share_the_outer_connection(self):
        spy = IndexSpy()
        with spy.watch():
            with self.kb.shared_index():
                with self.kb.shared_index():
                    self._hits(PROMPT, "cos")
                self._hits(PROMPT, "cos")
        self.assertEqual((spy.opens, spy.knn), (1, self.KNN_SHARED))

    def test_another_thread_reads_on_a_connection_of_its_own(self):
        """A sqlite3 connection belongs to the thread that opened it. A thread
        that calls recall while another one is inside a block must not get
        that block's connection: every query on it would raise, and recall
        would answer 'no hits' for a reason that has nothing to do with the
        index."""
        import threading
        seen: dict = {}

        def other_thread():
            seen["hits"] = self._hits(PROMPT, "cos")
            seen["status"] = self.kb.recall_hits_with_status(QUERY)["status"]

        spy = IndexSpy()
        with spy.watch():
            expected = self._hits(PROMPT, "cos")
            with self.kb.shared_index():
                self._hits(PROMPT, "cos")
                worker = threading.Thread(target=other_thread)
                worker.start()
                worker.join()
        self.assertEqual(seen["hits"], expected)
        self.assertEqual(seen["status"], "ok")
        self.assertEqual(spy.opens, 2 + 1 + 3,
                         "2 unshared, 1 for the block, 3 for the other thread")

    def test_a_block_on_another_thread_leaves_the_first_one_correct(self):
        import threading
        seen: dict = {}

        def other_thread():
            with self.kb.shared_index():
                seen["hits"] = self._hits(PROMPT, "minmax")

        expected = self._hits(PROMPT, "minmax")
        with self.kb.shared_index():
            first = self._hits(PROMPT, "minmax")
            worker = threading.Thread(target=other_thread)
            worker.start()
            worker.join()
            again = self._hits(PROMPT, "minmax")
        self.assertEqual((first, seen["hits"], again), (expected,) * 3)
        self.assertIsNone(self.kb._SHARED, "no block is left active")

    def test_a_missing_index_reads_the_same_inside_the_block(self):
        self.index_file().unlink()
        with self.kb.shared_index():
            self.assertFalse(self.kb.index_is_gated())
            self.assertEqual(self.kb.index_status()["code"], "missing_index")
            result = self.kb.recall_hits_with_status(QUERY)
            self.assertEqual(self._hits(PROMPT, "cos"), ([], []))
        self.assertEqual(result["status"], "unusable")
        self.assertEqual(result["code"], "missing_index")

    def test_an_embed_mismatch_reads_the_same_inside_the_block(self):
        with patch.object(self.emb, "embed_id", lambda: "ollama:another-model"):
            outside = (self.kb.index_status(),
                       self.kb.recall_hits_with_status(QUERY))
            with self.kb.shared_index():
                inside = (self.kb.index_status(),
                          self.kb.recall_hits_with_status(QUERY))
        self.assertEqual(inside, outside)
        self.assertEqual(inside[0]["code"], "embed_mismatch")
        self.assertEqual(inside[1]["code"], "embed_mismatch")

    def test_an_unloadable_extension_reads_the_same_inside_the_block(self):
        failure = _kbindex.IndexUnavailable(
            "extension_loading_unsupported", "load_extension ontbreekt")
        with patch.object(self.kb, "_open_ro_checked", side_effect=failure):
            with self.kb.shared_index():
                status = self.kb.index_status()
                result = self.kb.recall_hits_with_status(QUERY)
        self.assertEqual(status["code"], "extension_loading_unsupported")
        self.assertEqual(result["code"], "extension_loading_unsupported")

    def test_an_ungated_index_reads_the_same_inside_the_block(self):
        self.set_meta("unit_norm", "0")
        outside = (self.kb.index_is_gated(), self._hits(PROMPT, "minmax"))
        with self.kb.shared_index():
            inside = (self.kb.index_is_gated(), self._hits(PROMPT, "minmax"))
        self.assertEqual(inside, outside)
        self.assertFalse(inside[0])

    def test_the_read_path_still_imports_neither_numpy_nor_sqlite_vec(self):
        """Hot-path rule (TASK-120, TASK-261); checked in a clean interpreter
        because this test process may hold numpy for other tests."""
        import subprocess
        code = (
            "import importlib.util, sys\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "spec = importlib.util.spec_from_file_location('kb_recall', "
            f"{str(SCRIPTS_DIR / 'kb-recall.py')!r})\n"
            "kb = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(kb)\n"
            "import _embeddings\n"
            f"_embeddings.embed_id = lambda: {EMBED_ID!r}\n"
            "with kb.shared_index():\n"
            "    gated = kb.index_is_gated()\n"
            f"    wiki = kb.wiki_hits({QUERY!r}, k=3, min_cos=0.5, fusion='minmax')\n"
            f"    memory = kb.memory_hits({QUERY!r}, k=3, min_cos=0.45, fusion='cos')\n"
            "print(gated, bool(wiki), bool(memory), "
            "'numpy' in sys.modules, 'sqlite_vec' in sys.modules)\n"
        )
        env = dict(os.environ, KENNISBANK_VAULT=str(self.vault))
        done = subprocess.run([sys.executable, "-c", code], capture_output=True,
                              text=True, env=env, timeout=60)
        self.assertEqual(done.stdout.split(), ["True", "True", "True", "False", "False"],
                         done.stderr)


class HookSingleScanTest(VaultCase):
    """kb-retrieve.main(): the whole prompt on one connection, no scan twice."""

    def setUp(self):
        super().setUp()
        self.m = _load_script("kb-retrieve.py", "kb_retrieve")
        from _vaultpath import vault_root
        self.vault_root = vault_root
        self._embed = patch.object(
            self.emb, "embed", lambda text, timeout=20.0, kind="": list(QUERY))
        self._embed.start()
        # Residency "cannot tell": main() never asks a real Ollama.
        self._resident = patch.object(self.emb, "is_resident", return_value=None)
        self._resident.start()

    def tearDown(self):
        self._resident.stop()
        self._embed.stop()
        super().tearDown()

    def _env(self, **extra):
        env = {"KENNISBANK_VAULT": str(self.vault)}
        env.update(extra)
        return patch.dict(os.environ, env, clear=True)

    def _run_hook(self) -> dict:
        """main() with a prompt on stdin; the parsed hook output, {} if silent."""
        buf = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps({"prompt": PROMPT}))):
            with patch.object(sys, "stdout", buf):
                self.m.main()
        raw = buf.getvalue()
        return json.loads(raw) if raw.strip() else {}

    @staticmethod
    def _context(payload: dict) -> str:
        return payload.get("hookSpecificOutput", {}).get("additionalContext", "")

    def _blocks_one_by_one(self) -> str:
        """The two blocks through the separate, unshared calls."""
        cfg = self.m.load_embed_cfg(self.vault_root)
        wiki = self.m._wiki_block(PROMPT, self.emb, self.vault_root, cfg, QUERY)
        memory = self.m._memory_block(QUERY, PROMPT, cfg)
        return "\n\n".join(t for t in (wiki, memory) if t and t is not self.m._NO_INDEX)

    def _searched_layers(self):
        """Record the layers of every _kbindex.search call (all kb-recall
        module instances share the one _kbindex module)."""
        seen: list = []
        real = _kbindex.search

        def search(conn, **kwargs):
            seen.append(tuple(kwargs.get("layers") or ()))
            return real(conn, **kwargs)

        return seen, patch.object(_kbindex, "search", search)

    def test_hook_output_equals_the_blocks_built_one_by_one(self):
        with self._env():
            expected = self._blocks_one_by_one()
            ctx = self._context(self._run_hook())
        self.assertIn("KennisBank-wiki", expected)
        self.assertIn("KennisBank-geheugen", expected)
        self.assertIn("[[w-near]]", expected)
        self.assertIn("[[m-near]]", expected)
        self.assertEqual(ctx, expected)

    def test_hook_output_equals_the_blocks_for_every_fusion(self):
        for fusion in ("rrf", "cos", "minmax"):
            with self.subTest(fusion=fusion):
                with self._env(KB_WIKI_FUSION=fusion, KB_MEMORY_FUSION=fusion):
                    expected = self._blocks_one_by_one()
                    ctx = self._context(self._run_hook())
                self.assertIn("KennisBank-wiki", expected)
                self.assertIn("KennisBank-geheugen", expected)
                self.assertEqual(ctx, expected)

    def test_hook_output_equals_the_blocks_with_the_memory_lexical_arm_on(self):
        with self._env(KB_MEMORY_FTS="1", KB_MEMORY_FUSION="rrf"):
            expected = self._blocks_one_by_one()
            ctx = self._context(self._run_hook())
        self.assertIn("KennisBank-geheugen", expected)
        self.assertEqual(ctx, expected)

    def test_hook_opens_one_connection_and_scans_nothing_twice(self):
        spy = IndexSpy()
        with self._env(), spy.watch():
            ctx = self._context(self._run_hook())
        self.assertIn("KennisBank-wiki", ctx)
        self.assertIn("KennisBank-geheugen", ctx)
        self.assertEqual((spy.opens, spy.knn), (1, self.KNN_SHARED),
                         "connections opened on kb-index.db, KNN statements run")
        self.assertEqual(spy.scans, self.SCANS_SHARED)
        self.assertEqual(spy.count(LAYER_SQL), self.IN_A_LAYER)

    #: (way, pool, layer) of every candidate read of one prompt: "scan" is the
    #: float KNN (_knn), "bits" the shortlist (_knn_shortlist).
    HOOK_POOLS = [("scan", 4096, "wiki"), ("scan", 20, "memory")]

    def test_hook_asks_each_layer_its_own_pool(self):
        """The wiki pool is the whole layer (4096 covers it), the memory pool
        stays 20. The hook passes no pool: the default per layer is in
        _kbindex.layer_pool, so kb-eval scores what the hook injects."""
        seen: list = []
        real_knn, real_short = _kbindex._knn, _kbindex._knn_shortlist

        def knn(conn, blob, pool, layer=None):
            seen.append(("scan", pool, layer))
            return real_knn(conn, blob, pool, layer)

        def short(conn, blob, pool, layer, shortlist):
            seen.append(("bits", pool, layer))
            return real_short(conn, blob, pool, layer, shortlist)

        spy = IndexSpy()
        with self._env(), spy.watch(), patch.object(_kbindex, "_knn", knn), \
                patch.object(_kbindex, "_knn_shortlist", short):
            ctx = self._context(self._run_hook())
        self.assertIn("KennisBank-wiki", ctx)
        self.assertIn("KennisBank-geheugen", ctx)
        self.assertEqual(seen, self.HOOK_POOLS)
        self.assertEqual(spy.opens, 1)

    def test_hook_does_not_load_kb_recall_a_second_time(self):
        loads: list = []
        real = importlib.util.spec_from_file_location

        def spec_from_file_location(name, location=None, *a, **k):
            loads.append(str(location))
            return real(name, location, *a, **k)

        with self._env(), patch.object(importlib.util, "spec_from_file_location",
                                       spec_from_file_location):
            ctx = self._context(self._run_hook())
        self.assertIn("KennisBank-geheugen", ctx)
        self.assertEqual([p for p in loads if p.endswith("kb-recall.py")], [])

    def test_memory_recall_off_runs_no_memory_search(self):
        import _settings
        _settings.settings_path(self.vault).write_text(
            json.dumps({"memory_recall": False}), encoding="utf-8")
        memory_hits = Mock(wraps=self.m.kb_recall.memory_hits)
        self.m.kb_recall.memory_hits = memory_hits
        seen, watch_search = self._searched_layers()
        spy = IndexSpy()
        with self._env(), spy.watch(), watch_search:
            ctx = self._context(self._run_hook())
        self.assertIn("KennisBank-wiki", ctx)
        self.assertNotIn("KennisBank-geheugen", ctx)
        self.assertEqual(seen, [("wiki",)])
        memory_hits.assert_not_called()
        self.assertEqual((spy.opens, spy.knn), (1, 1))

    def test_memory_recall_on_searches_wiki_then_memory(self):
        seen, watch_search = self._searched_layers()
        with self._env(), watch_search:
            self._run_hook()
        self.assertEqual(seen, [("wiki",), ("memory",)])

    def test_missing_index_still_yields_the_notice(self):
        self.index_file().unlink()
        spy = IndexSpy()
        with self._env(), spy.watch():
            payload = self._run_hook()
        self.assertIs(payload.get("suppressOutput"), False)
        self.assertEqual(self._context(payload), self.m._NO_INDEX_NOTICE)
        self.assertEqual(spy.opens, 0)

    def test_index_of_another_embed_model_still_yields_the_notice(self):
        spy = IndexSpy()
        with patch.object(self.emb, "embed_id", lambda: "ollama:another-model"):
            with self._env(), spy.watch():
                payload = self._run_hook()
        self.assertIs(payload.get("suppressOutput"), False)
        self.assertEqual(self._context(payload), self.m._NO_INDEX_NOTICE)
        self.assertEqual((spy.opens, spy.knn), (1, 0))

    def test_ungated_index_keeps_the_memory_block_and_no_notice(self):
        """The memory block never depended on the wiki gate; it must not start
        to now that both run on one connection."""
        self.set_meta("unit_norm", "0")
        with self._env():
            expected = self._blocks_one_by_one()
            payload = self._run_hook()
        self.assertIn("KennisBank-geheugen", expected)
        self.assertNotIn("KennisBank-wiki", expected)
        self.assertEqual(self._context(payload), expected)
        self.assertIs(payload.get("suppressOutput"), True)

    def _failing_search(self, layer: str):
        real = _kbindex.search

        def search(conn, **kwargs):
            if tuple(kwargs.get("layers") or ()) == (layer,):
                raise sqlite3.OperationalError("database disk image is malformed")
            return real(conn, **kwargs)

        return patch.object(_kbindex, "search", search)

    def test_wiki_search_error_is_silent_and_memory_still_injects(self):
        with self._env(), self._failing_search("wiki"):
            payload = self._run_hook()
        ctx = self._context(payload)
        self.assertIn("KennisBank-geheugen", ctx)
        self.assertNotIn("KennisBank-wiki", ctx)
        self.assertIs(payload.get("suppressOutput"), True)

    def test_memory_search_error_is_silent_and_wiki_still_injects(self):
        with self._env(), self._failing_search("memory"):
            payload = self._run_hook()
        ctx = self._context(payload)
        self.assertIn("KennisBank-wiki", ctx)
        self.assertNotIn("KennisBank-geheugen", ctx)
        self.assertIs(payload.get("suppressOutput"), True)

    def test_hook_works_with_a_kb_recall_that_cannot_share(self):
        """Half an upgrade (new hook, old kb-recall) must lose the speed-up,
        not the retrieval."""
        with self._env():
            expected = self._blocks_one_by_one()
            del self.m.kb_recall.shared_index
            ctx = self._context(self._run_hook())
        self.assertIn("KennisBank-wiki", expected)
        self.assertEqual(ctx, expected)


    def test_hook_works_with_a_kbindex_that_has_no_memo(self):
        """Half an upgrade the other way (new hook and kb-recall, a _kbindex
        from before SearchMemo): the blocks share the connection and nothing
        else. It used to raise inside the block, and the hook then reported
        the index as absent."""
        real = _kbindex.search

        def old_search(conn, *, query_vector, query_text="", k=8, layers=None,
                       statuses=("current",), min_cos=0.0, fusion="rrf"):
            return real(conn, query_vector=query_vector, query_text=query_text, k=k,
                        layers=layers, statuses=statuses, min_cos=min_cos, fusion=fusion)

        spy = IndexSpy()
        with self._env():
            expected = self._blocks_one_by_one()
            memo = _kbindex.SearchMemo
            with patch.object(_kbindex, "search", old_search), spy.watch():
                del _kbindex.SearchMemo
                try:
                    payload = self._run_hook()
                finally:
                    _kbindex.SearchMemo = memo
        self.assertIn("KennisBank-wiki", expected)
        self.assertIn("KennisBank-geheugen", expected)
        self.assertEqual(self._context(payload), expected)
        self.assertIs(payload.get("suppressOutput"), True)
        self.assertEqual(spy.opens, 1, "the connection is still shared")


class _OldLayout:
    """The same tests on an index of layout 1, as v0.41.0 built it. There the
    KNN cannot name a layer, so one scan over every layer serves both
    searches, and the pool still needs the corpus size."""

    LAYOUT = 1
    KNN_SHARED = 1
    COUNTS_SHARED = 1
    COUNTS_APART = 2
    SCANS_SHARED = (1, 0, 0)
    IN_A_LAYER = 0
    #: One KNN over every layer for both searches, with the pool of v0.41.0:
    #: max(k * 4, 20, documents) = 20 for these 14 documents.
    HOOK_POOLS = [("scan", 20, None)]


#: The conditions of the measured setting as shipped, and lifted for a
#: fixture of 8 dimensions and a few documents a layer.
SHIPPED = {"SHORTLIST_MIN_DIM": _kbindex.SHORTLIST_MIN_DIM,
           "SHORTLIST_MIN_LAYER": _kbindex.SHORTLIST_MIN_LAYER}
LIFTED = {"SHORTLIST_MIN_DIM": DIM, "SHORTLIST_MIN_LAYER": 0}


class _BitLayout:
    """The same tests on an index of layout 3, the one the module under test
    makes. The memory search takes its candidates from the bit vectors of its
    layer and reads the exact distance of those. The wiki search scans the
    floats of its layer: its pool is the whole layer (_kbindex.LAYER_POOLS),
    and no shortlist of 200 serves a pool of 4096."""

    LAYOUT = 3
    KNN_SHARED = 2
    SCANS_SHARED = (1, 1, 1)

    def setUp(self):
        lifted = patch.multiple(_kbindex, **LIFTED)
        lifted.start()
        self.addCleanup(lifted.stop)
        super().setUp()

    def shipped(self):
        """The constants as shipped, inside a test of this class."""
        return patch.multiple(_kbindex, **SHIPPED)


class _BitLayoutVault(_BitLayout):
    """The vault fixture on layout 3. Its memory layer holds two documents
    with exactly the query's vector (m-retracted and m-superseded), a tie the
    shortlist cannot order, so the memory search scans the floats of its
    layer after its shortlist. The wiki search scans its floats anyway (the
    pool of the whole layer)."""

    KNN_SHARED = 3
    SCANS_SHARED = (2, 1, 1)
    KNN_APART = 3
    IN_A_LAYER = 3
    HOOK_POOLS = [("scan", 4096, "wiki"), ("bits", 20, "memory"), ("scan", 20, "memory")]

    def untie(self) -> None:
        """Give m-superseded a vector of its own, next to the query's."""
        conn = _kbindex.connect()
        path = str(self.vault / "09-memory" / "m-superseded.md")
        _kbindex.upsert(conn, path=path, layer="memory", status="superseded",
                        body="retrieval hook, replaced",
                        vector=[0.9, 0.31, 0.2, 0.1] + PAD, file_hash="ms2",
                        title="m-superseded", created="2026-06-01")
        conn.commit()
        conn.close()


class SearchMemoOldLayoutTest(_OldLayout, SearchMemoTest):
    pass


class SharedIndexOldLayoutTest(_OldLayout, SharedIndexTest):
    pass


class HookSingleScanOldLayoutTest(_OldLayout, HookSingleScanTest):
    pass


class SearchMemoBitLayoutTest(_BitLayout, SearchMemoTest):

    def test_as_shipped_this_small_index_is_scanned(self):
        lifted = self._pair(memo=_kbindex.SearchMemo(self.conn))
        self.assertEqual(self._scans(), (1, 1, 1))
        self.statements.clear()
        with self.shipped():
            self.assertEqual(self._pair(memo=_kbindex.SearchMemo(self.conn)), lifted)
        self.assertEqual(self._scans(), (2, 0, 0))


class SharedIndexBitLayoutTest(_BitLayoutVault, SharedIndexTest):

    def test_without_a_tie_in_a_pool_only_the_wiki_floats_are_scanned(self):
        self.untie()
        spy = IndexSpy()
        with spy.watch():
            on = self._shared_hits(PROMPT, "minmax")
        self.assertEqual((spy.opens, spy.scans), (1, (1, 1, 1)))
        self.assertTrue(on[0] and on[1])
        with patch.dict(os.environ, {"KB_LAYER_SHORTLIST": "0"}):
            self.assertEqual(self._shared_hits(PROMPT, "minmax"), on)

    def test_the_hits_are_those_of_the_same_index_with_the_shortlist_off(self):
        """And with it off the float vectors of each layer are scanned again,
        still on the one connection."""
        for fusion in ("rrf", "cos", "minmax"):
            for text in ("", PROMPT):
                with self.subTest(fusion=fusion, text=text):
                    on = self._shared_hits(text, fusion)
                    self.assertTrue(on[0] and on[1])
                    with patch.dict(os.environ, {"KB_LAYER_SHORTLIST": "0"}):
                        self.assertEqual(self._shared_hits(text, fusion), on)
        spy = IndexSpy()
        with patch.dict(os.environ, {"KB_LAYER_SHORTLIST": "0"}), spy.watch():
            self._shared_hits(PROMPT, "minmax")
        self.assertEqual((spy.opens, spy.scans), (1, (2, 0, 0)))

    def test_as_shipped_this_small_index_is_scanned(self):
        self.untie()
        lifted = self._shared_hits(PROMPT, "minmax")
        spy = IndexSpy()
        with self.shipped(), spy.watch():
            self.assertEqual(self._shared_hits(PROMPT, "minmax"), lifted)
        self.assertEqual((spy.opens, spy.scans), (1, (2, 0, 0)))


class HookSingleScanBitLayoutTest(_BitLayoutVault, HookSingleScanTest):

    def test_hook_without_a_tie_in_a_pool_scans_only_the_wiki_floats(self):
        self.untie()
        spy = IndexSpy()
        with self._env(), spy.watch():
            ctx = self._context(self._run_hook())
        self.assertIn("KennisBank-wiki", ctx)
        self.assertIn("KennisBank-geheugen", ctx)
        self.assertEqual((spy.opens, spy.scans), (1, (1, 1, 1)),
                         "one connection; the wiki floats, the memory bits and "
                         "one read of their exact distances")
        with self._env(KB_LAYER_SHORTLIST="0"):
            self.assertEqual(self._context(self._run_hook()), ctx)

    def test_hook_with_the_shortlist_off_scans_the_floats_and_says_the_same(self):
        with self._env():
            expected = self._context(self._run_hook())
        spy = IndexSpy()
        with self._env(KB_LAYER_SHORTLIST="0"), spy.watch():
            ctx = self._context(self._run_hook())
        self.assertIn("KennisBank-wiki", ctx)
        self.assertIn("KennisBank-geheugen", ctx)
        self.assertEqual(ctx, expected)
        self.assertEqual((spy.opens, spy.scans), (1, (2, 0, 0)))

    def test_hook_as_shipped_scans_the_floats_of_this_small_index(self):
        self.untie()
        with self._env():
            lifted = self._context(self._run_hook())
        spy = IndexSpy()
        with self.shipped(), self._env(), spy.watch():
            ctx = self._context(self._run_hook())
        self.assertIn("KennisBank-wiki", ctx)
        self.assertIn("KennisBank-geheugen", ctx)
        self.assertEqual(ctx, lifted)
        self.assertEqual((spy.opens, spy.scans), (1, (2, 0, 0)))


if __name__ == "__main__":
    unittest.main()
