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
from contextlib import nullcontext, redirect_stderr, redirect_stdout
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
        self.assertEqual(_kbindex.SCHEMA_VERSION, 2)
        self.assertEqual(_kbindex.vec_layout(self.conn), 2)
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


def _fake_vec(path, cache, recompute=True):
    h = sum(bytes(Path(path).name, "utf-8")) % 97
    return [float((h + i) % 13) / 13.0 + 0.05 for i in range(8)]


class BuilderMigrationTest(unittest.TestCase):
    """build-kb-index.py migrates an old index by itself, without a model."""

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

    def _build(self, rebuild=False, legacy_schema=False):
        """Run the builder; returns (stdout, stderr)."""
        import _kbindex as kbi
        spec = importlib.util.spec_from_file_location(
            "build_kb_index", str(SCRIPTS_DIR / "build-kb-index.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        out, err = io.StringIO(), io.StringIO()
        schema = (patch.object(kbi, "ensure_schema", legacy.ensure_legacy_schema)
                  if legacy_schema else nullcontext())
        with schema, redirect_stdout(out), redirect_stderr(err):
            mod.main(rebuild=rebuild)
        return out.getvalue(), err.getvalue()

    def _old_index(self) -> dict:
        """Build the vault's index the way v0.41.0 laid it out."""
        import _kbindex as kbi
        self._build(rebuild=True, legacy_schema=True)
        conn = kbi.connect()
        try:
            self.assertEqual(kbi.vec_layout(conn), 1, "fixture is not an old index")
            self.assertEqual(conn.execute("SELECT count(*) FROM docs").fetchone()[0], 7)
            return _snapshot(conn)
        finally:
            conn.close()

    def _state(self):
        import _kbindex as kbi
        conn = kbi.connect()
        try:
            return kbi.vec_layout(conn), _snapshot(conn)
        finally:
            conn.close()

    def test_a_new_build_is_layout_2(self):
        self._build(rebuild=True)
        layout, snap = self._state()
        self.assertEqual(layout, 2)
        self.assertEqual(len(snap["docs"]), 7)

    def test_an_unchanged_vault_is_migrated_without_the_embed_backend(self):
        before = self._old_index()
        self.calls.clear()
        self.backend_up = False
        with patch.object(self.emb, "get_cached",
                          side_effect=AssertionError("no vector may be recomputed")):
            out, err = self._build()
        self.assertEqual(self.calls, [], "the migration asked the embed backend")
        layout, after = self._state()
        self.assertEqual(layout, 2)
        self.assertEqual(after, before)
        self.assertIn("7 vectoren", out + err)
        self.assertIn("0 (re)indexed", out)

    def test_the_second_build_has_nothing_left_to_migrate(self):
        self._old_index()
        self._build()
        out, err = self._build()
        self.assertNotIn("vectoren", out + err)
        self.assertIn("0 (re)indexed", out)
        self.assertEqual(self._state()[0], 2)

    def test_a_changed_vault_is_migrated_and_then_updated(self):
        before = self._old_index()
        (self.vault / "02-wiki" / "alpha.md").write_text(
            "---\ntitle: Alpha\n---\n\nalpha body, rewritten.", encoding="utf-8")
        out, _err = self._build()
        layout, after = self._state()
        self.assertEqual(layout, 2)
        self.assertIn("1 (re)indexed", out)
        self.assertEqual(len(after["docs"]), len(before["docs"]))
        self.assertEqual(after["vector_rows"], 7)
        stored = dict(_kbindex.connect().execute("SELECT doc_id, layer FROM vec_docs"))
        self.assertEqual(set(stored.values()), {"wiki", "memory"})

    def test_a_changed_vault_with_the_backend_down_is_still_migrated(self):
        """The migration does not wait for the embed probe: an index that is
        kept is migrated even when the rest of the run cannot go on."""
        before = self._old_index()
        (self.vault / "02-wiki" / "alpha.md").write_text(
            "---\ntitle: Alpha\n---\n\nalpha body, rewritten.", encoding="utf-8")
        self.backend_up = False
        self._build()
        layout, after = self._state()
        self.assertEqual(layout, 2)
        self.assertEqual(after, before)

    def test_an_index_of_another_model_is_rebuilt_not_migrated(self):
        self._old_index()
        with patch.object(self.emb, "embed_id", lambda: "ollama:other"):
            with patch.object(_kbindex, "migrate_vec_layout",
                              side_effect=AssertionError("a doomed index was migrated")):
                self._build()
            layout, snap = self._state()
        self.assertEqual(layout, 2)
        self.assertIn(("embed_id", "ollama:other"), snap["meta"])

    def test_a_failed_migration_leaves_a_working_old_index(self):
        before = self._old_index()
        import _kbindex as kbi
        with patch.object(kbi, "migrate_vec_layout",
                          side_effect=sqlite3.OperationalError("database is locked")):
            out, err = self._build()
        layout, after = self._state()
        self.assertEqual(layout, 1)
        self.assertEqual(after, before)
        self.assertIn("database is locked", err)
        self.assertIn("0 (re)indexed", out, "the run must go on after a failed migration")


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
        search, unchanged: no layer in the statement, every layer in the answer."""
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


if __name__ == "__main__":
    unittest.main()
