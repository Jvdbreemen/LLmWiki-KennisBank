"""A bit vector next to every float vector: layout 3, and the way there.

Layout 2 stores the vectors per layer. Layout 3 is the same table with a
second vector column, `embedding_bit bit[N]`: the sign of every dimension, one
bit each, derived in SQL from the float vector (`vec_quantize_binary`). A
single-layer search uses it as a shortlist (tests/test_bit_shortlist.py); the
float vectors stay, for the exact distances and for every other reader.

What these tests hold:

  - a new index is layout 3 and says so; a dimension that is no multiple of 8
    cannot be quantised and keeps layout 2, with the table of commit 95fbfd4;
  - float and bits are written, replaced, moved and removed together;
  - an index made by older code keeps its table and stays readable and
    writable by the new code;
  - older code CANNOT write into a layout 3 index: its insert is refused, and
    nothing of the refused document stays behind;
  - `migrate_vec_layout` turns layout 1 and layout 2 into layout 3 without an
    embed backend, all or nothing, and leaves no float changed;
  - the other readers of the vector table still read a layout 3 index.

The builder (build-kb-index.py) is tested in tests/test_vec_layout.py.

Real sqlite-vec, fake 8-dimensional vectors, no embedding model.
"""
from __future__ import annotations

import os
import random
import shutil
import sqlite3
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import _kbindex  # noqa: E402
from tests import _legacy_index as legacy  # noqa: E402

try:
    import numpy  # noqa: F401
    HAVE_NUMPY = True
except Exception:  # numpy is optional for the product
    HAVE_NUMPY = False

try:
    import sqlite_vec  # noqa: F401
    HAVE_VEC_PACKAGE = True
except Exception:
    HAVE_VEC_PACKAGE = False

DIM = 8
EMBED_ID = "ollama:test"
FLOAT_KNN_LAYER = ("SELECT doc_id FROM vec_docs WHERE embedding MATCH ? AND layer = ? "
                   "ORDER BY distance LIMIT ?")
BIT_KNN_LAYER = ("SELECT doc_id FROM vec_docs WHERE embedding_bit MATCH "
                 "vec_quantize_binary(?) AND layer = ? ORDER BY distance LIMIT ?")
INSERT_3 = "INSERT INTO vec_docs(doc_id, layer, embedding, embedding_bit)"


def _vector(n: int) -> list:
    """A direction of its own per n, with both signs in it."""
    rng = random.Random(1000 + n)
    return [rng.gauss(0.0, 1.0) for _ in range(DIM)]


def _blob(vector) -> bytes:
    return _kbindex._serialize(_kbindex.unit(vector))


def _sign_bits(vector) -> bytes:
    """One bit per dimension, set where the value is above zero, the first
    dimension in the lowest bit: what vec_quantize_binary stores. Written out
    here so the test does not ask sqlite-vec what sqlite-vec did."""
    values = _kbindex.unit(vector)
    return bytes(sum(1 << j for j in range(8) if values[i * 8 + j] > 0)
                 for i in range(len(values) // 8))


def _docs(n_wiki: int = 5, n_memory: int = 9) -> list:
    """(path, layer, status, body, vector, hash, title, created, sources)."""
    out = []
    for n in range(n_wiki):
        out.append((f"02-wiki/w{n}.md", "wiki", "current", f"wiki body {n} alpha",
                    _vector(n), f"wh{n}", f"Wiki {n}", f"2026-01-{n + 1:02d}",
                    (f"src-w{n}",)))
    for n in range(n_memory):
        status = "superseded" if n == 3 else "current"
        out.append((f"09-memory/m{n}.md", "memory", status, f"memory body {n} beta",
                    _vector(100 + n), f"mh{n}", f"Memory {n}", f"2026-02-{n + 1:02d}",
                    (f"session-{n % 2}", "shared")))
    return out


def _fill(conn, upsert, docs=None) -> None:
    for path, layer, status, body, vector, fhash, title, created, sources in docs or _docs():
        upsert(conn, path=path, layer=layer, status=status, body=body,
               vector=vector, file_hash=fhash, title=title, created=created,
               sources=sources)


def _snapshot(conn) -> dict:
    """Everything a migration must not change (on any layout)."""
    docs = conn.execute(
        "SELECT doc_id, path, layer, status, hash, title, created FROM docs "
        "ORDER BY doc_id").fetchall()
    vectors = {}
    for (doc_id,) in conn.execute("SELECT doc_id FROM docs ORDER BY doc_id").fetchall():
        row = conn.execute(
            "SELECT embedding FROM vec_docs WHERE doc_id = ?", (doc_id,)).fetchone()
        vectors[doc_id] = bytes(row[0]) if row else None
    return {
        "docs": docs,
        "vectors": vectors,
        "vector_rows": conn.execute("SELECT count(*) FROM vec_docs").fetchone()[0],
        "fts": conn.execute("SELECT rowid, body FROM fts_docs ORDER BY rowid").fetchall(),
        "sources": conn.execute(
            "SELECT doc_id, source FROM doc_sources ORDER BY doc_id, source").fetchall(),
        "meta": conn.execute(
            "SELECT key, value FROM meta WHERE key != 'schema_version' "
            "ORDER BY key").fetchall(),
    }


def _stored(conn) -> dict:
    """{doc_id: (layer, float blob, bit blob)} of a layout 3 table."""
    return {doc_id: (layer, bytes(blob), bytes(bits)) for doc_id, layer, blob, bits in
            conn.execute("SELECT doc_id, layer, embedding, embedding_bit FROM vec_docs")}


def _layer_ids(conn, layer: str, statement: str = BIT_KNN_LAYER) -> set:
    """doc ids a layer-constrained KNN can reach, by bits or by floats."""
    return {r[0] for r in conn.execute(statement, (_blob(_vector(0)), layer, 4096))}


class BitsCase(unittest.TestCase):
    def assertBitsFollowTheFloats(self, conn, expected_rows=None):
        """Every stored bit vector is the sign pattern of its float vector,
        and every vector sits under the layer of its document."""
        stored = _stored(conn)
        if expected_rows is not None:
            self.assertEqual(len(stored), expected_rows)
        self.assertTrue(stored, "vacuous: no vector stored")
        layers = dict(conn.execute("SELECT doc_id, layer FROM docs"))
        for doc_id, (layer, blob, bits) in stored.items():
            floats = list(struct.unpack(f"{DIM}f", blob))
            self.assertEqual(bits, _sign_bits(floats), f"doc {doc_id}")
            self.assertEqual(layer, layers[doc_id], f"doc {doc_id}")
        agree = conn.execute(
            "SELECT count(*) FROM vec_docs "
            "WHERE embedding_bit = vec_quantize_binary(embedding)").fetchone()[0]
        self.assertEqual(agree, len(stored))


class LayoutSchemaTest(BitsCase):
    """ensure_schema, vec_layout and upsert on layout 3."""

    def setUp(self):
        self.conn = _kbindex.connect(":memory:")

    def tearDown(self):
        self.conn.close()

    def test_a_new_index_has_a_bit_column_and_says_so(self):
        _kbindex.ensure_schema(self.conn, dim=DIM, embed_id=EMBED_ID)
        self.assertEqual(_kbindex.SCHEMA_VERSION, 3)
        self.assertEqual(_kbindex.layout_for(DIM), 3)
        self.assertEqual(_kbindex.vec_layout(self.conn), 3)
        self.assertEqual(_kbindex.wanted_layout(self.conn), 3)
        sql = legacy.vec_docs_sql(self.conn)
        self.assertIn("layer TEXT PARTITION KEY", sql)
        self.assertIn(f"embedding float[{DIM}]", sql)
        self.assertIn(f"embedding_bit bit[{DIM}]", sql)
        self.assertIn(f"chunk_size={_kbindex.VEC_CHUNK_SIZE}", sql)
        self.assertLess(sql.index("embedding float["), sql.index("embedding_bit bit["),
                        "the float column must stay the first vector column")
        self.assertEqual(_kbindex.meta_get(self.conn, "schema_version"), "3")

    def test_a_dimension_that_is_no_multiple_of_8_keeps_layout_2(self):
        """vec_quantize_binary refuses such a vector, so there is nothing to
        store in a bit column. The table is then the one of commit 95fbfd4."""
        for dim in (4, 6, 12):
            with self.subTest(dim=dim):
                conn = _kbindex.connect(":memory:")
                frozen = _kbindex.connect(":memory:")
                try:
                    self.assertEqual(_kbindex.layout_for(dim), 2)
                    _kbindex.ensure_schema(conn, dim=dim, embed_id=EMBED_ID)
                    legacy.ensure_v2_schema(frozen, dim, EMBED_ID)
                    self.assertEqual(legacy.vec_docs_sql(conn), legacy.vec_docs_sql(frozen))
                    self.assertEqual(_kbindex.vec_layout(conn), 2)
                    self.assertEqual(_kbindex.wanted_layout(conn), 2)
                    self.assertEqual(_kbindex.meta_get(conn, "schema_version"), "2")
                    self.assertIsNone(_kbindex.migrate_vec_layout(conn))
                    doc_id = _kbindex.upsert(
                        conn, path="a.md", layer="wiki", status="current", body="a",
                        vector=[1.0] * dim, file_hash="a")
                    self.assertEqual(
                        conn.execute("SELECT layer FROM vec_docs WHERE doc_id = ?",
                                     (doc_id,)).fetchone()[0], "wiki")
                finally:
                    conn.close()
                    frozen.close()

    def test_the_layout_is_read_from_the_table_not_from_the_stamp(self):
        _kbindex.ensure_schema(self.conn, dim=DIM, embed_id=EMBED_ID)
        _kbindex.meta_set(self.conn, "schema_version", "1")
        self.assertEqual(_kbindex.vec_layout(self.conn), 3)

    def test_a_file_without_the_table_has_no_layout_and_wants_none(self):
        self.assertEqual(_kbindex.vec_layout(self.conn), 0)
        self.assertEqual(_kbindex.wanted_layout(self.conn), 0)

    def test_an_older_table_is_kept_and_the_stamp_says_which(self):
        for layout in (1, 2):
            with self.subTest(layout=layout):
                conn = _kbindex.connect(":memory:")
                try:
                    legacy.make_index(conn, layout, DIM, EMBED_ID)
                    before = legacy.vec_docs_sql(conn)
                    _kbindex.ensure_schema(conn, dim=DIM, embed_id=EMBED_ID)
                    self.assertEqual(legacy.vec_docs_sql(conn), before)
                    self.assertEqual(_kbindex.vec_layout(conn), layout)
                    self.assertEqual(_kbindex.wanted_layout(conn), 3)
                    self.assertEqual(_kbindex.meta_get(conn, "schema_version"), str(layout))
                finally:
                    conn.close()

    def test_upsert_stores_the_float_and_its_bits_under_the_layer(self):
        _kbindex.ensure_schema(self.conn, dim=DIM, embed_id=EMBED_ID)
        _fill(self.conn, _kbindex.upsert)
        self.assertBitsFollowTheFloats(self.conn, expected_rows=14)
        truth = {path: _blob(vector) for path, _l, _s, _b, vector, *_rest in _docs()}
        for doc_id, path in self.conn.execute("SELECT doc_id, path FROM docs"):
            self.assertEqual(_stored(self.conn)[doc_id][1], truth[path])
        by_layer = {}
        for doc_id, layer in self.conn.execute("SELECT doc_id, layer FROM docs"):
            by_layer.setdefault(layer, set()).add(doc_id)
        for layer in ("wiki", "memory"):
            self.assertEqual(_layer_ids(self.conn, layer), by_layer[layer])
            self.assertEqual(_layer_ids(self.conn, layer, FLOAT_KNN_LAYER), by_layer[layer])
        self.assertGreater(len({bits for _l, _f, bits in _stored(self.conn).values()}), 4,
                           "vacuous: the fixture has next to no different bit patterns")

    def test_a_rewritten_doc_gets_the_bits_of_its_new_vector(self):
        _kbindex.ensure_schema(self.conn, dim=DIM, embed_id=EMBED_ID)
        _fill(self.conn, _kbindex.upsert)
        new = [-x for x in _vector(1)]
        doc_id = _kbindex.upsert(self.conn, path="02-wiki/w1.md", layer="wiki",
                                 status="current", body="again", vector=new,
                                 file_hash="again")
        layer, blob, bits = _stored(self.conn)[doc_id]
        self.assertEqual((layer, blob, bits), ("wiki", _blob(new), _sign_bits(new)))
        self.assertNotEqual(bits, _sign_bits(_vector(1)))
        self.assertBitsFollowTheFloats(self.conn, expected_rows=14)

    def test_a_doc_that_changes_layer_takes_both_vectors_along(self):
        _kbindex.ensure_schema(self.conn, dim=DIM, embed_id=EMBED_ID)
        _fill(self.conn, _kbindex.upsert)
        doc_id = _kbindex.upsert(self.conn, path="02-wiki/w0.md", layer="memory",
                                 status="current", body="moved", vector=_vector(0),
                                 file_hash="x")
        for statement in (BIT_KNN_LAYER, FLOAT_KNN_LAYER):
            self.assertNotIn(doc_id, _layer_ids(self.conn, "wiki", statement))
            self.assertIn(doc_id, _layer_ids(self.conn, "memory", statement))
        self.assertBitsFollowTheFloats(self.conn, expected_rows=14)

    def test_prune_removes_the_float_and_the_bits(self):
        _kbindex.ensure_schema(self.conn, dim=DIM, embed_id=EMBED_ID)
        _fill(self.conn, _kbindex.upsert)
        gone = self.conn.execute(
            "SELECT doc_id FROM docs WHERE path = '09-memory/m2.md'").fetchone()[0]
        keep = {d[0] for d in _docs() if d[0] != "09-memory/m2.md"}
        self.assertEqual(_kbindex.prune(self.conn, keep), 1)
        self.assertNotIn(gone, _layer_ids(self.conn, "memory"))
        self.assertNotIn(gone, _layer_ids(self.conn, "memory", FLOAT_KNN_LAYER))
        self.assertBitsFollowTheFloats(self.conn, expected_rows=13)

    def test_upsert_on_an_older_table_writes_what_the_older_code_wrote(self):
        for layout in (1, 2):
            with self.subTest(layout=layout):
                live = _kbindex.connect(":memory:")
                reference = _kbindex.connect(":memory:")
                try:
                    legacy.make_index(live, layout, DIM, EMBED_ID)
                    frozen_upsert = legacy.make_index(reference, layout, DIM, EMBED_ID)
                    for conn, upsert in ((live, _kbindex.upsert), (reference, frozen_upsert)):
                        _fill(conn, upsert)
                        upsert(conn, path="02-wiki/w1.md", layer="wiki", status="current",
                               body="again", vector=_vector(41), file_hash="again")
                    self.assertEqual(_snapshot(live), _snapshot(reference))
                    self.assertEqual(_kbindex.vec_layout(live), layout)
                    if layout == 2:
                        self.assertEqual(
                            live.execute("SELECT doc_id, layer FROM vec_docs").fetchall(),
                            reference.execute("SELECT doc_id, layer FROM vec_docs").fetchall())
                finally:
                    live.close()
                    reference.close()

    def test_the_float_column_keeps_the_first_chunk_table(self):
        """scripts/_corpus.py reads vec_docs_vector_chunks00 as float32. The
        bit column must not take that place."""
        _kbindex.ensure_schema(self.conn, dim=DIM, embed_id=EMBED_ID)
        _fill(self.conn, _kbindex.upsert)
        size = _kbindex.VEC_CHUNK_SIZE
        floats = self.conn.execute(
            "SELECT DISTINCT length(vectors) FROM vec_docs_vector_chunks00").fetchall()
        bits = self.conn.execute(
            "SELECT DISTINCT length(vectors) FROM vec_docs_vector_chunks01").fetchall()
        self.assertEqual(floats, [(size * DIM * 4,)])
        self.assertEqual(bits, [(size * DIM // 8,)])
        self.assertEqual(
            self.conn.execute("SELECT DISTINCT size FROM vec_docs_chunks").fetchall(),
            [(size,)])


class OldWriterTest(BitsCase):
    """Older code writing into a layout 3 index.

    The upsert of v0.41.0 and the one of commit 95fbfd4 name no bit vector.
    sqlite-vec refuses such an insert (a vector column cannot be left out), so
    older code cannot leave a document without bits, or with the bits of an
    earlier version. Its refused statement comes after the delete of the old
    rows, in a transaction that it never commits: when the connection closes,
    the document is as it was."""

    WRITERS = (("v0.41.0", legacy.legacy_upsert), ("95fbfd4", legacy.v2_upsert))

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-bits-old-writer-"))
        self.db = self.tmp / "kb-index.db"
        conn = _kbindex.connect(self.db)
        _kbindex.ensure_schema(conn, dim=DIM, embed_id=EMBED_ID)
        _kbindex.set_unit_norm(conn, True)
        _fill(conn, _kbindex.upsert)
        conn.commit()
        self.before = _snapshot(conn)
        self.stored = _stored(conn)
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _state(self):
        conn = _kbindex.connect(self.db)
        try:
            return _snapshot(conn), _stored(conn), _kbindex.misfiled_vectors(conn)
        finally:
            conn.close()

    def test_its_insert_is_refused_and_nothing_stays_behind(self):
        for name, upsert in self.WRITERS:
            for path in ("09-memory/m2.md", "02-wiki/brand-new.md"):
                with self.subTest(writer=name, path=path):
                    conn = _kbindex.connect(self.db)
                    try:
                        with self.assertRaises(sqlite3.OperationalError) as raised:
                            upsert(conn, path=path, layer="memory", status="current",
                                   body="written by older code", vector=_vector(70),
                                   file_hash="older")
                        self.assertIn("embedding_bit", str(raised.exception))
                    finally:
                        conn.close()
                    self.assertEqual(self._state(), (self.before, self.stored, []))

    def test_the_next_run_of_the_new_code_indexes_the_document(self):
        conn = _kbindex.connect(self.db)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                legacy.v2_upsert(conn, path="02-wiki/brand-new.md", layer="wiki",
                                 status="current", body="b", vector=_vector(70),
                                 file_hash="older")
        finally:
            conn.close()
        conn = _kbindex.connect(self.db)
        try:
            self.assertIsNone(_kbindex.indexed_hash(conn, "02-wiki/brand-new.md"),
                              "no hash left behind: the builder will not skip the document")
            doc_id = _kbindex.upsert(conn, path="02-wiki/brand-new.md", layer="wiki",
                                     status="current", body="b", vector=_vector(70),
                                     file_hash="new")
            self.assertIn(doc_id, _layer_ids(conn, "wiki"))
            self.assertBitsFollowTheFloats(conn, expected_rows=15)
        finally:
            conn.close()

    def test_older_code_still_reads_and_still_deletes(self):
        conn = _kbindex.connect(self.db)
        try:
            # The search of v0.41.0, statement for statement.
            query = _vector(3)
            found = legacy.legacy_search(conn, query_vector=query, k=3, fusion="cos",
                                         statuses=None)
            self.assertEqual(found[0]["path"], "02-wiki/w3.md")
            self.assertAlmostEqual(found[0]["cos"], 1.0, places=5)
            # Its ensure_schema keeps the table; its stamp is then wrong, and
            # nothing reads the stamp to decide anything.
            legacy.ensure_v2_schema(conn, DIM, EMBED_ID)
            self.assertEqual(_kbindex.meta_get(conn, "schema_version"), "2")
            self.assertEqual(_kbindex.vec_layout(conn), 3)
            _kbindex.ensure_schema(conn, dim=DIM, embed_id=EMBED_ID)
            self.assertEqual(_kbindex.meta_get(conn, "schema_version"), "3")
            # Its delete names the table and the id only: both vectors go.
            doc_id = found[0]["doc_id"]
            conn.execute("DELETE FROM vec_docs WHERE doc_id=?", (doc_id,))
            conn.commit()
            self.assertNotIn(doc_id, _stored(conn))
            self.assertNotIn(doc_id, _layer_ids(conn, "wiki"))
        finally:
            conn.close()


class _MigrationCase(BitsCase):
    """migrate_vec_layout from one older layout to layout 3, all or nothing."""

    SOURCE = 0

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-bits-migrate-"))
        self.db = self.tmp / "kb-index.db"
        self.conn = _kbindex.connect(self.db)
        self.old_upsert = legacy.make_index(self.conn, self.SOURCE, DIM, EMBED_ID)
        _kbindex.set_unit_norm(self.conn, True)
        _fill(self.conn, self.old_upsert)
        # A history, as a real index has one: a rewritten doc leaves a dead
        # slot behind in its chunk, a pruned doc another.
        self.old_upsert(self.conn, path="09-memory/m1.md", layer="memory",
                        status="current", body="memory body 1 rewritten",
                        vector=_vector(77), file_hash="mh1b", title="Memory 1b",
                        created="2026-03-01", sources=("session-9",))
        _kbindex.prune(self.conn, {d[0] for d in _docs() if d[0] != "02-wiki/w4.md"})
        _kbindex.meta_set(self.conn, "fts_body_cap", "200000")
        self.before = _snapshot(self.conn)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _insert_orphan(self, doc_id: int) -> None:
        if self.SOURCE == 1:
            self.conn.execute("INSERT INTO vec_docs(doc_id, embedding) VALUES (?, ?)",
                              (doc_id, _blob(_vector(3))))
        else:
            self.conn.execute(
                "INSERT INTO vec_docs(doc_id, layer, embedding) VALUES (?, ?, ?)",
                (doc_id, "wiki", _blob(_vector(3))))
        self.conn.commit()

    def test_the_fixture_is_an_older_index_with_a_history(self):
        self.assertEqual(_kbindex.vec_layout(self.conn), self.SOURCE)
        self.assertEqual(_kbindex.wanted_layout(self.conn), 3)
        self.assertEqual(len(self.before["docs"]), 13)
        self.assertEqual(self.before["vector_rows"], 13)
        self.assertTrue(all(v is not None for v in self.before["vectors"].values()))

    def test_every_doc_and_every_vector_survives_and_gets_its_bits(self):
        report = _kbindex.migrate_vec_layout(self.conn)
        self.assertEqual(_kbindex.vec_layout(self.conn), 3)
        self.assertEqual(_kbindex.meta_get(self.conn, "schema_version"), "3")
        self.assertEqual(_snapshot(self.conn), self.before)
        self.assertEqual((report["from_layout"], report["layout"]), (self.SOURCE, 3))
        self.assertEqual(report["vectors"], 13)
        self.assertEqual(report["orphans"], 0)
        self.assertEqual(report["layers"], {"memory": 9, "wiki": 4})
        self.assertBitsFollowTheFloats(self.conn, expected_rows=13)
        ids = {layer: {d[0] for d in self.before["docs"] if d[2] == layer}
               for layer in ("wiki", "memory")}
        for layer in ("wiki", "memory"):
            self.assertEqual(_layer_ids(self.conn, layer), ids[layer])
            self.assertEqual(_layer_ids(self.conn, layer, FLOAT_KNN_LAYER), ids[layer])
        self.assertFalse(self.conn.in_transaction)

    def test_a_second_run_does_nothing(self):
        self.assertIsNotNone(_kbindex.migrate_vec_layout(self.conn))
        once = (_snapshot(self.conn), _stored(self.conn))
        self.assertIsNone(_kbindex.migrate_vec_layout(self.conn))
        self.assertEqual((_snapshot(self.conn), _stored(self.conn)), once)
        self.assertEqual(once[0], self.before)

    def test_the_result_survives_a_reopen(self):
        _kbindex.migrate_vec_layout(self.conn)
        self.conn.close()
        self.conn = _kbindex.connect(self.db)
        self.assertEqual(_kbindex.vec_layout(self.conn), 3)
        self.assertEqual(_snapshot(self.conn), self.before)
        self.assertBitsFollowTheFloats(self.conn, expected_rows=13)
        self.assertEqual(
            self.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_writes_after_the_migration_carry_their_bits(self):
        _kbindex.migrate_vec_layout(self.conn)
        doc_id = _kbindex.upsert(self.conn, path="02-wiki/new.md", layer="wiki",
                                 status="current", body="new", vector=_vector(5),
                                 file_hash="n")
        self.assertIn(doc_id, _layer_ids(self.conn, "wiki"))
        self.assertNotIn(doc_id, _layer_ids(self.conn, "memory"))
        self.assertBitsFollowTheFloats(self.conn, expected_rows=14)

    def test_a_failure_halfway_leaves_the_old_index_as_it_was_and_usable(self):
        """The old table is dropped inside the transaction. Whatever goes
        wrong after that point, the index a reader finds must be the old one,
        whole: same table, same vectors, still searchable."""
        written = []

        class Stop:
            def __init__(self, total):
                self.total = total

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def step(self, n=1):
                written.append(n)
                if len(written) == 5:
                    raise RuntimeError("killed halfway")

        with self.assertRaises(RuntimeError):
            _kbindex.migrate_vec_layout(self.conn, progress=Stop)
        self.assertEqual(len(written), 5, "the failure must fall after the drop")
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(_kbindex.vec_layout(self.conn), self.SOURCE)
        self.assertEqual(_snapshot(self.conn), self.before)
        hits = _kbindex.search(self.conn, query_vector=_vector(102), k=3,
                               layers=("memory",), fusion="cos", statuses=None)
        self.assertEqual(hits[0]["path"], "09-memory/m2.md")
        # ... and the next run finishes the job.
        self.assertIsNotNone(_kbindex.migrate_vec_layout(self.conn))
        self.assertEqual(_snapshot(self.conn), self.before)
        self.assertBitsFollowTheFloats(self.conn, expected_rows=13)

    def test_a_killed_process_leaves_the_old_index(self):
        """Not an exception but the end of the process: the connection goes
        away with the transaction open. Another connection then finds the old
        index, and can migrate it."""
        class Die(BaseException):
            pass

        written = []

        class Stop:
            def __init__(self, total):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def step(self, n=1):
                written.append(n)
                if len(written) == 7:
                    raise Die()

        real_rollback = []

        class NoRollback(sqlite3.Connection):
            def rollback(self):
                real_rollback.append(1)  # a killed process rolls nothing back

        self.conn.close()
        dying = sqlite3.connect(str(self.db), factory=NoRollback)
        dying.enable_load_extension(True)
        dying.load_extension(_kbindex.vec0_extension())
        dying.enable_load_extension(False)
        with self.assertRaises(Die):
            _kbindex.migrate_vec_layout(dying, progress=Stop)
        self.assertTrue(dying.in_transaction, "premise: the transaction was left open")
        other = _kbindex.connect(self.db)
        try:
            other.execute("PRAGMA busy_timeout=50")
            self.assertEqual(_kbindex.vec_layout(other), self.SOURCE)
            self.assertEqual(_snapshot(other), self.before)
            sqlite3.Connection.rollback(dying)
            dying.close()
            self.assertIsNotNone(_kbindex.migrate_vec_layout(other))
            self.assertEqual(_snapshot(other), self.before)
            self.assertBitsFollowTheFloats(other, expected_rows=13)
        finally:
            other.close()
        self.conn = _kbindex.connect(self.db)

    def _tampering(self, change):
        class Tampering(sqlite3.Connection):
            def execute(self, sql, *args):
                if sql.startswith(INSERT_3):
                    args = (change(*args[0]),)
                return super().execute(sql, *args)

        self.conn.close()
        self.conn = sqlite3.connect(str(self.db), factory=Tampering)
        self.conn.enable_load_extension(True)
        self.conn.load_extension(_kbindex.vec0_extension())
        self.conn.enable_load_extension(False)

    def test_a_float_that_reads_back_differently_stops_the_migration(self):
        self._tampering(lambda doc_id, layer, blob, source:
                        (doc_id, layer, blob[4:] + blob[:4], source))
        with self.assertRaises(_kbindex.IndexUnavailable) as raised:
            _kbindex.migrate_vec_layout(self.conn)
        self.assertEqual(raised.exception.code, "migration_failed")
        self.assertEqual(_kbindex.vec_layout(self.conn), self.SOURCE)
        self.assertEqual(_snapshot(self.conn), self.before)

    def test_bits_that_do_not_belong_to_the_float_stop_the_migration(self):
        """The float is copied right and the bits are derived from another
        vector: every float check passes, and the shortlist would look in the
        wrong place for this document."""
        self._tampering(lambda doc_id, layer, blob, source:
                        (doc_id, layer, blob, _blob([-x for x in _vector(doc_id)])))
        with self.assertRaises(_kbindex.IndexUnavailable) as raised:
            _kbindex.migrate_vec_layout(self.conn)
        self.assertEqual(raised.exception.code, "migration_failed")
        self.assertIn("bit", raised.exception.message)
        self.assertEqual(_kbindex.vec_layout(self.conn), self.SOURCE)
        self.assertEqual(_snapshot(self.conn), self.before)

    def test_the_page_cache_is_put_back(self):
        before = self.conn.execute("PRAGMA cache_size").fetchone()[0]
        _kbindex.migrate_vec_layout(self.conn)
        self.assertEqual(self.conn.execute("PRAGMA cache_size").fetchone()[0], before)
        self.assertNotEqual(before, -_kbindex.MIGRATE_CACHE_KIB)

    def test_the_vectors_are_written_with_the_large_page_cache(self):
        """The large cache is the difference between seconds and minutes on a
        real index (MIGRATE_CACHE_KIB), and the index worker stops a job after
        300 s. Putting the old size back proves nothing when it was never
        raised: this reads the size while the vectors are being written."""
        conn = self.conn
        seen = []

        class Watch:
            def __init__(self, total):
                self.total = total

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def step(self, n=1):
                seen.append(conn.execute("PRAGMA cache_size").fetchone()[0])

        _kbindex.migrate_vec_layout(conn, progress=Watch)
        self.assertEqual(len(seen), 13, "one step per vector written")
        self.assertEqual(set(seen), {-_kbindex.MIGRATE_CACHE_KIB})

    def test_another_writer_makes_it_fail_before_anything_is_touched(self):
        """The write lock is asked first. Without it the copy out of the old
        table would run for as long as it takes and only the DROP would find
        the other writer."""
        self.conn.execute("PRAGMA busy_timeout=50")
        writer = _kbindex.connect(self.db)
        ran: list = []
        try:
            writer.execute("BEGIN IMMEDIATE")
            self.conn.set_trace_callback(ran.append)
            with self.assertRaises(sqlite3.OperationalError):
                _kbindex.migrate_vec_layout(self.conn)
            self.conn.set_trace_callback(None)
            writer.rollback()
        finally:
            writer.close()
        self.assertTrue(any("BEGIN IMMEDIATE" in s for s in ran), "premise: it asked")
        self.assertEqual(
            [s for s in ran if "kb_vec_migrate" in s or "DROP" in s or "INSERT" in s], [],
            "nothing was copied or dropped before the lock was refused")
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(_kbindex.vec_layout(self.conn), self.SOURCE)
        self.assertEqual(_snapshot(self.conn), self.before)
        self.assertIsNotNone(_kbindex.migrate_vec_layout(self.conn))

    def test_a_vector_that_does_not_arrive_stops_the_migration(self):
        """Only a sample of the written vectors is read back (MIGRATE_SAMPLE);
        the count is what speaks for all the others. Here one insert outside
        the sample silently does nothing."""
        ids = {layer: sorted(d[0] for d in self.before["docs"] if d[2] == layer)
               for layer in ("memory", "wiki")}
        order = ids["memory"] + ids["wiki"]     # the order they are written in
        with patch.object(_kbindex, "MIGRATE_SAMPLE", 2):
            sample = set(_kbindex._evenly(order, 2))
            victim = next(d for d in order if d not in sample)
            real = _kbindex._insert_vector
            skipped = []

            def lossy(conn, layout, doc_id, layer, blob):
                if doc_id == victim:
                    skipped.append(doc_id)
                    return
                real(conn, layout, doc_id, layer, blob)

            with patch.object(_kbindex, "_insert_vector", lossy):
                with self.assertRaises(_kbindex.IndexUnavailable) as raised:
                    _kbindex.migrate_vec_layout(self.conn)
        self.assertEqual(skipped, [victim], "premise: one vector was not written")
        self.assertEqual(raised.exception.code, "migration_failed")
        self.assertIn("12 vectors written where 13 were expected", raised.exception.message)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(_kbindex.vec_layout(self.conn), self.SOURCE)
        self.assertEqual(_snapshot(self.conn), self.before)

    def test_the_copy_of_the_vectors_does_not_outlive_the_migration(self):
        """The vectors pass through a temporary table (the size of the whole
        vector table on a real index). It is gone when the migration returns,
        not when the builder's connection closes; and after a failure too."""
        def copies() -> int:
            return self.conn.execute(
                "SELECT count(*) FROM sqlite_temp_master "
                "WHERE name = 'kb_vec_migrate'").fetchone()[0]

        class Stop:
            def __init__(self, total):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def step(self, n=1):
                raise RuntimeError("stopped at the first vector")

        with self.assertRaises(RuntimeError):
            _kbindex.migrate_vec_layout(self.conn, progress=Stop)
        self.assertEqual(copies(), 0, "after a failure")
        self.assertIsNotNone(_kbindex.migrate_vec_layout(self.conn))
        self.assertEqual(copies(), 0, "after the migration")

    def test_a_document_without_a_layer_keeps_its_vector(self):
        """docs.layer has no NOT NULL. Such a document is in no layer a search
        can name, but a search over every layer finds it, before and after."""
        doc_id = self.old_upsert(self.conn, path="loose.md", layer=None,
                                 status="current", body="no layer",
                                 vector=_vector(60), file_hash="loose")
        before = _snapshot(self.conn)
        report = _kbindex.migrate_vec_layout(self.conn)
        self.assertEqual(report["vectors"], 14)
        self.assertEqual(report["orphans"], 0)
        self.assertEqual(report["layers"], {"memory": 9, "wiki": 4, "None": 1})
        self.assertEqual(_snapshot(self.conn), before)
        self.assertEqual(_kbindex.misfiled_vectors(self.conn), [])
        self.assertBitsFollowTheFloats(self.conn, expected_rows=14)
        hits = _kbindex.search(self.conn, query_vector=_vector(60), k=1, fusion="cos",
                               statuses=None)
        self.assertEqual([h["doc_id"] for h in hits], [doc_id])
        self.assertIsNone(_kbindex.migrate_vec_layout(self.conn))

    def test_a_vector_without_a_doc_is_not_carried_over(self):
        self._insert_orphan(9001)
        report = _kbindex.migrate_vec_layout(self.conn)
        self.assertEqual(report["orphans"], 1)
        self.assertEqual(report["vectors"], 13)
        self.assertEqual(_snapshot(self.conn), self.before)
        self.assertNotIn(9001, _stored(self.conn))

    def test_an_open_reader_keeps_working_across_the_migration(self):
        reader = sqlite3.connect(f"file:{self.db.as_posix()}?mode=ro", uri=True)
        reader.enable_load_extension(True)
        reader.load_extension(_kbindex.vec0_extension())
        reader.enable_load_extension(False)
        try:
            blob = _blob(_vector(0))
            knn = ("SELECT doc_id FROM vec_docs WHERE embedding MATCH ? "
                   "ORDER BY distance LIMIT 5")
            first = reader.execute(knn, (blob,)).fetchall()
            self.assertEqual(_kbindex.vec_layout(reader), self.SOURCE)
            _kbindex.migrate_vec_layout(self.conn)
            self.assertEqual(_kbindex.vec_layout(reader), 3)
            self.assertEqual(reader.execute(knn, (blob,)).fetchall(), first)
            self.assertEqual(
                {r[0] for r in reader.execute(BIT_KNN_LAYER, (blob, "wiki", 4096))},
                _layer_ids(self.conn, "wiki"))
        finally:
            reader.close()

    def test_the_log_is_empty_after_the_migration_while_a_reader_is_connected(self):
        wal = Path(str(self.db) + "-wal")
        reader = sqlite3.connect(f"file:{self.db.as_posix()}?mode=ro", uri=True)
        try:
            self.assertEqual(reader.execute("SELECT count(*) FROM docs").fetchone()[0], 13)
            self.assertGreater(wal.stat().st_size, 0, "premise: the fixture has a log")
            report = _kbindex.migrate_vec_layout(self.conn)
            self.assertIs(report["log_emptied"], True)
            self.assertEqual(wal.stat().st_size if wal.exists() else 0, 0)
        finally:
            reader.close()


class MigrationFromLayout1Test(_MigrationCase):
    SOURCE = 1


class MigrationFromLayout2Test(_MigrationCase):
    SOURCE = 2

    def test_a_vector_that_v0_41_0_misfiled_is_filed_by_the_migration(self):
        """Layout 2 could hold vectors that v0.41.0 wrote without their layer.
        The migration files every vector under the layer of its document, so
        the separate repair has nothing left to do."""
        doc_id = legacy.legacy_upsert(
            self.conn, path="02-wiki/w_old.md", layer="wiki", status="current",
            body="written by v0.41.0", vector=_vector(50), file_hash="old")
        self.assertEqual(_kbindex.misfiled_vectors(self.conn), [(doc_id, "wiki")])
        before = _snapshot(self.conn)
        report = _kbindex.migrate_vec_layout(self.conn)
        self.assertEqual(report["vectors"], 14)
        self.assertEqual(_snapshot(self.conn), before)
        self.assertEqual(_kbindex.misfiled_vectors(self.conn), [])
        self.assertIn(doc_id, _layer_ids(self.conn, "wiki"))
        self.assertBitsFollowTheFloats(self.conn, expected_rows=14)


del _MigrationCase  # the base class holds no index layout: not a test of its own


class MisfiledVectorTest(BitsCase):
    """A vector outside the layer of its document, on layout 3.

    Older code cannot cause it there (OldWriterTest). The check and the
    repair stay, for a row written by hand or by a writer that names its bits
    but not its layer, and they must keep the bits with the float."""

    def setUp(self):
        self.conn = _kbindex.connect(":memory:")
        _kbindex.ensure_schema(self.conn, dim=DIM, embed_id=EMBED_ID)
        _fill(self.conn, _kbindex.upsert)
        self.doc_id = self.conn.execute(
            "SELECT doc_id FROM docs WHERE path = '02-wiki/w2.md'").fetchone()[0]
        blob = _blob(_vector(2))
        self.conn.execute("DELETE FROM vec_docs WHERE doc_id = ?", (self.doc_id,))
        self.conn.execute(
            "INSERT INTO vec_docs(doc_id, embedding, embedding_bit) "
            "VALUES (?, ?, vec_quantize_binary(?))", (self.doc_id, blob, blob))
        self.conn.commit()
        self.before = _snapshot(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_it_is_found_and_filed_with_its_bits(self):
        self.assertEqual(_kbindex.misfiled_vectors(self.conn), [(self.doc_id, "wiki")])
        self.assertNotIn(self.doc_id, _layer_ids(self.conn, "wiki"))
        self.assertEqual(_kbindex.repair_vec_layers(self.conn), 1)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(_snapshot(self.conn), self.before)
        self.assertIn(self.doc_id, _layer_ids(self.conn, "wiki"))
        self.assertBitsFollowTheFloats(self.conn, expected_rows=14)
        self.assertEqual(_kbindex.repair_vec_layers(self.conn), 0)


class OtherReadersTest(unittest.TestCase):
    """What else reads the vector table, on a layout 3 index."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-bits-readers-"))
        (self.tmp / ".claude").mkdir(parents=True)
        self._env = patch.dict(os.environ, {"KENNISBANK_VAULT": str(self.tmp)})
        self._env.start()
        import _embeddings as emb
        self._embed_id = patch.object(emb, "embed_id", lambda: EMBED_ID)
        self._embed_id.start()
        self.conn = _kbindex.connect(self.tmp / ".claude" / "kb-index.db")
        _kbindex.ensure_schema(self.conn, dim=DIM, embed_id=EMBED_ID)
        _kbindex.set_unit_norm(self.conn, True)
        self.docs = _docs(n_wiki=40, n_memory=70)
        _fill(self.conn, _kbindex.upsert, self.docs)
        self.conn.commit()
        self.truth = {}
        for path, layer, _s, _b, vector, fhash, *_rest in self.docs:
            self.truth[path] = (layer, fhash, _blob(vector))

    def tearDown(self):
        self.conn.close()
        self._embed_id.stop()
        self._env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_the_fixture_is_layout_3_with_more_than_one_chunk_per_layer(self):
        self.assertEqual(_kbindex.vec_layout(self.conn), 3)
        self.assertGreater(
            self.conn.execute("SELECT count(*) FROM vec_docs_chunks").fetchone()[0], 4)

    @unittest.skipUnless(HAVE_NUMPY, "numpy is not installed: _corpus reads vectors with it")
    def test_corpus_reads_the_memory_vectors_from_the_chunk_tables(self):
        import numpy as np
        import _corpus
        docs = {int(i): (str(p), h) for i, p, h in self.conn.execute(
            "SELECT doc_id, path, hash FROM docs WHERE layer='memory'")}
        raw = _corpus._raw_vectors(self.conn, docs)
        self.assertIsNotNone(raw, "the chunk reader gave up on a layout 3 index")
        self.assertEqual(set(raw), set(docs))
        for doc_id, vector in raw.items():
            path = docs[doc_id][0]
            self.assertEqual(self.truth[path][0], "memory")
            self.assertEqual(np.asarray(vector, dtype=np.float32).tobytes(),
                             self.truth[path][2])

    @unittest.skipUnless(HAVE_VEC_PACKAGE, "the sqlite_vec package is not installed")
    def test_maintenance_exports_the_memory_vectors_with_their_hash(self):
        import array
        import _maintenance as mnt
        self.conn.close()
        vectors = mnt._index_vectors()
        self.conn = _kbindex.connect(self.tmp / ".claude" / "kb-index.db")
        memory = {p: t for p, t in self.truth.items() if t[0] == "memory"}
        self.assertEqual(set(vectors), set(memory))
        for path, (fhash, vector) in vectors.items():
            self.assertEqual(fhash, memory[path][1])
            self.assertEqual(array.array("f", vector).tobytes(), memory[path][2])

    def test_a_point_read_and_an_unconstrained_knn_still_work(self):
        """The SQL of atlas/sidecar/sources.py and of _maintenance's neighbour
        search, unchanged: no layer and no bits in the statement, every layer
        in the answer. Retyped here, as in tests/test_vec_layout.py."""
        blob = _blob(_vector(0))
        rows = self.conn.execute(
            "SELECT doc_id, distance FROM vec_docs WHERE embedding MATCH ? "
            "ORDER BY distance LIMIT ?", (blob, 4096)).fetchall()
        self.assertEqual(len(rows), 110)
        self.assertEqual([r[1] for r in rows], sorted(r[1] for r in rows))
        layers = dict(self.conn.execute("SELECT doc_id, layer FROM docs"))
        self.assertEqual({layers[r[0]] for r in rows}, {"wiki", "memory"})
        doc_id, path = self.conn.execute(
            "SELECT doc_id, path FROM docs WHERE path = '09-memory/m5.md'").fetchone()
        stored = self.conn.execute(
            "SELECT embedding FROM vec_docs WHERE doc_id = ?", (doc_id,)).fetchone()[0]
        self.assertEqual(bytes(stored), self.truth[path][2])
        near = self.conn.execute(
            "SELECT doc_id, distance FROM vec_docs WHERE embedding MATCH ? "
            "ORDER BY distance LIMIT 20", (stored,)).fetchall()
        self.assertEqual(len(near), 20)
        self.assertEqual(near[0][0], doc_id)
        self.assertLess(near[0][1], 1e-6)

    def test_the_search_of_older_code_returns_what_it_returned_on_its_own_index(self):
        """An un-upgraded reader (v0.41.0, or a search over several layers
        from any version) on a layout 3 index: the result of its own layout,
        because its statement names neither a layer nor the bits."""
        old = _kbindex.connect(":memory:")
        try:
            upsert = legacy.make_index(old, 1, DIM, EMBED_ID)
            _kbindex.set_unit_norm(old, True)
            _fill(old, upsert, self.docs)
            hits = 0
            for n in (0, 7, 23, 31, 64):
                for layers in (None, ("wiki",), ("memory",), ("wiki", "memory")):
                    for fusion in ("rrf", "cos", "minmax"):
                        case = dict(query_vector=_vector(n), query_text="alpha beta body",
                                    k=5, layers=layers, fusion=fusion, min_cos=0.2)
                        with self.subTest(n=n, layers=layers, fusion=fusion):
                            expected = legacy.legacy_search(old, **case)
                            self.assertEqual(legacy.legacy_search(self.conn, **case),
                                             expected)
                            hits += len(expected)
            self.assertGreater(hits, 200, "vacuous: the reference returned next to nothing")
        finally:
            old.close()


if __name__ == "__main__":
    unittest.main()
