"""The vector table per layer: layout 2, and the way there from layout 1.

Layout 1 (up to v0.41.0) kept every layer in one vec0 table, so a search for
wiki read every memory vector as well. Layout 2 is the same table, `vec_docs`,
with `layer TEXT PARTITION KEY`: sqlite-vec stores each layer in chunks of its
own.

What these tests hold:

  - a new index is layout 2 and says so in `meta`;
  - an index made by older code keeps its table and stays readable and
    writable (`kb-experience-index.db` shares `ensure_schema`);
  - `migrate_vec_layout` turns layout 1 into layout 2 without losing a doc, a
    hash, a title, a status or one bit of a vector, without an embed backend,
    all or nothing;
  - `build-kb-index.py` runs that migration by itself;
  - the other readers of the vector table still read a layout 2 index.

Since layout 3 (a bit vector next to every float vector, see
tests/test_bit_layout.py) a new index is layout 2 only when its dimension is
no multiple of 8, because such a vector cannot be quantised. The classes up to
the builder work at 4 dimensions for that reason: they hold the layout 2 that
the module under test still makes, writes and migrates to. The builder tests
use 8 dimensions, where the index it builds and migrates to is layout 3; the
layout 2 index they start from is the frozen one of commit 95fbfd4.

Real sqlite-vec, fake low-dimensional vectors, no embedding model.
"""
from __future__ import annotations

import importlib.util
import io
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, nullcontext, redirect_stderr, redirect_stdout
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

DIM = 4
EMBED_ID = "ollama:test"
KNN_LAYER = ("SELECT doc_id FROM vec_docs WHERE embedding MATCH ? AND layer = ? "
             "ORDER BY distance LIMIT ?")


def _vector(n: int) -> list:
    """A different direction per n; nothing is a multiple of anything else."""
    return [1.0 + (n % 7), 2.0 + (n % 5), 3.0 + (n % 3), 1.0 + n / 10.0]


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
                    _vector(20 + n), f"mh{n}", f"Memory {n}", f"2026-02-{n + 1:02d}",
                    (f"session-{n % 2}", "shared")))
    return out


def _fill(conn, upsert, docs=None) -> None:
    for path, layer, status, body, vector, fhash, title, created, sources in docs or _docs():
        upsert(conn, path=path, layer=layer, status=status, body=body,
               vector=vector, file_hash=fhash, title=title, created=created,
               sources=sources)


def _snapshot(conn) -> dict:
    """Everything a migration must not change."""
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


def _layer_ids(conn, layer: str) -> set:
    """doc ids a layer-constrained KNN can reach (layout 2 only)."""
    blob = _kbindex._serialize(_kbindex.unit(_vector(0)))
    return {r[0] for r in conn.execute(KNN_LAYER, (blob, layer, 4096)).fetchall()}


class LayoutSchemaTest(unittest.TestCase):
    """ensure_schema, vec_layout and upsert on both layouts."""

    def setUp(self):
        self.conn = _kbindex.connect(":memory:")

    def tearDown(self):
        self.conn.close()

    def test_a_new_index_is_partitioned_by_layer_and_stamped(self):
        _kbindex.ensure_schema(self.conn, dim=DIM, embed_id=EMBED_ID)
        self.assertEqual(_kbindex.layout_for(DIM), 2,
                         "4 dimensions cannot carry bits: this file tests layout 2")
        self.assertEqual(_kbindex.vec_layout(self.conn), 2)
        self.assertNotIn("embedding_bit", legacy.vec_docs_sql(self.conn))
        self.assertIn("layer TEXT PARTITION KEY", legacy.vec_docs_sql(self.conn))
        self.assertIn(f"float[{DIM}]", legacy.vec_docs_sql(self.conn))
        self.assertEqual(_kbindex.meta_get(self.conn, "schema_version"), "2")

    def test_an_old_table_is_kept_and_the_stamp_says_so(self):
        """CREATE ... IF NOT EXISTS keeps the table an older version made. The
        stamp must describe the table that IS there, not the one this code
        would have made: kb-experience-index.db runs through here too."""
        legacy.ensure_legacy_schema(self.conn, DIM, EMBED_ID)
        before = legacy.vec_docs_sql(self.conn)
        self.assertIsNone(_kbindex.meta_get(self.conn, "schema_version"))
        _kbindex.ensure_schema(self.conn, dim=DIM, embed_id=EMBED_ID)
        self.assertEqual(legacy.vec_docs_sql(self.conn), before)
        self.assertEqual(_kbindex.vec_layout(self.conn), 1)
        self.assertEqual(_kbindex.meta_get(self.conn, "schema_version"), "1")

    def test_a_file_without_the_table_has_no_layout(self):
        self.assertEqual(_kbindex.vec_layout(self.conn), 0)

    def test_the_layout_is_read_from_the_table_not_from_the_stamp(self):
        legacy.ensure_legacy_schema(self.conn, DIM, EMBED_ID)
        _kbindex.meta_set(self.conn, "schema_version", "2")
        self.assertEqual(_kbindex.vec_layout(self.conn), 1)

    def test_upsert_stores_each_vector_in_the_partition_of_its_layer(self):
        _kbindex.ensure_schema(self.conn, dim=DIM, embed_id=EMBED_ID)
        _fill(self.conn, _kbindex.upsert)
        by_layer = {}
        for doc_id, layer in self.conn.execute("SELECT doc_id, layer FROM docs"):
            by_layer.setdefault(layer, set()).add(doc_id)
        self.assertEqual(_layer_ids(self.conn, "wiki"), by_layer["wiki"])
        self.assertEqual(_layer_ids(self.conn, "memory"), by_layer["memory"])
        self.assertEqual(len(by_layer["wiki"]), 5)
        self.assertEqual(len(by_layer["memory"]), 9)
        # No vector outside a partition: a row written without its layer would
        # be invisible to every search that asks for one layer.
        stored = dict(self.conn.execute("SELECT doc_id, layer FROM vec_docs").fetchall())
        self.assertEqual(stored, dict(self.conn.execute("SELECT doc_id, layer FROM docs")))

    def test_a_doc_that_changes_layer_takes_its_vector_along(self):
        _kbindex.ensure_schema(self.conn, dim=DIM, embed_id=EMBED_ID)
        _fill(self.conn, _kbindex.upsert)
        doc_id = _kbindex.upsert(self.conn, path="02-wiki/w0.md", layer="memory",
                                 status="current", body="moved", vector=_vector(0),
                                 file_hash="x")
        self.assertNotIn(doc_id, _layer_ids(self.conn, "wiki"))
        self.assertIn(doc_id, _layer_ids(self.conn, "memory"))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM vec_docs").fetchone()[0], 14)

    def test_upsert_on_an_old_table_writes_what_the_old_code_wrote(self):
        legacy.ensure_legacy_schema(self.conn, DIM, EMBED_ID)
        _fill(self.conn, _kbindex.upsert)
        _kbindex.upsert(self.conn, path="02-wiki/w1.md", layer="wiki", status="current",
                        body="again", vector=_vector(41), file_hash="again")
        reference = _kbindex.connect(":memory:")
        try:
            legacy.ensure_legacy_schema(reference, DIM, EMBED_ID)
            _fill(reference, legacy.legacy_upsert)
            legacy.legacy_upsert(reference, path="02-wiki/w1.md", layer="wiki",
                                 status="current", body="again", vector=_vector(41),
                                 file_hash="again")
            self.assertEqual(_snapshot(self.conn), _snapshot(reference))
        finally:
            reference.close()
        self.assertEqual(_kbindex.vec_layout(self.conn), 1)

    def test_prune_removes_the_vector_on_both_layouts(self):
        for make in (_kbindex.ensure_schema, legacy.ensure_legacy_schema):
            with self.subTest(schema=make.__name__):
                conn = _kbindex.connect(":memory:")
                try:
                    make(conn, DIM, EMBED_ID)
                    _fill(conn, _kbindex.upsert)
                    keep = {d[0] for d in _docs() if d[0] != "09-memory/m2.md"}
                    self.assertEqual(_kbindex.prune(conn, keep), 1)
                    self.assertEqual(
                        conn.execute("SELECT count(*) FROM vec_docs").fetchone()[0], 13)
                    self.assertEqual(_snapshot(conn)["vector_rows"], 13)
                finally:
                    conn.close()


class MigrationTest(unittest.TestCase):
    """migrate_vec_layout: layout 1 becomes layout 2, all or nothing."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-layout-"))
        self.db = self.tmp / "kb-index.db"
        self.conn = _kbindex.connect(self.db)
        legacy.ensure_legacy_schema(self.conn, DIM, EMBED_ID)
        _kbindex.set_unit_norm(self.conn, True)
        _fill(self.conn, legacy.legacy_upsert)
        # A history, as a real index has one: a rewritten doc leaves a dead
        # slot behind in its chunk, a pruned doc another.
        legacy.legacy_upsert(self.conn, path="09-memory/m1.md", layer="memory",
                             status="current", body="memory body 1 rewritten",
                             vector=_vector(77), file_hash="mh1b", title="Memory 1b",
                             created="2026-03-01", sources=("session-9",))
        _kbindex.prune(self.conn, {d[0] for d in _docs() if d[0] != "02-wiki/w4.md"})
        _kbindex.meta_set(self.conn, "fts_body_cap", "200000")
        self.before = _snapshot(self.conn)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_the_fixture_is_an_old_index_with_a_history(self):
        self.assertEqual(_kbindex.vec_layout(self.conn), 1)
        self.assertEqual(len(self.before["docs"]), 13)
        self.assertEqual(self.before["vector_rows"], 13)
        self.assertTrue(all(v is not None for v in self.before["vectors"].values()))
        self.assertIn(("09-memory/m3.md", "superseded"),
                      [(d[1], d[3]) for d in self.before["docs"]])

    def test_every_doc_and_every_vector_survives(self):
        report = _kbindex.migrate_vec_layout(self.conn)
        self.assertEqual(_kbindex.vec_layout(self.conn), 2)
        self.assertEqual(_kbindex.meta_get(self.conn, "schema_version"), "2")
        after = _snapshot(self.conn)
        self.assertEqual(after, self.before)
        self.assertEqual(report["vectors"], 13)
        self.assertEqual(report["orphans"], 0)
        self.assertEqual(report["layers"], {"memory": 9, "wiki": 4})
        # The vectors sit in the partition of their layer.
        ids = {layer: {d[0] for d in after["docs"] if d[2] == layer}
               for layer in ("wiki", "memory")}
        self.assertEqual(_layer_ids(self.conn, "wiki"), ids["wiki"])
        self.assertEqual(_layer_ids(self.conn, "memory"), ids["memory"])
        self.assertFalse(self.conn.in_transaction)

    def test_a_second_run_does_nothing(self):
        self.assertIsNotNone(_kbindex.migrate_vec_layout(self.conn))
        once = _snapshot(self.conn)
        self.assertIsNone(_kbindex.migrate_vec_layout(self.conn))
        self.assertEqual(_snapshot(self.conn), once)
        self.assertEqual(once, self.before)

    def test_an_index_that_is_new_already_is_left_alone(self):
        conn = _kbindex.connect(":memory:")
        try:
            _kbindex.ensure_schema(conn, dim=DIM, embed_id=EMBED_ID)
            _fill(conn, _kbindex.upsert)
            self.assertIsNone(_kbindex.migrate_vec_layout(conn))
            empty = _kbindex.connect(":memory:")
            self.assertIsNone(_kbindex.migrate_vec_layout(empty))
            empty.close()
        finally:
            conn.close()

    def test_the_result_survives_a_reopen(self):
        _kbindex.migrate_vec_layout(self.conn)
        self.conn.close()
        self.conn = _kbindex.connect(self.db)
        self.assertEqual(_kbindex.vec_layout(self.conn), 2)
        self.assertEqual(_snapshot(self.conn), self.before)
        self.assertEqual(
            self.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_writes_after_the_migration_land_in_the_partition(self):
        _kbindex.migrate_vec_layout(self.conn)
        doc_id = _kbindex.upsert(self.conn, path="02-wiki/new.md", layer="wiki",
                                 status="current", body="new", vector=_vector(5),
                                 file_hash="n")
        self.assertIn(doc_id, _layer_ids(self.conn, "wiki"))
        self.assertNotIn(doc_id, _layer_ids(self.conn, "memory"))

    def test_a_failure_halfway_leaves_the_old_index_as_it_was(self):
        """The old table is dropped inside the transaction. Whatever goes wrong
        after that point, the index a reader finds must be the old one, whole."""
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
        self.assertEqual(_kbindex.vec_layout(self.conn), 1)
        self.assertIsNone(_kbindex.meta_get(self.conn, "schema_version"))
        self.assertEqual(_snapshot(self.conn), self.before)
        # ... and the next run finishes the job.
        self.assertIsNotNone(_kbindex.migrate_vec_layout(self.conn))
        self.assertEqual(_snapshot(self.conn), self.before)

    def test_progress_counts_every_vector(self):
        seen = {}

        class Count:
            def __init__(self, total):
                seen["total"] = total
                seen["steps"] = 0

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def step(self, n=1):
                seen["steps"] += n

        _kbindex.migrate_vec_layout(self.conn, progress=Count)
        self.assertEqual(seen, {"total": 13, "steps": 13})

    def test_a_vector_that_reads_back_differently_stops_the_migration(self):
        """The copy is checked on the way out (count and size) and on the way
        in (count, and a sample read back). Proof that the last check bites:
        hand the new table other bytes than the copy holds."""
        class Tampering(sqlite3.Connection):
            def execute(self, sql, *args):
                if sql.startswith("INSERT INTO vec_docs(doc_id, layer, embedding)"):
                    doc_id, layer, blob = args[0]
                    args = ((doc_id, layer, blob[4:] + blob[:4]),)
                return super().execute(sql, *args)

        self.conn.close()
        self.conn = sqlite3.connect(str(self.db), factory=Tampering)
        self.conn.enable_load_extension(True)
        self.conn.load_extension(_kbindex.vec0_extension())
        self.conn.enable_load_extension(False)
        with self.assertRaises(_kbindex.IndexUnavailable) as raised:
            _kbindex.migrate_vec_layout(self.conn)
        self.assertEqual(raised.exception.code, "migration_failed")
        self.assertEqual(_kbindex.vec_layout(self.conn), 1)
        self.assertEqual(_snapshot(self.conn), self.before)

    def test_the_page_cache_is_put_back(self):
        before = self.conn.execute("PRAGMA cache_size").fetchone()[0]
        _kbindex.migrate_vec_layout(self.conn)
        self.assertEqual(self.conn.execute("PRAGMA cache_size").fetchone()[0], before)
        self.assertNotEqual(before, -_kbindex.MIGRATE_CACHE_KIB)

    def test_another_writer_makes_it_fail_before_anything_is_touched(self):
        before = self.conn.execute("PRAGMA cache_size").fetchone()[0]
        self.conn.execute("PRAGMA busy_timeout=50")
        writer = _kbindex.connect(self.db)
        try:
            writer.execute("BEGIN IMMEDIATE")
            with self.assertRaises(sqlite3.OperationalError):
                _kbindex.migrate_vec_layout(self.conn)
            writer.rollback()
        finally:
            writer.close()
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("PRAGMA cache_size").fetchone()[0], before)
        self.assertEqual(_kbindex.vec_layout(self.conn), 1)
        self.assertEqual(_snapshot(self.conn), self.before)
        self.assertIsNotNone(_kbindex.migrate_vec_layout(self.conn))

    def test_a_vector_without_a_doc_is_not_carried_over(self):
        self.conn.execute("INSERT INTO vec_docs(doc_id, embedding) VALUES (?, ?)",
                          (9001, _kbindex._serialize(_kbindex.unit(_vector(3)))))
        self.conn.commit()
        report = _kbindex.migrate_vec_layout(self.conn)
        self.assertEqual(report["orphans"], 1)
        self.assertEqual(report["vectors"], 13)
        self.assertEqual(_snapshot(self.conn), self.before)

    def test_an_open_reader_keeps_working_across_the_migration(self):
        """Windows does not let a file be replaced under an open reader, so
        the migration does not replace the file: it changes the table in one
        transaction. A prompt hook that holds the index meanwhile reads the old
        table before the commit and the new one after it."""
        reader = sqlite3.connect(f"file:{self.db.as_posix()}?mode=ro", uri=True)
        reader.enable_load_extension(True)
        reader.load_extension(_kbindex.vec0_extension())
        reader.enable_load_extension(False)
        try:
            blob = _kbindex._serialize(_kbindex.unit(_vector(0)))
            knn = ("SELECT doc_id FROM vec_docs WHERE embedding MATCH ? "
                   "ORDER BY distance LIMIT 5")
            first = reader.execute(knn, (blob,)).fetchall()
            self.assertEqual(_kbindex.vec_layout(reader), 1)
            _kbindex.migrate_vec_layout(self.conn)
            self.assertEqual(_kbindex.vec_layout(reader), 2)
            self.assertEqual(reader.execute(knn, (blob,)).fetchall(), first)
            self.assertEqual(
                {r[0] for r in reader.execute(KNN_LAYER, (blob, "wiki", 4096))},
                _layer_ids(self.conn, "wiki"))
        finally:
            reader.close()


class MigrationLogTest(unittest.TestCase):
    """The write-ahead log after a migration.

    The migration rewrites the whole vector table, so the log grows to the
    size of the index. SQLite empties it when the last connection closes, but
    the builder is not always the last: a prompt hook or the MCP server may
    hold the file. Then the log stays, read-only readers cannot remove it, and
    every later open has to read it through first (measured by a reviewer on a
    24 MB index: 78 ms per cold open against 2.6 ms). So the migration empties
    the log itself, right after its commit."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-layout-log-"))
        self.db = self.tmp / "kb-index.db"
        self.wal = Path(str(self.db) + "-wal")
        self.conn = _kbindex.connect(self.db)
        legacy.ensure_legacy_schema(self.conn, DIM, EMBED_ID)
        _kbindex.set_unit_norm(self.conn, True)
        _fill(self.conn, legacy.legacy_upsert, _docs(n_wiki=20, n_memory=60))
        self.reader = sqlite3.connect(f"file:{self.db.as_posix()}?mode=ro", uri=True)
        self.reader.enable_load_extension(True)
        self.reader.load_extension(_kbindex.vec0_extension())
        self.reader.enable_load_extension(False)

    def tearDown(self):
        self.reader.close()
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _log_size(self) -> int:
        return self.wal.stat().st_size if self.wal.exists() else 0

    def test_the_log_is_empty_after_the_migration_while_a_reader_is_connected(self):
        self.assertEqual(self.reader.execute("SELECT count(*) FROM docs").fetchone()[0], 80)
        self.assertGreater(self._log_size(), 0, "premise: the fixture has a log")
        report = _kbindex.migrate_vec_layout(self.conn)
        self.assertEqual(self._log_size(), 0)
        self.assertIs(report["log_emptied"], True)
        # The reader goes on, on the new table.
        self.assertEqual(_kbindex.vec_layout(self.reader), 2)
        self.assertEqual(self.reader.execute("SELECT count(*) FROM vec_docs").fetchone()[0], 80)

    def test_a_reader_in_the_middle_of_a_read_does_not_stop_the_migration(self):
        """The log cannot be emptied past a reader that still reads from it.
        That is tried a few times and then reported, not raised: the migration
        itself is committed and correct."""
        self.conn.execute("PRAGMA busy_timeout=20")
        self.reader.execute("BEGIN")
        self.assertEqual(self.reader.execute("SELECT count(*) FROM docs").fetchone()[0], 80)
        with patch.object(_kbindex, "MIGRATE_CHECKPOINT_PAUSE", 0.01):
            report = _kbindex.migrate_vec_layout(self.conn)
        self.assertIs(report["log_emptied"], False)
        self.assertEqual(report["vectors"], 80)
        self.assertEqual(_kbindex.vec_layout(self.conn), 2)
        self.assertEqual(_kbindex.vec_layout(self.reader), 1, "the reader keeps its snapshot")
        self.reader.rollback()
        self.assertEqual(_kbindex.vec_layout(self.reader), 2)
        self.assertGreater(self._log_size(), 0)
        self.assertIs(_kbindex.empty_log(self.conn), True)
        self.assertEqual(self._log_size(), 0)

    def test_an_index_in_memory_has_no_log_and_says_done(self):
        conn = _kbindex.connect(":memory:")
        try:
            legacy.ensure_legacy_schema(conn, DIM, EMBED_ID)
            _fill(conn, legacy.legacy_upsert)
            self.assertIs(_kbindex.migrate_vec_layout(conn)["log_emptied"], True)
        finally:
            conn.close()


class MisfiledVectorTest(unittest.TestCase):
    """A layout 2 index that older code wrote into.

    The upsert of v0.41.0 names no layer. On a layout 2 table that insert
    succeeds and the vector lands in a partition of its own (NULL), where a
    search for one layer never looks. That happens when the tooling is rolled
    back after the migration, when a second checkout of an older version runs
    against the vault, or when an old builder is still running while the
    migration commits. The next index run puts such vectors back."""

    def setUp(self):
        self.conn = _kbindex.connect(":memory:")
        _kbindex.ensure_schema(self.conn, dim=DIM, embed_id=EMBED_ID)
        _kbindex.set_unit_norm(self.conn, True)
        _fill(self.conn, _kbindex.upsert)
        # Old code: one new article, one rewritten memory.
        self.new_id = legacy.legacy_upsert(
            self.conn, path="02-wiki/w_new.md", layer="wiki", status="current",
            body="new article", vector=_vector(50), file_hash="new")
        self.rewritten_id = legacy.legacy_upsert(
            self.conn, path="09-memory/m2.md", layer="memory", status="current",
            body="memory body 2 again", vector=_vector(51), file_hash="mh2b")
        self.before = _snapshot(self.conn)

    def tearDown(self):
        self.conn.close()

    def _stored_layers(self) -> dict:
        return dict(self.conn.execute("SELECT doc_id, layer FROM vec_docs").fetchall())

    def test_the_premise_old_code_hides_a_vector_from_its_layer(self):
        stored = self._stored_layers()
        self.assertIsNone(stored[self.new_id])
        self.assertIsNone(stored[self.rewritten_id])
        self.assertNotIn(self.new_id, _layer_ids(self.conn, "wiki"))
        self.assertNotIn(self.rewritten_id, _layer_ids(self.conn, "memory"))
        found = _kbindex.search(self.conn, query_vector=_vector(50), k=3,
                                layers=("wiki",), fusion="cos")
        self.assertNotIn("02-wiki/w_new.md", [r["path"] for r in found])
        # A search over every layer still reads it: only the one-layer search
        # (the prompt hook) is blind, which is why nobody would notice.
        every = _kbindex.search(self.conn, query_vector=_vector(50), k=3, fusion="cos")
        self.assertEqual(every[0]["path"], "02-wiki/w_new.md")

    def test_they_are_found(self):
        self.assertEqual(_kbindex.misfiled_vectors(self.conn),
                         [(self.rewritten_id, "memory"), (self.new_id, "wiki")])

    def test_repair_files_them_under_the_layer_of_their_document(self):
        self.assertEqual(_kbindex.repair_vec_layers(self.conn), 2)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(_snapshot(self.conn), self.before,
                         "a repair moves vectors, it changes none")
        self.assertEqual(self._stored_layers(),
                         dict(self.conn.execute("SELECT doc_id, layer FROM docs")))
        self.assertIn(self.new_id, _layer_ids(self.conn, "wiki"))
        self.assertIn(self.rewritten_id, _layer_ids(self.conn, "memory"))
        found = _kbindex.search(self.conn, query_vector=_vector(50), k=3,
                                layers=("wiki",), fusion="cos")
        self.assertEqual(found[0]["path"], "02-wiki/w_new.md")
        self.assertAlmostEqual(found[0]["cos"], 1.0, places=5)
        self.assertEqual(_kbindex.misfiled_vectors(self.conn), [])
        self.assertEqual(_kbindex.repair_vec_layers(self.conn), 0)

    def test_a_clean_index_and_an_old_index_are_left_alone(self):
        clean = _kbindex.connect(":memory:")
        old = _kbindex.connect(":memory:")
        empty = _kbindex.connect(":memory:")
        try:
            _kbindex.ensure_schema(clean, dim=DIM, embed_id=EMBED_ID)
            _fill(clean, _kbindex.upsert)
            legacy.ensure_legacy_schema(old, DIM, EMBED_ID)
            _fill(old, legacy.legacy_upsert)
            for conn in (clean, old, empty):
                snap = _snapshot(conn) if _kbindex.vec_layout(conn) else None
                self.assertEqual(_kbindex.misfiled_vectors(conn), [])
                self.assertEqual(_kbindex.repair_vec_layers(conn), 0)
                if snap is not None:
                    self.assertEqual(_snapshot(conn), snap)
        finally:
            clean.close()
            old.close()
            empty.close()

    def test_a_document_moved_before_the_write_lock_keeps_its_new_layer(self):
        """Another builder may move a document between the check and the lock."""
        tmp = Path(tempfile.mkdtemp(prefix="kb-misfiled-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        conn = _kbindex.connect(tmp / "kb-index.db")
        self.addCleanup(conn.close)
        _kbindex.ensure_schema(conn, dim=DIM, embed_id=EMBED_ID)
        _fill(conn, _kbindex.upsert)
        doc_id = legacy.legacy_upsert(conn, path="x.md", layer="wiki", status="current",
                                      body="x", vector=_vector(60), file_hash="x")
        conn.commit()
        check, calls = _kbindex.misfiled_vectors, []

        def moved_after_the_first_check(c):
            rows = check(c)
            calls.append(rows)
            if len(calls) == 1:
                other = _kbindex.connect(tmp / "kb-index.db")
                try:
                    _kbindex.upsert(other, path="x.md", layer="memory", status="current",
                                    body="x", vector=_vector(61), file_hash="x2")
                    other.commit()
                finally:
                    other.close()
            return rows

        with patch.object(_kbindex, "misfiled_vectors", moved_after_the_first_check):
            moved = _kbindex.repair_vec_layers(conn)
        self.assertEqual(calls[0], [(doc_id, "wiki")])
        self.assertIn(doc_id, _layer_ids(conn, "memory"))
        self.assertEqual(moved, 0)
        self.assertFalse(conn.in_transaction)

    def test_a_failure_halfway_changes_nothing(self):
        class Failing(sqlite3.Connection):
            inserts = 0

            def execute(self, sql, *args):
                if sql.startswith("INSERT INTO vec_docs(doc_id, layer, embedding)"):
                    Failing.inserts += 1
                    if Failing.inserts == 2:
                        raise sqlite3.OperationalError("disk I/O error")
                return super().execute(sql, *args)

        tmp = Path(tempfile.mkdtemp(prefix="kb-misfiled-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        db = tmp / "kb-index.db"
        first = _kbindex.connect(db)
        try:
            _kbindex.ensure_schema(first, dim=DIM, embed_id=EMBED_ID)
            _fill(first, _kbindex.upsert)
            for n, name in enumerate(("a", "b", "c")):
                legacy.legacy_upsert(first, path=f"02-wiki/{name}.md", layer="wiki",
                                     status="current", body=name, vector=_vector(60 + n),
                                     file_hash=name)
            before = _snapshot(first)
        finally:
            first.close()
        conn = sqlite3.connect(str(db), factory=Failing)
        self.addCleanup(conn.close)
        conn.enable_load_extension(True)
        conn.load_extension(_kbindex.vec0_extension())
        conn.enable_load_extension(False)
        with self.assertRaises(sqlite3.OperationalError):
            _kbindex.repair_vec_layers(conn)
        self.assertFalse(conn.in_transaction)
        self.assertEqual(_snapshot(conn), before)
        self.assertEqual(len(_kbindex.misfiled_vectors(conn)), 3)
        self.assertEqual(_kbindex.repair_vec_layers(conn), 3)
        self.assertEqual(_snapshot(conn), before)


def _fake_vec(path, cache, recompute=True):
    h = sum(bytes(Path(path).name, "utf-8")) % 97
    return [float((h + i) % 13) / 13.0 + 0.05 for i in range(8)]


class BuilderMigrationTest(unittest.TestCase):
    """build-kb-index.py migrates an older index by itself, without a model.

    The fake vectors have 8 dimensions, so the layout it builds and migrates
    to is 3. Every test that starts from an older index runs from layout 1
    (v0.41.0) and from layout 2 (commit 95fbfd4)."""

    OLDER = {1: legacy.ensure_legacy_schema, 2: legacy.ensure_v2_schema}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-build-layout-"))
        self.vault = self.tmp / "vault"
        (self.vault / ".claude").mkdir(parents=True)
        (self.vault / "02-wiki").mkdir()
        (self.vault / "09-memory").mkdir()
        self._env = patch.dict(os.environ, {"KENNISBANK_VAULT": str(self.vault)})
        self._env.start()
        for name in ("alpha", "beta", "gamma"):
            (self.vault / "02-wiki" / f"{name}.md").write_text(
                f"---\ntitle: {name.title()}\ncreated: 2026-05-01\n---\n\n{name} body.",
                encoding="utf-8")
        for name in ("m1", "m2", "m3", "m4"):
            (self.vault / "09-memory" / f"{name}.md").write_text(
                f"---\ntitle: {name}\ntype: memory\nstatus: current\n"
                f"created: 2026-06-27\n---\n\nMemory {name}.", encoding="utf-8")
        import _embeddings as emb
        self.emb = emb
        self.calls = []
        self._patches = [
            patch.object(emb, "get_cached", _fake_vec),
            patch.object(emb, "embed_id", lambda: "ollama:fake"),
            patch.object(emb, "embed", self._embed),
            patch.object(emb, "load_cache", lambda: {}),
            patch.object(emb, "save_cache", lambda cache: None),
        ]
        for p in self._patches:
            p.start()
        self.backend_up = True

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _embed(self, *args, **kwargs):
        self.calls.append(args)
        return [0.1] * 8 if self.backend_up else None

    def _build(self, rebuild=False, older_layout=0):
        """Run the builder; returns (stdout, stderr). ``older_layout`` makes
        it create the index with the table of that layout (the builder's own
        upsert then writes what that table takes)."""
        import _kbindex as kbi
        spec = importlib.util.spec_from_file_location(
            "build_kb_index", str(SCRIPTS_DIR / "build-kb-index.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        out, err = io.StringIO(), io.StringIO()
        schema = (patch.object(kbi, "ensure_schema", self.OLDER[older_layout])
                  if older_layout else nullcontext())
        with schema, redirect_stdout(out), redirect_stderr(err):
            mod.main(rebuild=rebuild)
        return out.getvalue(), err.getvalue()

    def _old_index(self, layout: int = 1) -> dict:
        """Build the vault's index the way older code laid it out."""
        import _kbindex as kbi
        self._build(rebuild=True, older_layout=layout)
        conn = kbi.connect()
        try:
            self.assertEqual(kbi.vec_layout(conn), layout, "fixture is not an older index")
            self.assertEqual(kbi.wanted_layout(conn), 3)
            self.assertEqual(conn.execute("SELECT count(*) FROM docs").fetchone()[0], 7)
            return _snapshot(conn)
        finally:
            conn.close()

    def _bits_follow_the_floats(self) -> int:
        """How many vectors the index holds, after checking that each has the
        bits of its float vector and sits under the layer of its document."""
        import _kbindex as kbi
        conn = kbi.connect()
        try:
            total, agree = conn.execute(
                "SELECT count(*), sum(embedding_bit = vec_quantize_binary(embedding)) "
                "FROM vec_docs").fetchone()
            self.assertEqual(agree, total)
            self.assertEqual(kbi.misfiled_vectors(conn), [])
            return total
        finally:
            conn.close()

    def _state(self):
        import _kbindex as kbi
        conn = kbi.connect()
        try:
            return kbi.vec_layout(conn), _snapshot(conn)
        finally:
            conn.close()

    def test_a_new_build_is_layout_3(self):
        self._build(rebuild=True)
        layout, snap = self._state()
        self.assertEqual(layout, 3)
        self.assertEqual(len(snap["docs"]), 7)
        self.assertEqual(self._bits_follow_the_floats(), 7)
        with closing(_kbindex.connect()) as conn:
            self.assertEqual(_kbindex.meta_get(conn, "schema_version"), "3")

    def test_an_unchanged_vault_is_migrated_without_the_embed_backend(self):
        for source in (1, 2):
            with self.subTest(source=source):
                before = self._old_index(source)
                self.calls.clear()
                self.backend_up = False
                with patch.object(self.emb, "get_cached",
                                  side_effect=AssertionError("no vector may be recomputed")):
                    out, err = self._build()
                self.backend_up = True
                self.assertEqual(self.calls, [], "the migration asked the embed backend")
                layout, after = self._state()
                self.assertEqual(layout, 3)
                self.assertEqual(after, before)
                self.assertEqual(self._bits_follow_the_floats(), 7)
                self.assertIn(f"van indeling {source} naar 3", out + err)
                self.assertIn("7 vectoren", out + err)
                self.assertIn("0 (re)indexed", out)

    def test_the_second_build_has_nothing_left_to_migrate(self):
        for source in (1, 2):
            with self.subTest(source=source):
                self._old_index(source)
                self._build()
                out, err = self._build()
                self.assertNotIn("vectoren", out + err)
                self.assertIn("0 (re)indexed", out)
                self.assertEqual(self._state()[0], 3)

    def test_a_changed_vault_is_migrated_and_then_updated(self):
        for source in (1, 2):
            with self.subTest(source=source):
                before = self._old_index(source)
                (self.vault / "02-wiki" / "alpha.md").write_text(
                    f"---\ntitle: Alpha\n---\n\nalpha body, rewritten ({source}).",
                    encoding="utf-8")
                out, _err = self._build()
                layout, after = self._state()
                self.assertEqual(layout, 3)
                self.assertIn("1 (re)indexed", out)
                self.assertEqual(len(after["docs"]), len(before["docs"]))
                self.assertEqual(after["vector_rows"], 7)
                self.assertEqual(self._bits_follow_the_floats(), 7)
                with closing(_kbindex.connect()) as conn:
                    stored = dict(conn.execute(
                        "SELECT doc_id, layer FROM vec_docs").fetchall())
                self.assertEqual(set(stored.values()), {"wiki", "memory"})

    def test_a_changed_vault_with_the_backend_down_is_still_migrated(self):
        """The migration does not wait for the embed probe: an index that is
        kept is migrated even when the rest of the run cannot go on."""
        for source in (1, 2):
            with self.subTest(source=source):
                self.backend_up = True
                before = self._old_index(source)
                (self.vault / "02-wiki" / "alpha.md").write_text(
                    f"---\ntitle: Alpha\n---\n\nalpha body, rewritten ({source}).",
                    encoding="utf-8")
                self.backend_up = False
                self._build()
                layout, after = self._state()
                self.assertEqual(layout, 3)
                self.assertEqual(after, before)

    def _misfile_alpha(self):
        """Rewrite alpha.md the way v0.41.0 would, same content and hash: on a
        layout 2 table its vector lands outside every layer."""
        import struct
        import _kbindex as kbi
        conn = kbi.connect()
        try:
            doc_id, path, layer, status, fhash, title, created = conn.execute(
                "SELECT doc_id, path, layer, status, hash, title, created FROM docs "
                "WHERE path LIKE '%alpha.md'").fetchone()
            blob = bytes(conn.execute(
                "SELECT embedding FROM vec_docs WHERE doc_id = ?", (doc_id,)).fetchone()[0])
            vector = list(struct.unpack(f"{len(blob) // 4}f", blob))
            legacy.legacy_upsert(conn, path=path, layer=layer, status=status,
                                 body="alpha body.", vector=vector, file_hash=fhash,
                                 title=title, created=created)
            self.assertEqual(kbi.misfiled_vectors(conn), [(doc_id, "wiki")])
        finally:
            conn.close()

    def test_a_vector_that_older_code_misfiled_is_filed_by_the_migration(self):
        """v0.41.0 wrote into a layout 2 index without the layer. Nothing but
        an index run would put that right: the document's hash matches, so
        the builder skips it. The run that migrates the index to layout 3
        files every vector under the layer of its document."""
        import _kbindex as kbi
        before = self._old_index(2)
        self._misfile_alpha()
        self.calls.clear()
        self.backend_up = False
        out, err = self._build()
        self.assertEqual(self.calls, [], "the migration asked the embed backend")
        self.assertIn("0 (re)indexed", out)
        layout, after = self._state()
        self.assertEqual(layout, 3)
        self.assertEqual(after["vectors"], before["vectors"])
        self.assertEqual(self._bits_follow_the_floats(), 7)
        with closing(kbi.connect()) as conn:
            self.assertEqual(
                dict(conn.execute("SELECT doc_id, layer FROM vec_docs").fetchall()),
                dict(conn.execute("SELECT doc_id, layer FROM docs").fetchall()))
        out, err = self._build()
        self.assertNotIn("vector", out + err, "a second build has nothing to repair")

    def test_a_misfiled_vector_is_put_back_when_the_migration_fails(self):
        """A migration that keeps failing must not keep such a document
        hidden from the prompt hook: the repair of layout 2 runs instead."""
        import _kbindex as kbi
        self._old_index(2)
        self._misfile_alpha()
        with patch.object(kbi, "migrate_vec_layout",
                          side_effect=sqlite3.OperationalError("disk I/O error")):
            out, err = self._build()
        self.assertIn("disk I/O error", err)
        self.assertIn("1 vector(en)", err)
        self.assertIn("0 (re)indexed", out)
        with closing(kbi.connect()) as conn:
            self.assertEqual(kbi.vec_layout(conn), 2)
            self.assertEqual(kbi.misfiled_vectors(conn), [])

    def test_older_code_cannot_write_into_the_index_and_the_next_build_catches_up(self):
        """The builder of v0.41.0 or of commit 95fbfd4 on a layout 3 index
        (a rollback of the tooling, an older checkout on the same vault): its
        first changed document is refused by sqlite-vec, the run stops, and
        what it had not committed is gone with its connection. So there is
        nothing to repair; the index is merely behind until the new builder
        runs again."""
        import _kbindex as kbi
        self._build(rebuild=True)
        before = self._state()
        (self.vault / "02-wiki" / "alpha.md").write_text(
            "---\ntitle: Alpha\n---\n\nalpha body, rewritten.", encoding="utf-8")
        (self.vault / "02-wiki" / "delta.md").write_text(
            "---\ntitle: Delta\n---\n\ndelta body.", encoding="utf-8")
        real_connect = kbi.connect
        for name, upsert in (("v0.41.0", legacy.legacy_upsert), ("95fbfd4", legacy.v2_upsert)):
            with self.subTest(writer=name):
                opened = []

                def connect(*args, **kwargs):
                    opened.append(real_connect(*args, **kwargs))
                    return opened[-1]

                with patch.object(kbi, "upsert", upsert), patch.object(kbi, "connect", connect):
                    with self.assertRaises(sqlite3.OperationalError) as raised:
                        self._build()
                self.assertIn("embedding_bit", str(raised.exception))
                for conn in opened:
                    conn.close()  # the end of that process: nothing was committed
                self.assertEqual(self._state(), before)
        out, err = self._build()
        self.assertIn("2 (re)indexed", out)
        self.assertNotIn("vector", out + err, "nothing was left to repair")
        layout, after = self._state()
        self.assertEqual(layout, 3)
        self.assertEqual(len(after["docs"]), 8)
        self.assertEqual(self._bits_follow_the_floats(), 8)

    def test_an_index_of_another_model_is_rebuilt_not_migrated(self):
        self._old_index()
        # A Mock that is asked afterwards, not one that raises: the builder
        # catches whatever a migration raises and goes on.
        with patch.object(self.emb, "embed_id", lambda: "ollama:other"):
            with patch.object(_kbindex, "migrate_vec_layout",
                              return_value=None) as migrate:
                self._build()
            layout, snap = self._state()
        migrate.assert_not_called()
        self.assertEqual(layout, 3)
        self.assertIn(("embed_id", "ollama:other"), snap["meta"])

    def test_an_index_without_normalised_vectors_is_rebuilt_not_migrated(self):
        """The other half of the same gate: such an index is thrown away a few
        lines further on, so copying its vectors first is eleven seconds for
        nothing."""
        self._old_index()
        with closing(_kbindex.connect()) as conn:
            _kbindex.meta_set(conn, "unit_norm", "0")
        with patch.object(_kbindex, "migrate_vec_layout", return_value=None) as migrate:
            self._build()
        migrate.assert_not_called()
        layout, snap = self._state()
        self.assertEqual(layout, 3)
        self.assertIn(("unit_norm", "1"), snap["meta"])
        self.assertEqual(len(snap["docs"]), 7)

    def test_a_failed_migration_leaves_a_working_old_index(self):
        import _kbindex as kbi
        for source in (1, 2):
            with self.subTest(source=source):
                before = self._old_index(source)
                with patch.object(kbi, "migrate_vec_layout",
                                  side_effect=sqlite3.OperationalError("database is locked")):
                    out, err = self._build()
                layout, after = self._state()
                self.assertEqual(layout, source)
                self.assertEqual(after, before)
                self.assertIn("database is locked", err)
                self.assertIn("0 (re)indexed", out,
                              "the run must go on after a failed migration")

    def test_a_large_log_left_behind_is_emptied_by_the_next_build(self):
        """A migration whose log could not be emptied, or a writer that was
        killed after its commit, leaves the log to the next index run. That
        run is not the last connection either when a reader holds the file."""
        import _kbindex as kbi
        self._build(rebuild=True)
        wal = Path(str(kbi.index_path()) + "-wal")
        reader = sqlite3.connect(f"file:{kbi.index_path().as_posix()}?mode=ro", uri=True)
        self.addCleanup(reader.close)
        self.assertEqual(reader.execute("SELECT count(*) FROM docs").fetchone()[0], 7)
        writer = kbi.connect()
        kbi.meta_set(writer, "filler", "x" * 20000)
        writer.close()
        self.assertGreater(wal.stat().st_size, 4096, "premise: a log was left behind")
        with patch.object(kbi, "LOG_LEFTOVER_BYTES", 4096):
            out, _err = self._build()
        self.assertIn("0 (re)indexed", out)
        self.assertEqual(wal.stat().st_size if wal.exists() else 0, 0)
        self.assertEqual(reader.execute("SELECT count(*) FROM docs").fetchone()[0], 7)

    def test_a_small_log_is_left_alone(self):
        import _kbindex as kbi
        self._build(rebuild=True)
        with patch.object(kbi, "empty_log",
                          side_effect=AssertionError("no checkpoint on an ordinary run")):
            out, _err = self._build()
        self.assertIn("0 (re)indexed", out)

    def test_a_failed_repair_is_reported_and_the_run_goes_on(self):
        self._build(rebuild=True)
        import _kbindex as kbi
        with patch.object(kbi, "repair_vec_layers",
                          side_effect=sqlite3.OperationalError("database is locked")):
            out, err = self._build()
        self.assertIn("database is locked", err)
        self.assertIn("0 (re)indexed", out)
        self.assertEqual(self._state()[0], 3)


class OtherReadersTest(unittest.TestCase):
    """What else reads the vector table, on a layout 2 index."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-readers-"))
        (self.tmp / ".claude").mkdir(parents=True)
        self._env = patch.dict(os.environ, {"KENNISBANK_VAULT": str(self.tmp)})
        self._env.start()
        import _embeddings as emb
        self._embed_id = patch.object(emb, "embed_id", lambda: EMBED_ID)
        self._embed_id.start()
        self.conn = _kbindex.connect(self.tmp / ".claude" / "kb-index.db")
        _kbindex.ensure_schema(self.conn, dim=DIM, embed_id=EMBED_ID)
        _kbindex.set_unit_norm(self.conn, True)
        _fill(self.conn, _kbindex.upsert, _docs(n_wiki=40, n_memory=70))
        self.conn.commit()
        self.truth = {}
        for path, layer, _s, _b, vector, fhash, *_rest in _docs(n_wiki=40, n_memory=70):
            self.truth[path] = (layer, fhash, _kbindex._serialize(_kbindex.unit(vector)))

    def tearDown(self):
        self.conn.close()
        self._embed_id.stop()
        self._env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_the_fixture_is_layout_2(self):
        self.assertEqual(_kbindex.vec_layout(self.conn), 2)

    @unittest.skipUnless(HAVE_NUMPY, "numpy is not installed: _corpus reads vectors with it")
    def test_corpus_reads_the_memory_vectors_from_the_chunk_tables(self):
        import numpy as np
        import _corpus
        docs = {int(i): (str(p), h) for i, p, h in self.conn.execute(
            "SELECT doc_id, path, hash FROM docs WHERE layer='memory'")}
        raw = _corpus._raw_vectors(self.conn, docs)
        self.assertIsNotNone(raw, "the chunk reader gave up on a layout 2 index")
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
        search, unchanged: no layer in the statement, every layer in the answer.
        The statements are retyped here, not run through those modules (the
        sidecar needs fastapi, which the test interpreter may not have)."""
        blob = _kbindex._serialize(_kbindex.unit(_vector(0)))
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
        # The third shape there (sources.py, memory links): the stored blob
        # goes straight back in as the query of an unconstrained KNN.
        near = self.conn.execute(
            "SELECT doc_id, distance FROM vec_docs WHERE embedding MATCH ? "
            "ORDER BY distance LIMIT 20", (stored,)).fetchall()
        self.assertEqual(len(near), 20)
        # At distance 0, next to the article that has the same vector.
        self.assertIn(doc_id, {r[0] for r in near if r[1] < 1e-6})


if __name__ == "__main__":
    unittest.main()
