"""One layer, one scan: search() on a per-layer vector table.

On a layout 2 index (see tests/test_vec_layout.py) a search that names exactly
one layer asks sqlite-vec for that layer's partition only, with a candidate
pool of its own (the whole layer for the wiki, 20 for the memory layer, see
PoolPerLayerTest), and restricts the lexical arm to the same layer. Everything
else is unchanged, and these tests say what "unchanged" means:

  - on an index of the OLD layout the new code returns what the old code
    returned, statement for statement (reference: the frozen v0.41.0 search in
    tests/_legacy_index.py);
  - a search over several layers, or over all of them, returns the same on
    both layouts, except that documents at exactly the same distance may swap
    places;
  - a single-layer search returns exactly the nearest documents of that layer
    (reference: brute force in Python), and for fusion "cos" without a lexical
    arm exactly what the old code returned;
  - a small layer can no longer be starved, not by a larger layer and not by
    the 4096 cap of sqlite-vec;
  - the lexical arm of a single-layer search cannot be crowded out by another
    layer's keyword matches.

What DOES change, by design: with fusion "minmax" and "rrf" the scores of a
single-layer search are now relative to that layer's pool. That is pinned at
the end, so nobody mistakes it for an accident.

Real sqlite-vec, fake low-dimensional vectors, no embedding model.
"""
from __future__ import annotations

import os
import random
import struct
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import _kbindex  # noqa: E402
from tests import _legacy_index as legacy  # noqa: E402

DIM = 6
EMBED_ID = "ollama:test"
WORDS = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf",
         "hotel", "india", "juliet", "kilo", "lima"]
FUSIONS = ("rrf", "cos", "minmax")
KNN_SQL = "FROM vec_docs WHERE embedding MATCH"
LAYER_SQL = "AND layer ="
COUNT_SQL = "count(*) FROM docs"
FTS_SQL = "fts_docs MATCH"
LAYOUT_SQL = "FROM sqlite_master WHERE type='table' AND name='vec_docs'"


def _corpus(seed: int = 7, n_wiki: int = 30, n_memory: int = 120) -> list:
    """Documents of two layers in mixed order, as a real index holds them."""
    rng = random.Random(seed)
    docs = []
    for layer, count in (("wiki", n_wiki), ("memory", n_memory)):
        for n in range(count):
            docs.append({
                "path": f"{layer}/{layer[0]}{n:03d}.md", "layer": layer,
                "status": "current",
                "body": " ".join(rng.choice(WORDS) for _ in range(rng.randint(3, 7))),
                "vector": [rng.gauss(0.0, 1.0) for _ in range(DIM)],
                "file_hash": f"{layer[0]}{n}", "title": f"{layer} {n}",
                "created": "2026-06-01",
            })
    rng.shuffle(docs)
    return docs


def _queries(seed: int = 11, n: int = 5) -> list:
    rng = random.Random(seed)
    return [[rng.gauss(0.0, 1.0) for _ in range(DIM)] for _ in range(n)]


def _index(layout: int, docs: list, unit_norm: bool = True):
    conn = _kbindex.connect(":memory:")
    upsert = legacy.make_index(conn, layout, DIM, EMBED_ID)
    if unit_norm:
        _kbindex.set_unit_norm(conn, True)
    for doc in docs:
        upsert(conn, **doc)
    conn.commit()
    return conn


def _f32(vector) -> list:
    """The unit vector as the index stores it (float32)."""
    return list(struct.unpack(f"{len(vector)}f", _kbindex._serialize(_kbindex.unit(vector))))


def _brute_force(docs: list, query, layer: str, k: int) -> list:
    """[(path, cosine)] of the k nearest documents of one layer."""
    q = _f32(query)
    scored = [(sum(a * b for a, b in zip(q, _f32(d["vector"]))), d["path"])
              for d in docs if d["layer"] == layer]
    scored.sort(reverse=True)
    return [(path, cos) for cos, path in scored[:k]]


class Trace:
    """The SQL one connection ran, for counting statements by their fixed part."""

    def __init__(self, conn):
        self.statements: list = []
        conn.set_trace_callback(self.statements.append)

    def clear(self) -> None:
        self.statements.clear()

    def count(self, needle: str) -> int:
        return sum(1 for s in self.statements if needle in s)

    def knn(self) -> list:
        return [s for s in self.statements if KNN_SQL in s]


class IndexCase(unittest.TestCase):
    """The same documents in an index of each layout."""

    @classmethod
    def setUpClass(cls):
        cls.docs = _corpus()
        cls.old = _index(1, cls.docs)
        cls.new = _index(2, cls.docs)
        cls.queries = _queries()

    @classmethod
    def tearDownClass(cls):
        cls.old.close()
        cls.new.close()

    def setUp(self):
        for key in ("KB_MEMORY_FTS", "KB_LAYER_POOL"):
            patcher = patch.dict(os.environ)
            patcher.start()
            self.addCleanup(patcher.stop)
            os.environ.pop(key, None)

    def test_the_fixture_is_what_it_says(self):
        self.assertEqual(_kbindex.vec_layout(self.old), 1)
        self.assertEqual(_kbindex.vec_layout(self.new), 2)
        self.assertEqual(
            self.old.execute("SELECT doc_id, path, layer FROM docs ORDER BY doc_id").fetchall(),
            self.new.execute("SELECT doc_id, path, layer FROM docs ORDER BY doc_id").fetchall())


class OldLayoutTest(IndexCase):
    """New code on an old index: exactly what the old code did."""

    def _cases(self):
        for layers in (None, ("wiki",), ("memory",), ("wiki", "memory")):
            for fusion in FUSIONS:
                for text in ("", "alpha golf? and/or kilo"):
                    for min_cos, k in ((0.0, 3), (0.3, 8)):
                        yield dict(layers=layers, fusion=fusion, query_text=text,
                                   min_cos=min_cos, k=k)

    def test_every_search_returns_what_the_old_code_returned(self):
        hits = 0
        for query in self.queries:
            for case in self._cases():
                with self.subTest(**case):
                    expected = legacy.legacy_search(self.old, query_vector=query, **case)
                    self.assertEqual(
                        _kbindex.search(self.old, query_vector=query, **case), expected)
                    hits += len(expected)
        self.assertGreater(hits, 400, "vacuous: the reference returned next to nothing")

    def test_the_same_with_a_memo_and_with_the_memory_lexical_arm_on(self):
        with patch.dict(os.environ, {"KB_MEMORY_FTS": "1"}):
            for query in self.queries[:2]:
                memo = _kbindex.SearchMemo(self.old)
                for case in self._cases():
                    with self.subTest(**case):
                        self.assertEqual(
                            _kbindex.search(self.old, query_vector=query, memo=memo, **case),
                            legacy.legacy_search(self.old, query_vector=query, **case))

    def test_it_runs_the_old_statements(self):
        """One KNN without a layer, a pool over the whole corpus, a lexical arm
        without a join: nothing an old index could choke on."""
        trace = Trace(self.old)
        self.addCleanup(self.old.set_trace_callback, None)
        seen = []
        real = _kbindex._knn

        def knn(conn, blob, pool, layer=None):
            seen.append((pool, layer))
            return real(conn, blob, pool, layer)

        with patch.object(_kbindex, "_knn", knn):
            _kbindex.search(self.old, query_vector=self.queries[0], k=3,
                            layers=("wiki",), query_text="alpha golf", fusion="minmax",
                            pool=5)
        self.assertEqual(seen, [(150, None)], "legacy pool: the whole corpus, no layer")
        self.assertEqual(len(trace.knn()), 1)
        self.assertEqual(trace.count(LAYER_SQL), 0)
        self.assertEqual(trace.count(COUNT_SQL), 1)
        self.assertEqual(trace.count("JOIN docs"), 0)

    def test_an_explicit_pool_does_not_change_an_old_index(self):
        for layers in (("wiki",), ("memory",)):
            with self.subTest(layers=layers):
                self.assertEqual(
                    _kbindex.search(self.old, query_vector=self.queries[1], k=3,
                                    layers=layers, fusion="cos", pool=4096),
                    legacy.legacy_search(self.old, query_vector=self.queries[1], k=3,
                                         layers=layers, fusion="cos"))


class SeveralLayersTest(IndexCase):
    """kb-mcp, kb-presearch and kb-ask ask for both layers (or for none in
    particular): for them a per-layer index changes nothing."""

    LAYERS = (None, ("wiki", "memory"), ("memory", "wiki"), ("wiki", "wiki", "memory"))

    def test_the_result_is_the_old_result_on_both_layouts(self):
        hits = 0
        for query in self.queries:
            for layers in self.LAYERS:
                for fusion in FUSIONS:
                    for text in ("", "alpha golf kilo"):
                        case = dict(layers=layers, fusion=fusion, query_text=text,
                                    k=5, min_cos=0.2)
                        with self.subTest(**case):
                            expected = legacy.legacy_search(
                                self.old, query_vector=query, **case)
                            self.assertEqual(
                                _kbindex.search(self.new, query_vector=query, **case),
                                expected)
                            self.assertEqual(
                                legacy.legacy_search(self.new, query_vector=query, **case),
                                expected,
                                "an un-upgraded reader (old code) on a migrated index")
                            hits += len(expected)
        self.assertGreater(hits, 300)

    def test_documents_at_exactly_the_same_distance_may_swap_places(self):
        """What "the old result" does not cover. sqlite-vec promises no order
        among vectors at exactly the same distance, and it returns them in
        another order from a partitioned table. A wiki article and a memory
        with the same embedding (duplicate memories exist until the
        maintenance pass removes them) can therefore swap places, and at the
        cut one can take the place of the other. Scores and cosines stay what
        they were."""
        wiki = [d for d in self.docs if d["layer"] == "wiki"][:10]
        twins = [dict(d, path=f"memory/twin{n:02d}.md", layer="memory",
                      file_hash=f"t{n}", title="twin") for n, d in enumerate(wiki)]
        same = {t["path"]: d["path"] for t, d in zip(twins, wiki)}
        docs = self.docs + twins
        random.Random(3).shuffle(docs)
        old, new = _index(1, docs), _index(2, docs)
        self.addCleanup(old.close)
        self.addCleanup(new.close)
        swapped = compared = 0
        for query in [d["vector"] for d in wiki] + self.queries:
            for fusion in FUSIONS:
                for k in (1, 3, 5):
                    case = dict(query_vector=query, k=k, layers=("wiki", "memory"),
                                fusion=fusion)
                    before = legacy.legacy_search(old, **case)
                    after = _kbindex.search(new, **case)
                    with self.subTest(fusion=fusion, k=k):
                        self.assertEqual(_kbindex.search(old, **case), before,
                                         "layout 1 is the old result, ties included")
                        self.assertEqual([(r["score"], r["cos"]) for r in after],
                                         [(r["score"], r["cos"]) for r in before])
                        self.assertEqual([same.get(r["path"], r["path"]) for r in after],
                                         [same.get(r["path"], r["path"]) for r in before])
                    swapped += after != before
                    compared += 1
        self.assertGreater(swapped, 0, "the fixture never showed a swap: has sqlite-vec "
                                       "started to order equal distances?")
        self.assertLess(swapped, compared)

    def test_it_runs_one_knn_over_every_layer_with_the_old_pool(self):
        trace = Trace(self.new)
        self.addCleanup(self.new.set_trace_callback, None)
        seen = []
        real = _kbindex._knn

        def knn(conn, blob, pool, layer=None):
            seen.append((pool, layer))
            return real(conn, blob, pool, layer)

        with patch.object(_kbindex, "_knn", knn):
            for layers in (None, ("wiki", "memory")):
                _kbindex.search(self.new, query_vector=self.queries[0], k=3,
                                layers=layers, query_text="alpha", pool=5)
        self.assertEqual(seen, [(150, None), (150, None)])
        self.assertEqual(trace.count(LAYER_SQL), 0)
        self.assertEqual(trace.count("JOIN docs"), 0)


class OneLayerTest(IndexCase):
    """The single-layer path of a layout 2 index."""

    def test_it_returns_exactly_the_nearest_documents_of_that_layer(self):
        for layer in ("wiki", "memory"):
            for query in self.queries:
                for k in (1, 3, 5, 20, 25):
                    with self.subTest(layer=layer, k=k):
                        rows = _kbindex.search(self.new, query_vector=query, k=k,
                                               layers=(layer,), fusion="cos")
                        truth = _brute_force(self.docs, query, layer, k)
                        self.assertEqual([r["path"] for r in rows], [p for p, _ in truth])
                        self.assertEqual(len(rows), k)
                        for row, (_, cos) in zip(rows, truth):
                            self.assertAlmostEqual(row["cos"], cos, places=5)
                            self.assertEqual(row["layer"], layer)
                            self.assertEqual(row["score"], row["cos"])

    def test_cos_fusion_without_a_lexical_arm_returns_what_the_old_code_returned(self):
        """The memory block of the prompt hook (fusion "cos", no query text or
        the memory layer, which has no lexical arm): same documents, same
        order, same score, with and without the relevance floor. WITH a
        lexical arm this does not hold, see LexicalArmTest."""
        for layer in ("wiki", "memory"):
            for query in self.queries:
                for min_cos in (0.0, 0.45):
                    with self.subTest(layer=layer, min_cos=min_cos):
                        case = dict(query_vector=query, k=3, layers=(layer,),
                                    fusion="cos", min_cos=min_cos)
                        self.assertEqual(_kbindex.search(self.new, **case),
                                         legacy.legacy_search(self.old, **case))

    def _spy_knn(self):
        seen = []
        real = _kbindex._knn

        def knn(conn, blob, pool, layer=None):
            seen.append((pool, layer))
            return real(conn, blob, pool, layer)

        return seen, patch.object(_kbindex, "_knn", knn)

    def test_the_knn_names_the_layer_and_asks_for_a_small_pool(self):
        trace = Trace(self.new)
        self.addCleanup(self.new.set_trace_callback, None)
        seen, spy = self._spy_knn()
        with spy:
            for k in (3, 5, 8, 20, 21, 2000, 5000):
                _kbindex.search(self.new, query_vector=self.queries[0], k=k,
                                layers=("memory",), fusion="cos")
        self.assertEqual(seen, [(20, "memory"), (20, "memory"), (20, "memory"),
                                (20, "memory"), (21, "memory"), (2000, "memory"),
                                (4096, "memory")])
        self.assertEqual(_kbindex.VEC0_MAX_K, 4096)
        self.assertEqual(_kbindex.layer_pool(3), 20)
        self.assertEqual(_kbindex.layer_pool(5), 20,
                         "kb-eval asks k=5 and the hook k=3: both must search the same pool")
        self.assertEqual([_kbindex.layer_pool(k) for k in range(1, 21)], [20] * 20,
                         "below the floor the pool does not move with k")
        self.assertEqual(len(trace.knn()), 7)
        self.assertEqual(trace.count(LAYER_SQL), 7)
        self.assertEqual(trace.count(COUNT_SQL), 0, "the corpus size is not needed any more")

    def test_the_pool_can_be_set_per_call_and_from_the_environment(self):
        seen, spy = self._spy_knn()
        query = self.queries[0]
        with spy:
            _kbindex.search(self.new, query_vector=query, k=3, layers=("wiki",), pool=7)
            with patch.dict(os.environ, {"KB_LAYER_POOL": "11"}):
                _kbindex.search(self.new, query_vector=query, k=3, layers=("wiki",))
                _kbindex.search(self.new, query_vector=query, k=3, layers=("wiki",), pool=7)
            with patch.dict(os.environ, {"KB_LAYER_POOL": "999999"}):
                _kbindex.search(self.new, query_vector=query, k=3, layers=("wiki",))
            for junk in ("", "0", "-4", "many"):
                with patch.dict(os.environ, {"KB_LAYER_POOL": junk}):
                    _kbindex.search(self.new, query_vector=query, k=3, layers=("wiki",))
            _kbindex.search(self.new, query_vector=query, k=3, layers=("wiki",), pool=99999)
        # Junk in KB_LAYER_POOL leaves the layer its own default: the whole
        # layer for the wiki (see PoolPerLayerTest).
        self.assertEqual([pool for pool, _ in seen],
                         [7, 11, 7, 4096, 4096, 4096, 4096, 4096, 4096])
        self.assertEqual({layer for _, layer in seen}, {"wiki"})

    def test_the_first_hits_do_not_depend_on_how_many_are_asked(self):
        """The hook's wiki block is the top of the list whatever
        retrieve_top_n says, and kb-eval (k=5) scores the pool the hook (k=3)
        injects from. With a pool that grew with k, "minmax" and "rrf" scored
        a search for 8 on another scale than a search for 3: other scores,
        and in 20 of 40 cases of this fixture another top 3."""
        compared = 0
        for query in self.queries:
            for fusion in FUSIONS:
                for text in ("", "alpha golf kilo"):
                    case = dict(query_vector=query, query_text=text, layers=("wiki",),
                                fusion=fusion, min_cos=0.2)
                    short = _kbindex.search(self.new, k=3, **case)
                    for k in (5, 6, 8, 20):
                        with self.subTest(fusion=fusion, text=text, k=k):
                            self.assertEqual(
                                _kbindex.search(self.new, k=k, **case)[:3], short)
                            compared += len(short)
        self.assertGreater(compared, 100, "vacuous: nothing was compared")

    def test_a_pool_is_never_smaller_than_the_number_of_hits_asked(self):
        """A pool below k would return fewer hits than the layer holds, and
        say nothing."""
        query = self.queries[0]
        case = dict(query_vector=query, k=30, layers=("memory",), fusion="cos")
        truth = [p for p, _ in _brute_force(self.docs, query, "memory", 30)]
        self.assertEqual([r["path"] for r in _kbindex.search(self.new, pool=5, **case)],
                         truth)
        with patch.dict(os.environ, {"KB_LAYER_POOL": "10"}):
            self.assertEqual(_kbindex.layer_pool(30), 30)
            self.assertEqual([r["path"] for r in _kbindex.search(self.new, **case)],
                             truth)

    def test_a_layer_given_twice_is_still_one_layer(self):
        seen, spy = self._spy_knn()
        with spy:
            _kbindex.search(self.new, query_vector=self.queries[0], k=3,
                            layers=["wiki", "wiki"])
        self.assertEqual(seen, [(4096, "wiki")], "the wiki pool: the whole layer")

    def test_an_unknown_layer_gives_nothing_and_does_not_raise(self):
        self.assertEqual(
            _kbindex.search(self.new, query_vector=self.queries[0], layers=("scene",)), [])

    def test_the_pool_counts_candidates_before_the_status_filter(self):
        """The limit of a small pool, written down: documents of another
        status take up places in it. kb-index.db holds current documents only
        (build-kb-index collects nothing else); a caller whose layer mixes
        statuses asks for a pool that covers the layer, as _experience does."""
        docs = [dict(d) for d in self.docs]
        query = self.queries[2]
        near = [p for p, _ in _brute_force(docs, query, "memory", 25)]
        for doc in docs:
            if doc["path"] in near[:24]:
                doc["status"] = "superseded"
        conn = _index(2, docs)
        try:
            case = dict(query_vector=query, k=3, layers=("memory",), fusion="cos")
            self.assertEqual(_kbindex.search(conn, **case), [])
            wide = _kbindex.search(conn, pool=_kbindex.VEC0_MAX_K, **case)
            self.assertEqual([r["path"] for r in wide][:1], near[24:25])
            self.assertEqual(len(wide), 3)
        finally:
            conn.close()


class PoolPerLayerTest(IndexCase):
    """The pool of a single-layer search differs per layer, by decision.

    Measured on 1553 labelled questions of a real vault (kb-eval, k=5 and 3):
    the memory layer gave the same results as v0.41.0 with a pool of 20, and a
    pool of 4096 cost about 91 ms more and would take the bit shortlist away.
    The wiki layer with a pool of 20 lost 4 and gained 1 at hit@1 and injected
    51 keyword-only articles without a cosine (all of a true cosine below
    0.50); with a pool that covers the layer it gained 1 and lost none, for
    about 12 ms. So the wiki pool is the whole layer (VEC0_MAX_K: the LIMIT of
    a KNN inside a partition returns the layer when it is smaller) and the
    memory pool stays at the floor."""

    def _spy_knn(self):
        seen = []
        real = _kbindex._knn

        def knn(conn, blob, pool, layer=None):
            seen.append((pool, layer))
            return real(conn, blob, pool, layer)

        return seen, patch.object(_kbindex, "_knn", knn)

    def test_the_table(self):
        self.assertEqual(_kbindex.LAYER_POOLS, {"wiki": _kbindex.VEC0_MAX_K})
        self.assertEqual(_kbindex.LAYER_POOL_FLOOR, 20)

    def test_layer_pool_per_layer(self):
        for k in (1, 3, 5, 20, 21, 4096, 5000):
            with self.subTest(k=k):
                self.assertEqual(_kbindex.layer_pool(k, "wiki"), _kbindex.VEC0_MAX_K)
        self.assertEqual([_kbindex.layer_pool(k, "memory") for k in (1, 3, 5, 20, 21, 30)],
                         [20, 20, 20, 20, 21, 30])
        self.assertEqual(_kbindex.layer_pool(3), 20, "no layer: the floor, as before")
        self.assertEqual(_kbindex.layer_pool(3, "raw"), 20, "a layer not in the table")
        self.assertEqual(_kbindex.layer_pool(5000, "memory"), _kbindex.VEC0_MAX_K)

    def test_a_wiki_search_takes_the_whole_layer_and_a_memory_search_twenty(self):
        trace = Trace(self.new)
        self.addCleanup(self.new.set_trace_callback, None)
        seen, spy = self._spy_knn()
        with spy:
            for k in (3, 5):
                _kbindex.search(self.new, query_vector=self.queries[0], k=k,
                                query_text="alpha golf", layers=("wiki",), fusion="minmax")
                _kbindex.search(self.new, query_vector=self.queries[0], k=k,
                                layers=("memory",), fusion="cos")
        self.assertEqual(seen, [(4096, "wiki"), (20, "memory")] * 2)
        lexical = [s for s in trace.statements if FTS_SQL in s]
        self.assertEqual(len(lexical), 2, "the wiki searches; memory has no lexical arm")
        self.assertTrue(all(s.endswith("LIMIT 4096") for s in lexical), lexical)
        self.assertEqual(trace.count(COUNT_SQL), 0, "no statement to size the layer")

    def test_the_wiki_pool_holds_every_article_of_the_layer(self):
        """A pool that covers the layer: every article is a vector candidate
        and has its cosine, whatever k is asked."""
        query = self.queries[1]
        for k in (3, 5, 30):
            with self.subTest(k=k):
                rows = _kbindex.search(self.new, query_vector=query, k=k,
                                       layers=("wiki",), fusion="cos")
                truth = _brute_force(self.docs, query, "wiki", 30)
                self.assertEqual([r["path"] for r in rows], [p for p, _ in truth][:k])

    def test_kb_layer_pool_overrides_both_layers(self):
        """KB_LAYER_POOL stays one knob for every layer, as evaluation scripts
        set it: a whole number above 0 is the pool of both; anything else
        leaves each layer its own default. ``pool=`` on search() beats both."""
        seen, spy = self._spy_knn()
        query = self.queries[0]

        def both():
            for layer in ("wiki", "memory"):
                _kbindex.search(self.new, query_vector=query, k=3, layers=(layer,))

        with spy:
            with patch.dict(os.environ, {"KB_LAYER_POOL": "11"}):
                both()
                self.assertEqual(_kbindex.layer_pool(3, "wiki"), 11)
                _kbindex.search(self.new, query_vector=query, k=3, layers=("wiki",), pool=7)
            with patch.dict(os.environ, {"KB_LAYER_POOL": "20"}):
                both()
            for junk in ("", "0", "-4", "many"):
                with patch.dict(os.environ, {"KB_LAYER_POOL": junk}):
                    both()
        self.assertEqual(seen, [(11, "wiki"), (11, "memory"), (7, "wiki"),
                                (20, "wiki"), (20, "memory")]
                         + [(4096, "wiki"), (20, "memory")] * 4)

    def test_an_old_index_is_searched_as_v0_41_0_searched_it(self):
        """Layout 1 has no partition: the table does not reach it."""
        for query in self.queries:
            for fusion in FUSIONS:
                case = dict(query_vector=query, query_text="alpha golf kilo", k=3,
                            layers=("wiki",), fusion=fusion, min_cos=0.2)
                with self.subTest(fusion=fusion):
                    self.assertEqual(_kbindex.search(self.old, **case),
                                     legacy.legacy_search(self.old, **case))


class StarvationTest(unittest.TestCase):
    """A layer is found whatever the size of the layers next to it."""

    def test_a_small_layer_survives_a_larger_one_beyond_the_4096_cap(self):
        """The old pool covered the whole corpus so that no layer could be
        crowded out (TASK-10), until the corpus outgrew what sqlite-vec accepts
        for k. From 4097 documents on, a layer whose documents all rank beyond
        the nearest 4096 came back empty. A partition cannot be crowded out."""
        n_near = _kbindex.VEC0_MAX_K + 40
        docs = [{"path": f"memory/m{n:05d}.md", "layer": "memory", "status": "current",
                 "body": "x", "vector": [1.0, 0.001 * (n % 50), 0.0, 0.0, 0.0, 0.0],
                 "file_hash": "h"} for n in range(n_near)]
        docs += [{"path": f"wiki/w{n}.md", "layer": "wiki", "status": "current",
                  "body": "x", "vector": [0.2, 1.0, 0.1 * n, 0.0, 0.0, 0.0],
                  "file_hash": "h"} for n in range(3)]
        query = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        case = dict(query_vector=query, k=3, layers=("wiki",), fusion="cos")
        old = _index(1, docs)
        new = _index(2, docs)
        try:
            self.assertEqual(legacy.legacy_search(old, **case), [],
                             "premise: the old code starves this layer")
            self.assertEqual(_kbindex.search(old, **case), [],
                             "an old index keeps the old behaviour until it is migrated")
            found = _kbindex.search(new, **case)
            self.assertEqual([r["path"] for r in found],
                             [p for p, _ in _brute_force(docs, query, "wiki", 3)])
            _kbindex.migrate_vec_layout(old)
            self.assertEqual(_kbindex.search(old, **case), found)
        finally:
            old.close()
            new.close()


class LexicalArmTest(unittest.TestCase):
    """The lexical arm of a single-layer search looks in that layer."""

    def setUp(self):
        # Hermetic: a pool or a lexical switch left in the caller's
        # environment must not decide what these tests see.
        patcher = patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in ("KB_MEMORY_FTS", "KB_LAYER_POOL"):
            os.environ.pop(key, None)
        docs = []
        # Memories that match the query words far better than the article does.
        for n in range(60):
            docs.append({"path": f"memory/m{n:02d}.md", "layer": "memory",
                         "status": "current", "file_hash": "h",
                         "body": "kernreactor splijtstof " * 12,
                         "vector": [1.0, 0.01 * n, 0.0, 0.0, 0.0, 0.0]})
        # Thirty articles near the query that do not mention the words ...
        for n in range(30):
            docs.append({"path": f"wiki/near{n:02d}.md", "layer": "wiki",
                         "status": "current", "file_hash": "h",
                         "body": "an article about something else entirely",
                         "vector": [1.0, 0.0, 0.01 * (n + 1), 0.0, 0.0, 0.0]})
        # ... and the one that does, far from the query: only words find it.
        docs.append({"path": "wiki/lexical.md", "layer": "wiki", "status": "current",
                     "file_hash": "h", "title": "Lexical",
                     "body": "a long article that mentions the kernreactor once " + "filler " * 80,
                     "vector": [-1.0, 0.0, 0.0, 0.3, 0.0, 0.0]})
        self.docs = docs
        self.query = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        self.text = "Hoe werkt de kernreactor met splijtstof?"
        self.new = _index(2, docs)
        self.addCleanup(self.new.close)

    def test_the_premise_only_words_find_the_article(self):
        nearest = [p for p, _ in _brute_force(self.docs, self.query, "wiki", 20)]
        self.assertNotIn("wiki/lexical.md", nearest)
        pool = _kbindex.layer_pool(3)
        overall = [r[0] for r in self.new.execute(
            "SELECT d.path FROM fts_docs JOIN docs d ON d.doc_id = fts_docs.rowid "
            "WHERE fts_docs MATCH ? ORDER BY fts_docs.rank LIMIT ?",
            (_kbindex.fts_expr(self.text), pool)).fetchall()]
        self.assertEqual(len(overall), pool)
        self.assertTrue(all(p.startswith("memory/") for p in overall),
                        "a lexical arm over every layer holds no article at all")

    def test_a_wiki_search_finds_the_article_by_its_words(self):
        """Found means: in the candidates, marked as a keyword hit, and past
        the relevance floor although it has no cosine. Where it RANKS is the
        fusion's business: "rrf" puts the best keyword hit next to the best
        vector hit, "minmax" gives it the lexical weight, "cos" the floor of
        the pool. So the top 3 is asked of "rrf" and the whole pool of all.

        With a pool of 20 (``pool=20``), so that the article is outside the
        vector pool. The wiki layer's own default is the whole layer, where
        the article also has its cosine: see
        test_a_default_wiki_search_gives_a_keyword_hit_its_cosine."""
        top = _kbindex.search(self.new, query_vector=self.query, query_text=self.text,
                              k=3, layers=("wiki",), min_cos=0.5, fusion="rrf", pool=20)
        self.assertIn("wiki/lexical.md", [r["path"] for r in top])
        # A floor that no article reaches by its vector (the nearest one has
        # cosine 0.99995) leaves exactly what the words found.
        for fusion in FUSIONS:
            with self.subTest(fusion=fusion):
                rows = _kbindex.search(self.new, query_vector=self.query,
                                       query_text=self.text, k=3, pool=20,
                                       layers=("wiki",), min_cos=0.99999, fusion=fusion)
                self.assertEqual([r["path"] for r in rows], ["wiki/lexical.md"])
                self.assertTrue(rows[0]["fts"])
                self.assertIsNone(rows[0]["cos"])
                self.assertEqual(rows[0]["layer"], "wiki")
                self.assertEqual(
                    _kbindex.search(self.new, query_vector=self.query, k=3, pool=20,
                                    layers=("wiki",), min_cos=0.99999, fusion=fusion),
                    [], "premise: without the words nothing passes this floor")

    def test_the_lexical_statement_joins_docs_on_the_layer(self):
        trace = Trace(self.new)
        _kbindex.search(self.new, query_vector=self.query, query_text=self.text,
                        k=3, layers=("wiki",))
        lexical = [s for s in trace.statements if FTS_SQL in s]
        self.assertEqual(len(lexical), 1)
        self.assertIn("JOIN docs", lexical[0])
        self.assertIn("docs.layer =", lexical[0])
        self.assertTrue(lexical[0].endswith("LIMIT 4096"), lexical[0][-60:])

    def test_the_lexical_arm_is_cut_at_the_pool(self):
        """Only the best keyword matches of the layer, as many as the pool,
        count as keyword hits. That cut sets the scale of the lexical arm and
        decides which documents pass the relevance floor on their words, so it
        is part of the scoring and is pinned here, with a pool of 20. The
        wiki layer's default pool is the whole layer: there every keyword
        match of the layer counts."""
        docs = [dict(d) for d in self.docs]
        # 24 articles that match the words better than weak.md does, all far
        # from the query; weak.md mentions the word once and is the nearest.
        for n in range(24):
            docs.append({"path": f"wiki/strong{n:02d}.md", "layer": "wiki",
                         "status": "current", "file_hash": "h",
                         "body": "kernreactor splijtstof " * 12,
                         "vector": [-1.0, 0.0, 0.0, 0.2, 0.01 * n, 0.0]})
        docs.append({"path": "wiki/weak.md", "layer": "wiki", "status": "current",
                     "file_hash": "h",
                     "body": "one mention of the kernreactor and then " + "filler " * 80,
                     "vector": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0]})
        conn = _index(2, docs)
        self.addCleanup(conn.close)
        ranked = [r[0] for r in conn.execute(
            "SELECT d.path FROM fts_docs JOIN docs d ON d.doc_id = fts_docs.rowid "
            "WHERE fts_docs MATCH ? AND d.layer = 'wiki' ORDER BY fts_docs.rank",
            (_kbindex.fts_expr(self.text),)).fetchall()]
        self.assertEqual(len(ranked), 26)
        self.assertGreater(ranked.index("wiki/weak.md"), 20,
                           "premise: weak.md is not among the 20 best matches")
        case = dict(query_vector=self.query, query_text=self.text, k=3,
                    layers=("wiki",), fusion="minmax")
        cut = _kbindex.search(conn, pool=20, **case)
        self.assertEqual(cut[0]["path"], "wiki/weak.md")
        self.assertFalse(cut[0]["fts"], "the 21st keyword match and beyond do not count")
        whole = _kbindex.search(conn, pool=_kbindex.VEC0_MAX_K, **case)
        self.assertTrue([r for r in whole if r["path"] == "wiki/weak.md"][0]["fts"])
        self.assertEqual(_kbindex.search(conn, **case), whole, "the wiki default")
        # A floor that only weak.md reaches by its vector: every other row is
        # there on its words alone.
        passed = _kbindex.search(conn, query_vector=self.query, query_text=self.text,
                                 k=20, layers=("wiki",), fusion="rrf", pool=20,
                                 min_cos=0.99999999)
        self.assertEqual(len(passed), 20)
        self.assertEqual([r["path"] for r in passed if not r["fts"]], ["wiki/weak.md"])

    def test_cos_fusion_with_a_lexical_arm_is_not_what_the_old_code_returned(self):
        """Known limit, pinned so that nobody reads the number as a cosine.

        A keyword hit outside the vector pool has no cosine, and "cos" scores
        it at the lowest cosine IN the pool. The old pool was the whole corpus,
        so the article was in it and scored its real cosine. In a pool of 20
        it is not, and the lowest cosine of the 20 nearest articles is a high
        number: the hook would print 0.98 for an article that points the
        other way. "cos" is for a search without a lexical arm on a layer
        with a pool of 20. (The wiki layer's default pool is the whole layer,
        where the article is in the pool again: see
        test_a_default_wiki_search_gives_a_keyword_hit_its_cosine.)"""
        old = _index(1, self.docs)
        self.addCleanup(old.close)
        case = dict(query_vector=self.query, query_text=self.text, k=3,
                    layers=("wiki",), fusion="cos", min_cos=0.99999)
        nearest = _brute_force(self.docs, self.query, "wiki", 31)
        real = dict(nearest)["wiki/lexical.md"]
        self.assertLess(real, -0.9, "premise: the article points away from the query")
        before = legacy.legacy_search(old, **case)
        self.assertEqual([r["path"] for r in before], ["wiki/lexical.md"])
        self.assertAlmostEqual(before[0]["cos"], real, places=5)
        self.assertEqual(before[0]["score"], before[0]["cos"])
        self.assertEqual(_kbindex.search(old, pool=20, **case), before,
                         "layout 1: unchanged, a pool does not reach it")
        after = _kbindex.search(self.new, pool=20, **case)
        self.assertEqual([r["path"] for r in after], ["wiki/lexical.md"])
        self.assertIsNone(after[0]["cos"])
        self.assertAlmostEqual(after[0]["score"], nearest[19][1], places=5,
                               msg="the cosine of the 20th nearest article")
        self.assertGreater(after[0]["score"], 0.98)

    def test_kb_memory_fts_on_layout_2_is_not_the_arm_that_was_measured(self):
        """KB_MEMORY_FTS=1 exists to re-run the measurement that took the
        lexical arm off the memory layer (TASK-128). On layout 2 it turns on
        the per-layer arm: the pool's best keyword matches of the memory layer,
        where the measured one ranked up to 4096 matches of every layer. The
        results differ, so such a re-run needs an index of layout 1."""
        old = _index(1, self.docs)
        self.addCleanup(old.close)
        case = dict(query_vector=self.query, query_text=self.text, k=30,
                    layers=("memory",), fusion="rrf")
        with patch.dict(os.environ, {"KB_MEMORY_FTS": "1"}):
            before = legacy.legacy_search(old, **case)
            self.assertEqual(_kbindex.search(old, **case), before, "layout 1: unchanged")
            after = _kbindex.search(self.new, **case)
        self.assertEqual(sum(r["fts"] for r in before), 30)
        self.assertEqual(sum(r["fts"] for r in after), 30)
        self.assertNotEqual([r["score"] for r in after], [r["score"] for r in before])

    def test_a_default_wiki_search_gives_a_keyword_hit_its_cosine(self):
        """The pool of the wiki layer is the layer, so an article found by its
        words is also a vector candidate and carries its real cosine, as in
        v0.41.0. In a pool of 20 it had none (see the test below, which pins
        that limit with ``pool=20``)."""
        old = _index(1, self.docs)
        self.addCleanup(old.close)
        real = dict(_brute_force(self.docs, self.query, "wiki", 31))["wiki/lexical.md"]
        for fusion in FUSIONS:
            with self.subTest(fusion=fusion):
                case = dict(query_vector=self.query, query_text=self.text, k=3,
                            layers=("wiki",), fusion=fusion, min_cos=0.99999)
                rows = _kbindex.search(self.new, **case)
                self.assertEqual([r["path"] for r in rows], ["wiki/lexical.md"])
                self.assertTrue(rows[0]["fts"])
                self.assertAlmostEqual(rows[0]["cos"], real, places=5)
        case = dict(query_vector=self.query, query_text=self.text, k=3,
                    layers=("wiki",), fusion="cos", min_cos=0.99999)
        self.assertEqual(_kbindex.search(self.new, **case),
                         legacy.legacy_search(old, **case),
                         "cos with a lexical arm: what v0.41.0 returned")

    def test_a_layer_given_twice_keeps_its_lexical_arm_as_before(self):
        """v0.41.0 dropped the lexical arm for ``layers == ("memory",)`` and for
        nothing else. A caller that names the layer twice had the arm then, and
        has it on both layouts now."""
        for layout in (1, 2):
            with self.subTest(layout=layout):
                conn = _index(layout, self.docs)
                self.addCleanup(conn.close)
                trace = Trace(conn)
                _kbindex.search(conn, query_vector=self.query, query_text=self.text,
                                k=3, layers=("memory", "memory"))
                self.assertEqual(trace.count(FTS_SQL), 1)
                trace.clear()
                _kbindex.search(conn, query_vector=self.query, query_text=self.text,
                                k=3, layers=("memory",))
                self.assertEqual(trace.count(FTS_SQL), 0)

    def test_a_memory_search_still_has_no_lexical_arm(self):
        trace = Trace(self.new)
        rows = _kbindex.search(self.new, query_vector=self.query, query_text=self.text,
                               k=3, layers=("memory",), fusion="cos")
        self.assertEqual(trace.count(FTS_SQL), 0)
        self.assertTrue(rows and not any(r["fts"] for r in rows))

    def test_kb_memory_fts_turns_it_on_for_the_memory_layer_only(self):
        trace = Trace(self.new)
        with patch.dict(os.environ, {"KB_MEMORY_FTS": "1"}):
            rows = _kbindex.search(self.new, query_vector=self.query,
                                   query_text=self.text, k=3, layers=("memory",))
        lexical = [s for s in trace.statements if FTS_SQL in s]
        self.assertEqual(len(lexical), 1)
        self.assertIn("docs.layer =", lexical[0])
        self.assertTrue(all(r["layer"] == "memory" and r["fts"] for r in rows))

    def test_a_query_that_fts_cannot_parse_still_returns_the_vector_hits(self):
        with patch.object(_kbindex, "fts_expr", lambda text: 'broken "'):
            rows = _kbindex.search(self.new, query_vector=self.query,
                                   query_text="x", k=3, layers=("wiki",))
        self.assertEqual(len(rows), 3)
        self.assertFalse(any(r["fts"] for r in rows))


class MemoTest(IndexCase):
    """SearchMemo on a per-layer index: one KNN per layer, not per search."""

    def test_two_layers_take_two_small_scans_and_a_repeat_takes_none(self):
        trace = Trace(self.new)
        self.addCleanup(self.new.set_trace_callback, None)
        query = self.queries[0]
        plain = [_kbindex.search(self.new, query_vector=query, k=3, layers=(layer,),
                                 query_text="alpha golf", min_cos=0.2, fusion=fusion)
                 for layer, fusion in (("wiki", "minmax"), ("memory", "cos"))]
        trace.clear()
        memo = _kbindex.SearchMemo(self.new)
        shared = [_kbindex.search(self.new, query_vector=query, k=3, layers=(layer,),
                                  query_text="alpha golf", min_cos=0.2, fusion=fusion,
                                  memo=memo)
                  for layer, fusion in (("wiki", "minmax"), ("memory", "cos"))]
        self.assertEqual(shared, plain)
        self.assertEqual(len(trace.knn()), 2)
        self.assertEqual(trace.count(LAYER_SQL), 2)
        self.assertEqual(trace.count(LAYOUT_SQL), 1, "the layout is read once per memo")
        self.assertEqual(trace.count(COUNT_SQL), 0)
        trace.clear()
        again = _kbindex.search(self.new, query_vector=query, k=5, layers=("memory",),
                                fusion="cos", memo=memo)
        self.assertEqual(len(trace.knn()), 0, "k=5 and k=3 share the pool of 20")
        self.assertEqual([r["path"] for r in again[:3]], [r["path"] for r in plain[1]])

    def test_a_memo_never_answers_one_layer_with_the_rows_of_another(self):
        query = self.queries[3]
        memo = _kbindex.SearchMemo(self.new)
        for layers in (("wiki",), ("memory",), None, ("wiki", "memory")):
            with self.subTest(layers=layers):
                self.assertEqual(
                    _kbindex.search(self.new, query_vector=query, k=4, layers=layers,
                                    fusion="cos", memo=memo),
                    _kbindex.search(self.new, query_vector=query, k=4, layers=layers,
                                    fusion="cos"))


class ScoresChangeOnPurposeTest(IndexCase):
    """Not a regression, a decision: "minmax" and "rrf" score a single-layer
    search inside that layer's pool. Before, the scale was set by every layer
    at once: the best wiki hit scored below 1.0 whenever a memory was nearer,
    and its rank counted the memories in front of it."""

    def test_the_best_hit_of_a_layer_now_tops_its_own_scale(self):
        changed = 0
        for query in self.queries:
            case = dict(query_vector=query, k=3, layers=("wiki",))
            for fusion, top in (("minmax", 1.0), ("rrf", 1.0 / 60)):
                rows = _kbindex.search(self.new, fusion=fusion, **case)
                before = legacy.legacy_search(self.old, fusion=fusion, **case)
                self.assertAlmostEqual(rows[0]["score"], top, places=9)
                # Without a lexical arm the ORDER is still the cosine order.
                self.assertEqual([r["path"] for r in rows], [r["path"] for r in before])
                self.assertEqual([r["cos"] for r in rows], [r["cos"] for r in before])
                changed += [r["score"] for r in rows] != [r["score"] for r in before]
        self.assertGreater(changed, 0, "the fixture never showed the difference")


if __name__ == "__main__":
    unittest.main()
