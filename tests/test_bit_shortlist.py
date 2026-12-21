"""A single-layer search that takes its candidates from the bit vectors.

On a layout 3 index (see tests/test_bit_layout.py) a search that names exactly
one layer no longer reads every float vector of that layer. It asks sqlite-vec
for the documents whose bit vector is nearest to the query's (Hamming distance,
one bit per dimension), a shortlist of 200, reads the exact distance of those
200 from their float vectors, and goes on with the nearest ``pool`` of them.
Pool, lexical arm, fusion, threshold and status filter are what they were.

What these tests pin:

  - the hits are those of the exact search (ids, order, cos, score, fts)
    whenever the shortlist holds the pool's true candidates. "Holds" is checked
    in Python per query, with the bound that does not depend on the order
    sqlite-vec gives equal Hamming distances;
  - also between documents at exactly the same distance: the order among
    those is sqlite-vec's own, so a pool with such a tie in it is read from
    the exact scan after all;
  - the limit: a nearest neighbour whose bits differ from the query's in more
    places than those of a shortlist's worth of other documents is NOT found.
    A fixture built for that shows it, and shows it found by a shortlist that
    is large enough;
  - a pool is served from the shortlist only when the shortlist is at least
    ten times as large (``SHORTLIST_PER_POOL``: 200 for the pool of 20, as
    measured). For any larger pool the search falls back to the exact scan of
    the layer (``KB_LAYER_POOL=50`` or 4096, ``pool=``, a k above 20): a pool
    is never silently filled with what a too-small shortlist happens to hold;
  - the pool of each layer as shipped (``LAYER_POOLS``): the wiki layer
    takes the whole layer, which no shortlist serves, so a wiki search scans
    its floats; the memory layer keeps the pool of 20 and takes the bits.
    The tests of the mechanism empty that table and use the fixture's wiki
    layer as a second layer with the pool of 20;
  - ``KB_LAYER_SHORTLIST=0`` turns the shortlist off, a positive number sets
    its size, anything else is ignored;
  - nothing changes for a search over several layers or over all of them, nor
    on an index of layout 1 or 2, also at a dimension that could carry bits;
  - the shortlist is used only in the setting it was measured in. Below
    2560 dimensions (``SHORTLIST_MIN_DIM``), and on a layer with room for no
    more than 2000 vectors (``SHORTLIST_MIN_LAYER``), a search scans the
    floats of its layer, as on layout 2: there the scan is as fast or faster,
    and exact.

Real sqlite-vec, fake vectors, no embedding model. The fixtures are far
smaller than the measured setting, so the tests of the mechanism lift its
conditions (``EnvCase.SETTING``); ``MeasuredSettingTest`` runs with the
constants as they are shipped, and ``RealShapeTest`` on an index of the real
shape (2560 dimensions, a layer of more than 2000 documents).
"""
from __future__ import annotations

import os
import random
import sqlite3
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

DIM = 64
EMBED_ID = "ollama:test"
WORDS = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf",
         "hotel", "india", "juliet", "kilo", "lima"]
FUSIONS = ("rrf", "cos", "minmax")
# Needles for the statement trace, from the fixed part of each statement.
FLOAT_KNN_SQL = "FROM vec_docs WHERE embedding MATCH"
BIT_KNN_SQL = "FROM vec_docs WHERE embedding_bit MATCH"
RESCORE_SQL = "vec_distance_L2(embedding"
LAYER_SQL = "AND layer ="
SIZE_SQL = "FROM vec_docs_chunks"
ENV_KEYS = ("KB_LAYER_SHORTLIST", "KB_LAYER_POOL", "KB_MEMORY_FTS")
#: The pool of each layer as shipped: the wiki layer takes the whole layer.
SHIPPED_POOLS = dict(_kbindex.LAYER_POOLS)


def _corpus(seed: int = 7, n_wiki: int = 40, n_memory: int = 160, dim: int = DIM) -> list:
    """Documents of two layers in mixed order. Every tenth memory document is
    superseded: search() filters it after the pool was cut."""
    rng = random.Random(seed)
    docs = []
    for layer, count in (("wiki", n_wiki), ("memory", n_memory)):
        for n in range(count):
            docs.append({
                "path": f"{layer}/{layer[0]}{n:03d}.md", "layer": layer,
                "status": "superseded" if (layer == "memory" and n % 10 == 9) else "current",
                "body": " ".join(rng.choice(WORDS) for _ in range(rng.randint(3, 7))),
                "vector": [rng.gauss(0.0, 1.0) for _ in range(dim)],
                "file_hash": f"{layer[0]}{n}", "title": f"{layer} {n}",
                "created": "2026-06-01",
            })
    rng.shuffle(docs)
    return docs


def _queries(docs: list, seed: int = 11, n: int = 6) -> list:
    """Query vectors near a document each, as a real question is near what it
    asks about."""
    rng = random.Random(seed)
    out = []
    for _ in range(n):
        base = rng.choice(docs)["vector"]
        out.append([v + rng.gauss(0.0, 0.6) for v in base])
    return out


def _index(layout: int, docs: list, dim: int = DIM):
    conn = _kbindex.connect(":memory:")
    upsert = legacy.make_index(conn, layout, dim, EMBED_ID)
    _kbindex.set_unit_norm(conn, True)
    for doc in docs:
        upsert(conn, **doc)
    conn.commit()
    return conn


def _f32(vector) -> list:
    """The unit vector as the index stores it (float32)."""
    return list(struct.unpack(f"{len(vector)}f", _kbindex._serialize(_kbindex.unit(vector))))


def _ranked(docs: list, query, layer: str) -> list:
    """[(cosine, hamming, path)] of one layer, nearest first. The Hamming
    distance is that of the sign bits, which is what sqlite-vec stores."""
    q = _f32(query)
    q_bits = [v > 0 for v in q]
    rows = []
    for doc in docs:
        if doc["layer"] != layer:
            continue
        v = _f32(doc["vector"])
        rows.append((sum(a * b for a, b in zip(q, v)),
                     sum(1 for a, b in zip(q_bits, v) if a != (b > 0)),
                     doc["path"]))
    rows.sort(reverse=True)
    return rows


def _shortlist_needed(docs: list, query, layer: str, pool: int) -> int:
    """The shortlist size that certainly holds the ``pool`` nearest documents
    of the layer: every document whose bits are no farther from the query's
    than those of the worst of them. Certain, because it counts every document
    at an equal Hamming distance, whichever of those sqlite-vec returns first."""
    rows = _ranked(docs, query, layer)
    worst = max(hamming for _cos, hamming, _path in rows[:pool])
    return sum(1 for _cos, hamming, _path in rows if hamming <= worst)


class Trace:
    """The SQL one connection ran, for counting statements by their fixed part."""

    def __init__(self, conn):
        self.statements: list = []
        conn.set_trace_callback(self.statements.append)

    def clear(self) -> None:
        self.statements.clear()

    def count(self, needle: str) -> int:
        return sum(1 for s in self.statements if needle in s)

    def scans(self) -> tuple:
        """(float KNN, bit KNN, exact distances read) statements."""
        return (self.count(FLOAT_KNN_SQL), self.count(BIT_KNN_SQL),
                self.count(RESCORE_SQL))


class EnvCase(unittest.TestCase):
    """No knob of the caller's environment reaches a test."""

    #: The conditions of the measured setting, lifted so that a fixture of 64
    #: dimensions and 40 to 160 documents a layer shows the mechanism.
    #: ``LAYER_POOLS`` is emptied with them: as shipped the wiki layer takes
    #: the whole layer as its pool, which no shortlist serves, and the tests
    #: of the mechanism use the fixture's wiki layer as a second layer with
    #: the pool of 20. {} = the constants as shipped.
    SETTING = {"SHORTLIST_MIN_DIM": 8, "SHORTLIST_MIN_LAYER": 0, "LAYER_POOLS": {}}

    def setUp(self):
        patcher = patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in ENV_KEYS:
            os.environ.pop(key, None)
        if self.SETTING:
            setting = patch.multiple(_kbindex, **self.SETTING)
            setting.start()
            self.addCleanup(setting.stop)

    def env(self, **values):
        return patch.dict(os.environ, {k: str(v) for k, v in values.items()})

    def trace(self, conn) -> Trace:
        self.addCleanup(conn.set_trace_callback, None)
        return Trace(conn)


class IndexCase(EnvCase):
    """The same documents in an index of each layout."""

    @classmethod
    def setUpClass(cls):
        cls.docs = _corpus()
        cls.v1 = _index(1, cls.docs)
        cls.v2 = _index(2, cls.docs)
        cls.v3 = _index(3, cls.docs)
        cls.queries = _queries(cls.docs)

    @classmethod
    def tearDownClass(cls):
        for conn in (cls.v1, cls.v2, cls.v3):
            conn.close()

    @staticmethod
    def _cases():
        for layers in (("wiki",), ("memory",)):
            for fusion in FUSIONS:
                for text in ("", "alpha golf? and/or kilo"):
                    for min_cos, k in ((0.0, 3), (0.2, 8)):
                        yield dict(layers=layers, fusion=fusion, query_text=text,
                                   min_cos=min_cos, k=k)

    def exact(self, **kwargs) -> list:
        """The search with the shortlist turned off: the float scan."""
        with self.env(KB_LAYER_SHORTLIST=0):
            return _kbindex.search(self.v3, **kwargs)


class FixtureTest(IndexCase):

    def test_the_fixture_is_what_it_says(self):
        self.assertEqual([_kbindex.vec_layout(c) for c in (self.v1, self.v2, self.v3)],
                         [1, 2, 3])
        rows = [c.execute("SELECT doc_id, path, layer, status FROM docs "
                          "ORDER BY doc_id").fetchall()
                for c in (self.v1, self.v2, self.v3)]
        self.assertEqual(rows[0], rows[1])
        self.assertEqual(rows[1], rows[2])
        self.assertEqual(_kbindex.LAYER_SHORTLIST, 200)
        self.assertEqual(_kbindex.layer_shortlist(), 200)
        self.assertEqual(_kbindex.layer_pool(3), 20)


class ShortlistExactTest(IndexCase):
    """The hits of the exact search, from a fraction of its reading."""

    def test_a_shortlist_that_holds_the_layer_is_the_exact_search(self):
        """200 covers both layers of the fixture (40 and 160 documents): the
        bit statement orders them, the exact distances decide."""
        trace = self.trace(self.v3)
        hits = 0
        for query in self.queries:
            for case in self._cases():
                with self.subTest(**case):
                    trace.clear()
                    got = _kbindex.search(self.v3, query_vector=query, **case)
                    self.assertEqual(trace.scans(), (0, 1, 1))
                    self.assertEqual(got, self.exact(query_vector=query, **case))
                    self.assertEqual(
                        got, _kbindex.search(self.v2, query_vector=query, **case),
                        "not what the float scan of a layout 2 index returns")
                    hits += len(got)
        self.assertGreater(hits, 300, "vacuous: next to no hit was compared")

    def test_a_shortlist_smaller_than_the_layer_returns_the_same_when_it_holds_the_pool(self):
        """120 of the 160 memory documents, a pool of 5. The precondition is
        checked per query, so a fixture that stops meeting it fails here and
        not in the comparison."""
        compared = 0
        with self.env(KB_LAYER_SHORTLIST=120, KB_LAYER_POOL=5):
            trace = self.trace(self.v3)
            for query in self.queries:
                self.assertLessEqual(
                    _shortlist_needed(self.docs, query, "memory", 5), 120,
                    "fixture: the shortlist does not certainly hold the pool")
                for fusion in FUSIONS:
                    for text in ("", "alpha golf? and/or kilo"):
                        with self.subTest(fusion=fusion, text=text):
                            case = dict(query_vector=query, layers=("memory",), k=5,
                                        fusion=fusion, query_text=text, statuses=None)
                            trace.clear()
                            got = _kbindex.search(self.v3, **case)
                            self.assertEqual(trace.scans(), (0, 1, 1))
                            self.assertEqual(got, self.exact(**case))
                            self.assertEqual(got, _kbindex.search(self.v2, **case))
                            compared += len(got)
        self.assertGreater(compared, 100)

    def test_the_candidates_are_the_nearest_of_the_layer_with_their_exact_cosine(self):
        """Against brute force in Python, not against another SQL statement."""
        for query in self.queries:
            for layer in ("wiki", "memory"):
                with self.subTest(layer=layer):
                    got = _kbindex.search(self.v3, query_vector=query, k=20,
                                          layers=(layer,), fusion="cos", statuses=None)
                    expected = _ranked(self.docs, query, layer)[:20]
                    self.assertEqual([h["path"] for h in got], [p for _c, _h, p in expected])
                    for hit, (cos, _hamming, _path) in zip(got, expected):
                        self.assertAlmostEqual(hit["cos"], cos, places=5)

    def test_the_status_filter_still_comes_after_the_pool(self):
        """A superseded document takes its place in the pool and is dropped
        afterwards, as on the float path: the search does not reach past the
        pool to fill the gap."""
        seen = 0
        for query in self.queries:
            everything = _kbindex.search(self.v3, query_vector=query, k=20,
                                         layers=("memory",), fusion="cos", statuses=None)
            current = _kbindex.search(self.v3, query_vector=query, k=20,
                                      layers=("memory",), fusion="cos")
            self.assertEqual(current, [h for h in everything if h["status"] == "current"])
            seen += len(everything) - len(current)
        self.assertGreater(seen, 0, "vacuous: no superseded document was in a pool")

    def test_a_layer_without_documents(self):
        """No vector, so no layer large enough for a shortlist: the scan of
        nothing."""
        trace = self.trace(self.v3)
        self.assertEqual(
            _kbindex.search(self.v3, query_vector=self.queries[0], layers=("raw",)), [])
        self.assertEqual(trace.scans(), (1, 0, 0))

    def test_a_zero_vector_is_answered_by_the_exact_scan(self):
        """Every unit vector is equally far from the zero vector, give or take
        float32 rounding: the layer is full of ties between DIFFERENT vectors,
        and which of those the float scan names first is its own business.
        The search sees the ties and takes the exact scan's answer."""
        zero = [0.0] * DIM
        case = dict(query_vector=zero, layers=("wiki",), fusion="cos", k=20)
        trace = self.trace(self.v3)
        got = _kbindex.search(self.v3, **case)
        self.assertEqual(trace.scans(), (1, 1, 1), "shortlist, then the exact scan")
        self.assertEqual(len(got), 20)
        self.assertLess(len({h["cos"] for h in got}), 20, "vacuous: no tie in the pool")
        self.assertEqual(got, self.exact(**case))
        # Not compared with the layout 2 index: its float scan orders these
        # ties differently (another chunk size), which is why the order is
        # taken from the scan of this table and not worked out.
        self.assertEqual(sorted(h["cos"] for h in got),
                         sorted(h["cos"] for h in _kbindex.search(self.v2, **case)))

    def test_a_query_of_another_dimension_fails_as_it_did(self):
        short = [0.5] * (DIM - 8)
        for conn in (self.v2, self.v3):
            with self.assertRaises(sqlite3.OperationalError):
                _kbindex.search(conn, query_vector=short, layers=("wiki",))


class ShortlistLimitTest(EnvCase):
    """What a shortlist cannot do, shown on a fixture built against it.

    Eight dimensions. The query points along the first one and is barely
    positive in the other seven. The TARGET is its nearest neighbour by far
    (cosine 0.999) but barely negative in those seven: seven of its eight bits
    differ. Twenty DECOYS are positive everywhere, so their bits equal the
    query's, and they are much farther away (cosine below 0.8). Ranked by
    Hamming distance the target comes last of the layer.
    """

    QUERY = [1.0] + [0.005] * 7
    TARGET = [1.0] + [-0.005] * 7
    DIM = 8

    def setUp(self):
        super().setUp()
        self.docs = [{"path": "memory/target.md", "layer": "memory", "status": "current",
                      "body": "target", "vector": self.TARGET, "file_hash": "t",
                      "title": "target", "created": "2026-06-01"}]
        for n in range(20):
            self.docs.append({
                "path": f"memory/decoy{n:02d}.md", "layer": "memory", "status": "current",
                "body": "decoy", "vector": [1.0] + [0.35 + 0.02 * n] * 7,
                "file_hash": f"d{n}", "title": f"decoy {n}", "created": "2026-06-01"})
        for n in range(6):
            self.docs.append({
                "path": f"wiki/w{n}.md", "layer": "wiki", "status": "current",
                "body": "wiki", "vector": [1.0, 0.02 * (n + 1)] + [0.005] * 6,
                "file_hash": f"w{n}", "title": f"wiki {n}", "created": "2026-06-01"})
        self.conn = _index(3, self.docs, dim=self.DIM)
        self.addCleanup(self.conn.close)

    def _memory(self, **kwargs) -> list:
        return _kbindex.search(self.conn, query_vector=self.QUERY, k=3,
                               layers=("memory",), fusion="cos", **kwargs)

    def _nearest(self) -> list:
        """The one nearest document, from a pool of one: the smallest pool,
        so that a shortlist of ten times that is still too small here."""
        return _kbindex.search(self.conn, query_vector=self.QUERY, k=1, pool=1,
                               layers=("memory",), fusion="cos")

    def test_the_fixture_is_adversarial(self):
        rows = _ranked(self.docs, self.QUERY, "memory")
        self.assertEqual(rows[0][2], "memory/target.md")
        self.assertGreater(rows[0][0], 0.999)
        self.assertEqual(rows[0][1], 7, "seven of the target's eight bits differ")
        self.assertTrue(all(hamming == 0 and cos < 0.8 for cos, hamming, _p in rows[1:]))
        self.assertEqual(_shortlist_needed(self.docs, self.QUERY, "memory", 1), 21)

    def test_the_exact_search_finds_the_target(self):
        with self.env(KB_LAYER_SHORTLIST=0):
            hits = self._memory()
        self.assertEqual(hits[0]["path"], "memory/target.md")
        self.assertGreater(hits[0]["cos"], 0.999)

    def test_a_shortlist_that_is_too_small_misses_the_nearest_neighbour(self):
        """The limit. 10 candidates by bits, 20 documents ahead of the target:
        it is not among them, and no exact distance is read for it. Ten times
        the pool is the margin the search asks for, and here it is not
        enough."""
        with self.env(KB_LAYER_SHORTLIST=10):
            trace = self.trace(self.conn)
            hits = self._nearest()
        self.assertEqual(trace.scans(), (0, 1, 1), "the shortlist did not run")
        self.assertEqual(len(hits), 1)
        self.assertNotEqual(hits[0]["path"], "memory/target.md")
        # What it does return is the nearest of the shortlisted ten by exact
        # cosine, not the first by bits.
        exact = {path: cos for cos, _h, path in _ranked(self.docs, self.QUERY, "memory")}
        self.assertAlmostEqual(hits[0]["cos"], exact[hits[0]["path"]], places=5)
        self.assertLess(hits[0]["cos"], 0.8)

    def test_a_shortlist_that_holds_the_layer_finds_it(self):
        with self.env(KB_LAYER_SHORTLIST=0):
            exact = self._nearest()
        for size in (21, 32, 200):
            with self.subTest(shortlist=size):
                with self.env(KB_LAYER_SHORTLIST=size):
                    trace = self.trace(self.conn)
                    hits = self._nearest()
                self.assertEqual(trace.scans(), (0, 1, 1))
                self.assertEqual(hits, exact)
                self.assertEqual(hits[0]["path"], "memory/target.md")

    def test_the_default_shortlist_holds_this_layer(self):
        self.assertEqual(self._memory()[0]["path"], "memory/target.md")


class MeasuredSettingTest(IndexCase):
    """The constants as shipped. The shortlist of 200 was measured on vectors
    of 2560 dimensions and pays on a large layer only:

      - with fewer bits per vector the order of the bits says less about the
        order of the distances;
      - reading 200 float vectors one by one costs about as much as scanning
        1500 of them in a row, so on a small layer the scan is faster, and it
        is exact.

    Outside that setting a search scans the floats of its layer."""

    SETTING = {}

    def _scans(self, conn, **kwargs) -> tuple:
        trace = self.trace(conn)
        hits = _kbindex.search(conn, query_vector=self.queries[0], **kwargs)
        return trace.scans(), hits

    def lifted(self, **over):
        """Both conditions lifted for this 64-dimensional fixture, and every
        layer at the pool of 20, except what ``over`` sets."""
        setting = {"SHORTLIST_MIN_DIM": DIM, "SHORTLIST_MIN_LAYER": 0, "LAYER_POOLS": {}}
        setting.update(over)
        return patch.multiple(_kbindex, **setting)

    def test_the_constants(self):
        self.assertEqual(_kbindex.SHORTLIST_MIN_DIM, 2560)
        self.assertEqual(_kbindex.SHORTLIST_MIN_LAYER, 2000)
        self.assertEqual(_kbindex.SHORTLIST_PER_POOL, 10)
        self.assertEqual(_kbindex.LAYER_SHORTLIST,
                         _kbindex.SHORTLIST_PER_POOL * _kbindex.LAYER_POOL_FLOOR,
                         "the default shortlist serves exactly the default pool")

    def test_as_shipped_this_small_index_is_scanned(self):
        """The fixture has 64 dimensions, 40 and 160 documents, and a layout
        3 table: the bits are there, and they are not used."""
        self.assertEqual(_kbindex.vec_layout(self.v3), 3)
        for case in self._cases():
            with self.subTest(**case):
                scans, hits = self._scans(self.v3, **case)
                self.assertEqual(scans, (1, 0, 0))
                self.assertEqual(hits, _kbindex.search(
                    self.v2, query_vector=self.queries[0], **case))

    def test_the_dimension(self):
        case = dict(layers=("memory",), k=3, fusion="cos")
        with self.lifted(SHORTLIST_MIN_DIM=DIM + 1):
            scans, exact = self._scans(self.v3, **case)
        self.assertEqual(scans, (1, 0, 0))
        with self.lifted():
            scans, hits = self._scans(self.v3, **case)
        self.assertEqual(scans, (0, 1, 1))
        self.assertEqual(hits, exact)
        with self.lifted(SHORTLIST_MIN_DIM=_kbindex.SHORTLIST_MIN_DIM):
            self.assertEqual(self._scans(self.v3, **case)[0], (1, 0, 0), "as shipped")

    def test_the_size_of_a_layer_is_its_room_for_vectors(self):
        """Read from sqlite-vec's own list of chunks: the documents of the
        layer, rounded up to whole chunks of VEC_CHUNK_SIZE."""
        chunk = _kbindex.VEC_CHUNK_SIZE
        for layer, docs in (("wiki", 40), ("memory", 160)):
            with self.subTest(layer=layer):
                self.assertEqual(self.v3.execute(
                    "SELECT count(*) FROM docs WHERE layer = ?", (layer,)).fetchone()[0], docs)
                self.assertEqual(_kbindex._layer_slots(self.v3, layer),
                                 -(-docs // chunk) * chunk)
        self.assertEqual(_kbindex._layer_slots(self.v3, "raw"), 0, "no such layer")

    def test_a_layer_at_the_floor_is_scanned_and_one_above_it_is_not(self):
        case = dict(k=3, fusion="cos")
        for layer in ("wiki", "memory"):
            slots = _kbindex._layer_slots(self.v3, layer)
            with self.subTest(layer=layer, slots=slots):
                with self.lifted(SHORTLIST_MIN_LAYER=slots):
                    scans, exact = self._scans(self.v3, layers=(layer,), **case)
                self.assertEqual(scans, (1, 0, 0))
                self.assertEqual(exact, _kbindex.search(
                    self.v2, query_vector=self.queries[0], layers=(layer,), **case))
                with self.lifted(SHORTLIST_MIN_LAYER=slots - 1):
                    scans, hits = self._scans(self.v3, layers=(layer,), **case)
                self.assertEqual(scans, (0, 1, 1))
                self.assertEqual(hits, exact)

    def test_the_size_is_asked_only_when_everything_else_allows_the_shortlist(self):
        """One small statement, and not on the paths that never use the bits."""
        case = dict(query_vector=self.queries[0], k=3, fusion="cos")
        with self.lifted():
            for conn, kwargs, asked in (
                    (self.v3, {"layers": ("memory",)}, 1),
                    (self.v3, {"layers": ("memory",), "pool": 21}, 0),
                    (self.v3, {"layers": ("wiki", "memory")}, 0),
                    (self.v3, {"layers": None}, 0),
                    (self.v2, {"layers": ("memory",)}, 0),
                    (self.v1, {"layers": ("memory",)}, 0)):
                with self.subTest(layout=_kbindex.vec_layout(conn), **kwargs):
                    trace = self.trace(conn)
                    _kbindex.search(conn, **case, **kwargs)
                    self.assertEqual(trace.count(SIZE_SQL), asked)
            with self.env(KB_LAYER_SHORTLIST=0):
                trace = self.trace(self.v3)
                _kbindex.search(self.v3, layers=("memory",), **case)
                self.assertEqual(trace.count(SIZE_SQL), 0)
        trace = self.trace(self.v3)
        _kbindex.search(self.v3, layers=("memory",), **case)
        self.assertEqual(trace.count(SIZE_SQL), 0, "as shipped: the dimension said no")

    def test_the_wiki_pool_is_the_layer_and_is_never_served_from_the_bits(self):
        """The pools as shipped (``_kbindex.LAYER_POOLS``): the wiki layer
        takes the whole layer, which no shortlist of 200 can serve, so it
        scans its floats even where dimension and size would allow the bits.
        The memory layer keeps the pool of 20 and takes the bits."""
        seen = []
        real_knn, real_short = _kbindex._knn, _kbindex._knn_shortlist

        def knn(conn, blob, pool, layer=None):
            seen.append(("scan", pool, layer))
            return real_knn(conn, blob, pool, layer)

        def short(conn, blob, pool, layer, shortlist):
            seen.append(("bits", pool, layer))
            return real_short(conn, blob, pool, layer, shortlist)

        with self.lifted(LAYER_POOLS=SHIPPED_POOLS), patch.object(_kbindex, "_knn", knn), \
                patch.object(_kbindex, "_knn_shortlist", short):
            for text in ("", "alpha golf"):
                with self.subTest(text=text):
                    seen.clear()
                    wiki_case = dict(layers=("wiki",), k=3, fusion="minmax", query_text=text)
                    scans, wiki = self._scans(self.v3, **wiki_case)
                    self.assertEqual(scans, (1, 0, 0))
                    self.assertEqual(wiki, _kbindex.search(
                        self.v2, query_vector=self.queries[0], **wiki_case))
                    scans, _memory = self._scans(self.v3, layers=("memory",), k=3,
                                                 fusion="cos")
                    self.assertEqual(scans, (0, 1, 1))
                    self.assertEqual(seen, [("scan", 4096, "wiki"), ("scan", 4096, "wiki"),
                                            ("bits", 20, "memory")])

    def test_a_size_that_cannot_be_read_means_the_exact_scan(self):
        """The list of chunks is sqlite-vec's own table. Where it cannot be
        read as expected (here: a layout 1 table, whose chunks carry no
        layer) the size is 0, and 0 is never large enough for a shortlist."""
        self.assertEqual(_kbindex._layer_slots(self.v1, "memory"), 0)
        case = dict(layers=("memory",), k=3, fusion="cos")
        with self.lifted(SHORTLIST_MIN_LAYER=_kbindex.SHORTLIST_MIN_LAYER):
            with patch.object(_kbindex, "_layer_slots", return_value=0):
                scans, hits = self._scans(self.v3, **case)
        self.assertEqual(scans, (1, 0, 0))
        self.assertEqual(hits, _kbindex.search(
            self.v2, query_vector=self.queries[0], **case))


class RealShapeTest(EnvCase):
    """Every constant as shipped, on an index of the shape the shortlist was
    measured on: 2560 dimensions, and a memory layer with room for more than
    2000 vectors next to a small wiki layer. This is the test that fails when
    the conditions together, or a change in sqlite-vec's chunk table, turn
    the shortlist off for the index it was built for."""

    SETTING = {}
    DIM = 2560
    N_MEMORY = 2050
    N_WIKI = 60

    @classmethod
    def setUpClass(cls):
        rng = random.Random(2560)
        cls.base = [rng.random() - 0.5 for _ in range(cls.DIM)]

        def near(noise: float) -> list:
            return [v + noise * (rng.random() - 0.5) for v in cls.base]

        def far() -> list:
            return [rng.random() - 0.5 for _ in range(cls.DIM)]

        docs = []
        for layer, count in (("memory", cls.N_MEMORY), ("wiki", cls.N_WIKI)):
            for n in range(count):
                # Thirty documents around the query, each a little farther
                # than the one before; the rest of the layer points anywhere.
                vector = near(0.5 + 0.1 * (n // 60)) if n % 60 == 0 else far()
                docs.append({"path": f"{layer}/{layer[0]}{n:04d}.md", "layer": layer,
                             "status": "current", "body": "real shape", "vector": vector,
                             "file_hash": f"{layer[0]}{n}", "title": f"{layer} {n}",
                             "created": "2026-06-01"})
        cls.conn = _index(3, docs, dim=cls.DIM)
        cls.query = near(0.3)

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def test_the_fixture_is_of_the_real_shape(self):
        self.assertEqual(_kbindex.vec_layout(self.conn), 3)
        self.assertEqual(_kbindex.meta_get(self.conn, "dim"), "2560")
        self.assertGreater(_kbindex._layer_slots(self.conn, "memory"),
                           _kbindex.SHORTLIST_MIN_LAYER)
        self.assertLess(_kbindex._layer_slots(self.conn, "memory"),
                        self.N_MEMORY + _kbindex.VEC_CHUNK_SIZE)
        self.assertLessEqual(_kbindex._layer_slots(self.conn, "wiki"),
                             _kbindex.SHORTLIST_MIN_LAYER)

    def test_the_large_layer_is_searched_through_the_bits(self):
        for fusion, k in (("cos", 3), ("minmax", 5), ("rrf", 20)):
            with self.subTest(fusion=fusion, k=k):
                case = dict(query_vector=self.query, layers=("memory",), k=k,
                            fusion=fusion)
                trace = self.trace(self.conn)
                hits = _kbindex.search(self.conn, **case)
                self.assertEqual(trace.scans(), (0, 1, 1))
                self.assertEqual(trace.count(SIZE_SQL), 1)
                self.assertEqual(len(hits), k)
                self.assertEqual(hits[0]["path"], "memory/m0000.md")
                with self.env(KB_LAYER_SHORTLIST=0):
                    trace = self.trace(self.conn)
                    exact = _kbindex.search(self.conn, **case)
                    self.assertEqual(trace.scans(), (1, 0, 0))
                self.assertEqual(hits, exact)

    def test_the_small_layer_next_to_it_is_scanned(self):
        case = dict(query_vector=self.query, layers=("wiki",), k=3, fusion="cos")
        trace = self.trace(self.conn)
        hits = _kbindex.search(self.conn, **case)
        self.assertEqual(trace.scans(), (1, 0, 0))
        self.assertEqual(hits[0]["path"], "wiki/w0000.md")

    def test_each_layer_takes_its_own_pool(self):
        """As the prompt hook asks (wiki k=3 minmax, memory k=3 cos): the wiki
        search scans its layer for a pool of 4096, which holds the whole small
        layer; the memory search takes its pool of 20 from a shortlist of 200."""
        seen = []
        real_knn, real_short = _kbindex._knn, _kbindex._knn_shortlist

        def knn(conn, blob, pool, layer=None):
            seen.append(("scan", pool, layer))
            return real_knn(conn, blob, pool, layer)

        def short(conn, blob, pool, layer, shortlist):
            seen.append(("bits", pool, layer, shortlist))
            return real_short(conn, blob, pool, layer, shortlist)

        with patch.object(_kbindex, "_knn", knn), \
                patch.object(_kbindex, "_knn_shortlist", short):
            wiki = _kbindex.search(self.conn, query_vector=self.query, layers=("wiki",),
                                   k=3, fusion="minmax", query_text="real shape")
            memo = _kbindex.SearchMemo(self.conn)
            memory = _kbindex.search(self.conn, query_vector=self.query,
                                     layers=("memory",), k=3, fusion="cos", memo=memo)
        self.assertEqual(seen, [("scan", 4096, "wiki"), ("bits", 20, "memory", 200)])
        self.assertEqual(wiki[0]["path"], "wiki/w0000.md")
        self.assertEqual(memory[0]["path"], "memory/m0000.md")
        rows = _kbindex._knn(self.conn, _kbindex._serialize(_kbindex.unit(self.query)),
                             4096, "wiki")
        self.assertEqual(len(rows), self.N_WIKI, "the pool of 4096 is the whole layer")

    def test_a_larger_pool_on_the_large_layer_is_scanned(self):
        trace = self.trace(self.conn)
        hits = _kbindex.search(self.conn, query_vector=self.query, layers=("memory",),
                               k=50, fusion="cos")
        self.assertEqual(trace.scans(), (1, 0, 0))
        self.assertEqual(len(hits), 50)


class FallbackTest(IndexCase):
    """A pool the shortlist was not measured for is never served from it."""

    def _scans(self, conn=None, **kwargs) -> tuple:
        conn = self.v3 if conn is None else conn
        trace = self.trace(conn)
        hits = _kbindex.search(conn, query_vector=self.queries[0], **kwargs)
        return trace.scans(), hits

    def test_a_pool_from_the_environment_above_the_shortlist_scans_the_floats(self):
        seen = []
        real = _kbindex._knn

        def knn(conn, blob, pool, layer=None):
            seen.append((pool, layer))
            return real(conn, blob, pool, layer)

        case = dict(layers=("memory",), k=5, fusion="minmax", statuses=None,
                    query_text="alpha golf")
        with self.env(KB_LAYER_POOL=4096), patch.object(_kbindex, "_knn", knn):
            scans, hits = self._scans(**case)
        self.assertEqual(scans, (1, 0, 0))
        self.assertEqual(seen, [(4096, "memory")], "the pool asked, inside the layer")
        with self.env(KB_LAYER_POOL=4096):
            self.assertEqual(hits, _kbindex.search(
                self.v2, query_vector=self.queries[0], **case))

    def test_a_pool_argument_above_a_tenth_of_the_shortlist_scans_the_floats(self):
        """_experience.experience_hits passes pool=4096 because its pool has
        to cover the layer; scripts/dev/rerank-ceiling.py and rank-factors.py
        ask for 50. On a real index the shortlist of 200 returned the exact
        pool of 50 for 61 of 102 questions and the exact pool of 200 for
        none, so none of these is served from it."""
        for pool in (21, 50, 200, 201, 4096):
            with self.subTest(pool=pool):
                case = dict(layers=("memory",), k=5, fusion="cos", pool=pool, statuses=None)
                scans, hits = self._scans(**case)
                self.assertEqual(scans, (1, 0, 0))
                self.assertEqual(hits, _kbindex.search(
                    self.v2, query_vector=self.queries[0], **case))

    def test_more_hits_than_the_shortlist_scans_the_floats(self):
        with self.env(KB_LAYER_SHORTLIST=30):
            scans, hits = self._scans(layers=("memory",), k=31, fusion="cos", statuses=None)
        self.assertEqual(scans, (1, 0, 0))
        self.assertEqual(len(hits), 31, "the pool is never smaller than k")

    def test_a_shortlist_below_the_default_pool_scans_the_floats(self):
        with self.env(KB_LAYER_SHORTLIST=19):
            scans, hits = self._scans(layers=("wiki",), k=3, fusion="minmax")
        self.assertEqual(scans, (1, 0, 0))
        self.assertEqual(hits, _kbindex.search(
            self.v2, query_vector=self.queries[0], layers=("wiki",), k=3, fusion="minmax"))

    def test_a_pool_from_the_environment_above_a_tenth_of_the_shortlist(self):
        case = dict(layers=("memory",), k=5, fusion="cos", statuses=None)
        for pool in (21, 50, 200):
            with self.subTest(pool=pool):
                with self.env(KB_LAYER_POOL=pool):
                    scans, hits = self._scans(**case)
                    self.assertEqual(scans, (1, 0, 0))
                    self.assertEqual(hits, _kbindex.search(
                        self.v2, query_vector=self.queries[0], **case))

    def test_more_hits_than_the_default_pool_scan_the_floats(self):
        """k above 20 makes the pool k, and the shortlist of 200 is no longer
        ten times that."""
        scans, hits = self._scans(layers=("memory",), k=21, fusion="cos", statuses=None)
        self.assertEqual(scans, (1, 0, 0))
        self.assertEqual(len(hits), 21)

    def test_the_shortlist_serves_a_pool_of_a_tenth_of_its_size_and_no_larger(self):
        for env, kwargs, expected in (
                ({}, {}, (0, 1, 1)),                               # 200 for 20
                ({}, {"pool": 20}, (0, 1, 1)),
                ({}, {"pool": 21}, (1, 0, 0)),
                ({"KB_LAYER_SHORTLIST": 199}, {}, (1, 0, 0)),      # 199 for 20
                ({"KB_LAYER_SHORTLIST": 64}, {"pool": 6}, (0, 1, 1)),
                ({"KB_LAYER_SHORTLIST": 64}, {"pool": 7}, (1, 0, 0)),
                ({"KB_LAYER_SHORTLIST": 500, "KB_LAYER_POOL": 50}, {}, (0, 1, 1)),
                ({"KB_LAYER_SHORTLIST": 499, "KB_LAYER_POOL": 50}, {}, (1, 0, 0)),
                ({"KB_LAYER_SHORTLIST": 4096}, {"pool": 409}, (0, 1, 1)),
                ({"KB_LAYER_SHORTLIST": 4096}, {"pool": 410}, (1, 0, 0))):
            with self.subTest(env=env, **kwargs):
                with self.env(**env):
                    scans, _hits = self._scans(layers=("memory",), k=3, fusion="cos",
                                               **kwargs)
                self.assertEqual(scans, expected)


class SwitchTest(IndexCase):
    """KB_LAYER_SHORTLIST: off, another size, or ignored."""

    def test_the_size_read_from_the_environment(self):
        for raw, expected in (("0", 0), ("1", 1), ("50", 50), ("200", 200),
                              ("4096", 4096), ("99999", 4096), (" 64 ", 64),
                              ("", 200), ("off", 200), ("-1", 200), ("2.5", 200)):
            with self.subTest(raw=raw):
                with patch.dict(os.environ, {"KB_LAYER_SHORTLIST": raw}):
                    self.assertEqual(_kbindex.layer_shortlist(), expected)

    def test_zero_turns_the_shortlist_off(self):
        case = dict(query_vector=self.queries[1], layers=("memory",), k=5,
                    fusion="cos", statuses=None)
        with self.env(KB_LAYER_SHORTLIST=0):
            trace = self.trace(self.v3)
            off = _kbindex.search(self.v3, **case)
            self.assertEqual(trace.scans(), (1, 0, 0))
            self.assertEqual(trace.count(LAYER_SQL), 1, "still inside the layer")
        self.assertEqual(off, _kbindex.search(self.v2, **case))

    def test_a_value_that_is_no_size_leaves_the_shortlist_on(self):
        for raw in ("", "off", "-1"):
            with self.subTest(raw=raw):
                with patch.dict(os.environ, {"KB_LAYER_SHORTLIST": raw}):
                    trace = self.trace(self.v3)
                    _kbindex.search(self.v3, query_vector=self.queries[1],
                                    layers=("wiki",), k=3)
                    self.assertEqual(trace.scans(), (0, 1, 1))


class UnchangedTest(IndexCase):
    """Everything that is not a single-layer search on layout 3."""

    def test_several_layers_and_all_layers_do_not_use_the_bits(self):
        for layers in (None, ("wiki", "memory"), ("memory", "wiki", "raw")):
            for fusion in FUSIONS:
                with self.subTest(layers=layers, fusion=fusion):
                    case = dict(query_vector=self.queries[2], layers=layers, k=8,
                                fusion=fusion, query_text="alpha golf", min_cos=0.1)
                    trace = self.trace(self.v3)
                    got = _kbindex.search(self.v3, **case)
                    self.assertEqual(trace.scans(), (1, 0, 0))
                    self.assertEqual(trace.count(LAYER_SQL), 0)
                    self.assertTrue(got)
                    self.assertEqual(got, _kbindex.search(self.v2, **case))
                    self.assertEqual(got, legacy.legacy_search(self.v1, **case))

    def test_a_layout_2_index_is_searched_as_before_also_where_bits_would_fit(self):
        """64 dimensions could carry bits; this table has none, and the search
        must not ask for them."""
        for case in self._cases():
            with self.subTest(**case):
                trace = self.trace(self.v2)
                got = _kbindex.search(self.v2, query_vector=self.queries[3], **case)
                self.assertEqual(trace.scans(), (1, 0, 0))
                self.assertEqual(trace.count(LAYER_SQL), 1)
                layer = case["layers"][0]
                if case["fusion"] == "cos" and not case["query_text"]:
                    nearest = [(c, p) for c, _h, p in
                               _ranked(self.docs, self.queries[3], layer)[:20]]
                    status = {d["path"]: d["status"] for d in self.docs}
                    expected = [p for c, p in nearest
                                if status[p] == "current" and c >= case["min_cos"]]
                    self.assertEqual([h["path"] for h in got], expected[:case["k"]])

    def test_a_layout_1_index_is_searched_as_v0_41_0_searched_it(self):
        for case in self._cases():
            with self.subTest(**case):
                trace = self.trace(self.v1)
                got = _kbindex.search(self.v1, query_vector=self.queries[3], **case)
                self.assertEqual(trace.scans(), (1, 0, 0))
                self.assertEqual(trace.count(LAYER_SQL), 0)
                self.assertEqual(
                    got, legacy.legacy_search(self.v1, query_vector=self.queries[3], **case))

    def test_the_knob_does_nothing_on_an_older_layout(self):
        case = dict(query_vector=self.queries[4], layers=("memory",), k=5, fusion="cos")
        for conn in (self.v1, self.v2):
            plain = _kbindex.search(conn, **case)
            for raw in ("0", "5", "4096"):
                with self.subTest(layout=_kbindex.vec_layout(conn), raw=raw):
                    with self.env(KB_LAYER_SHORTLIST=raw):
                        self.assertEqual(_kbindex.search(conn, **case), plain)


class TieOrderTest(EnvCase):
    """Documents at exactly the same distance: the same vector stored twice.

    sqlite-vec promises no order among those, and the float scan returns them
    in an order of its own. Sorting the shortlist on exact distance cannot
    know that order. So a pool that has a tie in it, or one right at its cut,
    is not taken from the shortlist: the search runs the exact scan of the
    layer and returns that. It costs one float scan, only for such a query."""

    def setUp(self):
        super().setUp()
        rng = random.Random(3)
        base = [[rng.gauss(0.0, 1.0) for _ in range(DIM)] for _ in range(12)]
        self.docs = []
        for n in range(48):
            # Four copies of each of 12 vectors, interleaved.
            self.docs.append({
                "path": f"memory/m{n:02d}.md", "layer": "memory", "status": "current",
                "body": "copy", "vector": base[n % 12], "file_hash": f"m{n}",
                "title": f"m {n}", "created": "2026-06-01"})
        # A layer where only the far end holds copies: twenty distinct
        # vectors near the query, then four copies of one far away.
        self.near = [rng.gauss(0.0, 1.0) for _ in range(DIM)]
        for n in range(20):
            self.docs.append({
                "path": f"wiki/w{n:02d}.md", "layer": "wiki", "status": "current",
                "body": "near", "vector": [v + rng.gauss(0.0, 0.2) for v in self.near],
                "file_hash": f"w{n}", "title": f"w {n}", "created": "2026-06-01"})
        far = [-v for v in self.near]
        for n in range(20, 24):
            self.docs.append({
                "path": f"wiki/w{n:02d}.md", "layer": "wiki", "status": "current",
                "body": "far", "vector": far, "file_hash": f"w{n}",
                "title": f"w {n}", "created": "2026-06-01"})
        self.conn = _index(3, self.docs)
        self.addCleanup(self.conn.close)
        self.queries = [[v + rng.gauss(0.0, 0.3) for v in base[i]] for i in (0, 5, 11)]

    def test_a_pool_with_copies_in_it_is_the_exact_search(self):
        for query in self.queries:
            # 6 and 10 cut a group of four copies in two; 4 and 20 hold whole
            # groups.
            for pool in (4, 6, 10, 20):
                with self.subTest(pool=pool):
                    case = dict(query_vector=query, layers=("memory",), k=pool,
                                fusion="cos", pool=pool)
                    trace = self.trace(self.conn)
                    got = _kbindex.search(self.conn, **case)
                    self.assertEqual(trace.scans(), (1, 1, 1),
                                     "shortlist, a tie seen, the exact scan")
                    with self.env(KB_LAYER_SHORTLIST=0):
                        exact = _kbindex.search(self.conn, **case)
                    self.assertEqual(got, exact)
                    self.assertEqual(len({h["cos"] for h in got[:4]}), 1,
                                     "vacuous: the first four are not copies")

    def test_copies_beyond_the_pool_cost_nothing(self):
        """The wiki layer of this fixture: 20 distinct vectors near the query
        and four copies far away. A pool that stops before the copies has no
        tie to settle and stays on the shortlist."""
        for pool in (5, 19):
            with self.subTest(pool=pool):
                case = dict(query_vector=self.near, layers=("wiki",), k=pool,
                            fusion="cos", pool=pool)
                trace = self.trace(self.conn)
                got = _kbindex.search(self.conn, **case)
                self.assertEqual(trace.scans(), (0, 1, 1))
                with self.env(KB_LAYER_SHORTLIST=0):
                    self.assertEqual(got, _kbindex.search(self.conn, **case))
        # 20: the pool ends on the last distinct vector and the next one is a
        # copy of the one after it, not of the last in the pool. Still no tie.
        trace = self.trace(self.conn)
        _kbindex.search(self.conn, query_vector=self.near, layers=("wiki",), k=20,
                        fusion="cos", pool=20)
        self.assertEqual(trace.scans(), (0, 1, 1))
        # 21 takes one of the four copies: a tie at the cut. (A pool of 21
        # is served from a shortlist of 210, not from the default 200.)
        trace = self.trace(self.conn)
        with self.env(KB_LAYER_SHORTLIST=210):
            got = _kbindex.search(self.conn, query_vector=self.near, layers=("wiki",),
                                  k=21, fusion="cos", pool=21)
        self.assertEqual(trace.scans(), (1, 1, 1))
        with self.env(KB_LAYER_SHORTLIST=0):
            self.assertEqual(got, _kbindex.search(
                self.conn, query_vector=self.near, layers=("wiki",), k=21,
                fusion="cos", pool=21))


class MemoTest(IndexCase):
    """SearchMemo keeps the shortlisted rows as it keeps the scanned ones."""

    def test_a_memo_returns_the_same_rows_and_reads_nothing_twice(self):
        for fusion in FUSIONS:
            with self.subTest(fusion=fusion):
                case = dict(query_vector=self.queries[0], k=3, fusion=fusion,
                            query_text="alpha golf")
                plain = [_kbindex.search(self.v3, layers=(layer,), **case)
                         for layer in ("wiki", "memory")]
                memo = _kbindex.SearchMemo(self.v3)
                trace = self.trace(self.v3)
                shared = [_kbindex.search(self.v3, layers=(layer,), memo=memo, **case)
                          for layer in ("wiki", "memory")]
                self.assertEqual(shared, plain)
                self.assertEqual(trace.scans(), (0, 2, 2), "one shortlist per layer")
                self.assertEqual(trace.count(SIZE_SQL), 2, "the size of each layer, once")
                trace.clear()
                again = [_kbindex.search(self.v3, layers=(layer,), memo=memo, **case)
                         for layer in ("wiki", "memory")]
                self.assertEqual(again, plain)
                self.assertEqual(trace.scans(), (0, 0, 0))
                self.assertEqual(trace.count(SIZE_SQL), 0)

    def test_a_memo_never_answers_for_another_shortlist_or_pool(self):
        case = dict(query_vector=self.queries[0], layers=("memory",), k=3, fusion="cos")
        memo = _kbindex.SearchMemo(self.v3)
        trace = self.trace(self.v3)
        _kbindex.search(self.v3, memo=memo, **case)
        self.assertEqual(trace.scans(), (0, 1, 1))
        trace.clear()
        with self.env(KB_LAYER_SHORTLIST=400):
            _kbindex.search(self.v3, memo=memo, **case)
        self.assertEqual(trace.scans(), (0, 1, 1), "another shortlist: asked again")
        trace.clear()
        with self.env(KB_LAYER_SHORTLIST=0):
            _kbindex.search(self.v3, memo=memo, **case)
        self.assertEqual(trace.scans(), (1, 0, 0), "off: the float scan, not memo rows")
        trace.clear()
        _kbindex.search(self.v3, memo=memo, pool=10, **case)
        self.assertEqual(trace.scans(), (0, 1, 1), "another pool: asked again")


class HotPathTest(unittest.TestCase):
    """The prompt hook imports _kbindex: it stays stdlib plus the extension."""

    def test_the_module_imports_neither_numpy_nor_the_sqlite_vec_package_to_search(self):
        import subprocess
        code = (
            "import sys\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "import _kbindex\n"
            "# The mechanism, on a small fixture: the conditions lifted.\n"
            "_kbindex.SHORTLIST_MIN_DIM = 8\n"
            "_kbindex.SHORTLIST_MIN_LAYER = 0\n"
            "conn = _kbindex.connect(':memory:')\n"
            "_kbindex.ensure_schema(conn, dim=8, embed_id='t')\n"
            "for n in range(30):\n"
            "    _kbindex.upsert(conn, path=f'm{n}.md', layer='memory', status='current',\n"
            "                    body='x', vector=[1.0, n - 15.0, 0.5, -n, 2.0, 1.0, -1.0, n * 0.1],\n"
            "                    file_hash=str(n))\n"
            "trace = []\n"
            "conn.set_trace_callback(trace.append)\n"
            "hits = _kbindex.search(conn, query_vector=[1.0] * 8, layers=('memory',), k=3)\n"
            "print(_kbindex.vec_layout(conn), len(hits),\n"
            "      sum('embedding_bit MATCH' in s for s in trace),\n"
            "      'numpy' in sys.modules, 'sqlite_vec' in sys.modules)\n"
        )
        done = subprocess.run([sys.executable, "-c", code], capture_output=True,
                              text=True, timeout=60)
        self.assertEqual(done.stdout.split(), ["3", "3", "1", "False", "False"], done.stderr)


if __name__ == "__main__":
    unittest.main()
