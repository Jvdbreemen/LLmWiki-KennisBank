#!/usr/bin/env python3
"""_kbindex.py - lokale hybride zoekindex (sqlite-vec vec0 + FTS5).

Afgeleide, herbouwbare index over de vault-markdown. Markdown blijft bron van
waarheid; deze .db is een wegwerp-cache (rm + rebuild). Brute-force vec0 KNN +
FTS5 keyword. Dimensie komt van het live embedmodel (nooit gehardcode); embed_id
wordt opgeslagen zodat een modelwissel de index ongeldig maakt.

Pure functies: vectoren komen als argument binnen (geen embed-call hier), zodat
de module testbaar is zonder embedmodel. sqlite-vec is een pip-dep (gepind in
requirements.txt als sqlite-vec==0.1.9).

Stdlib + sqlite-vec.
"""
from __future__ import annotations

import math
import os
import re
import sqlite3
import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _vaultpath import vault_root  # noqa: E402

# Harde bovengrens van sqlite-vec: een vec0 KNN-query met k > 4096 gooit
# "OperationalError: k too large". Zie search().
VEC0_MAX_K = 4096

#: Layout of the vector table, stamped in meta as ``schema_version``.
#:
#:   1  one vec0 table over every layer (up to v0.41.0). A search for one layer
#:      reads the vectors of all of them and sorts the layers out afterwards.
#:   2  the same table, ``vec_docs``, with ``layer TEXT PARTITION KEY``.
#:      sqlite-vec keeps each layer in chunks of its own, so a search that
#:      names one layer reads that layer's vectors only.
#:   3  layout 2 with a second vector column, ``embedding_bit bit[N]``: the
#:      sign of every dimension, one bit each, derived in SQL from the float
#:      vector (vec_quantize_binary). A search for one layer reads the bits
#:      of that layer (320 bytes per document at 2560 dimensions, where the
#:      floats are 10 KB), takes a shortlist by Hamming distance and asks the
#:      exact distance of the shortlisted documents only. The floats stay:
#:      they give the exact distance, the cosine of the relevance floor, and
#:      everything the other readers read. The table also gets a smaller
#:      chunk size, see VEC_CHUNK_SIZE.
#:
#: The table NAME did not change, on purpose, and neither did the float
#: column, which stays the first vector column: every reader that asks for no
#: layer (kb-mcp, kb-presearch, _maintenance, _corpus, atlas) runs the SQL it
#: always ran and gets every layer, as before. See vec_layout() for how code
#: tells the layouts apart and migrate_vec_layout() for the way up.
#:
#: Not every index can be layout 3: sqlite-vec quantises only vectors whose
#: length is a multiple of 8. An index of another dimension keeps layout 2
#: (layout_for).
SCHEMA_VERSION = 3

#: Vectors per chunk in the vector table of layout 3 (sqlite-vec's own
#: default is 1024; it must be a multiple of 8).
#:
#: sqlite-vec keeps the float vectors of one chunk in ONE blob, and reads a
#: single vector by walking that blob's page chain from its start. At 1024
#: vectors of 2560 dimensions the blob is 10 MB, 2560 pages, and reading the
#: 200 shortlisted vectors of one search took 2.8 s on a copy of a real index
#: (12,829 documents), ten times the scan the shortlist was meant to replace.
#: At 16 the blob is 160 KB and the same 200 reads took 30-45 ms. Measured on
#: that index in fresh processes, one memory search plus one wiki search, on
#: a machine that was busy with something else: 88 ms at 8, 87 ms at 16,
#: 105 ms at 32, against 301 ms for the float scans of layout 2. Smaller
#: chunks make the scan of the bits slower (more chunks to step through) and
#: the reads of the floats faster; 16 is where the two meet. The scan of
#: every float vector of a layer, which the exact path still runs, was not
#: slower for it: 293 ms at 8 against 301 ms at 1024.
VEC_CHUNK_SIZE = 16

_LAYER_PARTITION = re.compile(r"\blayer\s+text\s+partition\s+key\b", re.IGNORECASE)
_BIT_COLUMN = re.compile(r"\bembedding_bit\s+bit\s*\[", re.IGNORECASE)
_FLOAT_COLUMN = re.compile(r"\bembedding\s+float\s*\[\s*(\d+)\s*\]", re.IGNORECASE)


class IndexUnavailable(RuntimeError):
    """De sqlite-vec-index kan op deze runtime niet betrouwbaar worden gebruikt."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)


def index_path() -> Path:
    return vault_root() / ".claude" / "kb-index.db"


_VEC0_PATH = None


def vec0_extension() -> str:
    """Pad naar de meegeleverde sqlite-vec loadable extension.

    Bewust find_spec in plaats van `import sqlite_vec`: het __init__ van dat
    pakket eindigt op `import numpy.typing` voor een optionele helper die wij
    nooit aanroepen. Gemeten met -X importtime op de deploy-interpreter kost dat
    355 ms, waarvan 319 ms numpy.typing -- betaald bij de eerste index-open van
    ELKE prompt. find_spec lokaliseert het pakket zonder het uit te voeren
    (0,6 ms) en numpy komt niet in sys.modules.

    Ontbreekt het pakket, dan is dit een ImportError, net als voorheen; alle
    bestaande `except Exception` rond connect/_open_ro degradeert dus
    ongewijzigd (stdlib-first).
    """
    global _VEC0_PATH
    if _VEC0_PATH is None:
        import importlib.util
        spec = importlib.util.find_spec("sqlite_vec")
        if spec is None or not spec.origin:
            raise ImportError("sqlite-vec is niet geinstalleerd")
        _VEC0_PATH = os.path.normpath(
            os.path.join(os.path.dirname(spec.origin), "vec0"))
    return _VEC0_PATH


def connect(path=None) -> sqlite3.Connection:
    p = str(path) if path is not None else str(index_path())
    if path is None:
        index_path().parent.mkdir(parents=True, exist_ok=True)
    conn = None
    extension_enabled = False
    try:
        conn = sqlite3.connect(p)
        if not hasattr(conn, "enable_load_extension") or not hasattr(conn, "load_extension"):
            raise IndexUnavailable(
                "extension_loading_unsupported",
                "Python sqlite3 heeft geen load_extension/on_enable_load_extension API",
            )
        conn.enable_load_extension(True)
        extension_enabled = True
        try:
            conn.load_extension(vec0_extension())
        except ImportError as exc:
            raise IndexUnavailable("sqlite_vec_missing", str(exc)) from exc
        except Exception as exc:
            raise IndexUnavailable(
                "vec0_unavailable",
                f"sqlite-vec kon niet worden geladen: {type(exc).__name__}: {exc}",
            ) from exc
        finally:
            if extension_enabled:
                try:
                    conn.enable_load_extension(False)
                except Exception:
                    extension_enabled = False
        conn.execute("PRAGMA journal_mode=WAL")
        return conn
    except IndexUnavailable:
        if conn is not None:
            conn.close()
        raise
    except Exception as exc:
        if conn is not None:
            conn.close()
        raise IndexUnavailable(
            "index_open_failed",
            f"index kon niet worden geopend: {type(exc).__name__}: {exc}",
        ) from exc


def layout_for(dim: int) -> int:
    """The layout a NEW vector table of this dimension gets: 3, or 2 when the
    dimension is no multiple of 8. vec_quantize_binary refuses such a vector
    ("requires vectors with a length divisible by 8"), so there would be
    nothing to put in the bit column."""
    return SCHEMA_VERSION if int(dim) % 8 == 0 else 2


def _vec_docs_ddl(dim: int, layout: "int | None" = None) -> str:
    """The vector table of layout 3 or 2 (``layout``; by default what a new
    table of this dimension gets). One place, so a new index and a migrated
    one cannot end up with different tables.

    The float column comes first. sqlite-vec numbers its chunk tables by
    vector column, and scripts/_corpus.py reads the first one,
    vec_docs_vector_chunks00, as float32.
    """
    dim = int(dim)
    if (layout_for(dim) if layout is None else layout) >= 3:
        return ("CREATE VIRTUAL TABLE IF NOT EXISTS vec_docs USING vec0("
                f"doc_id INTEGER PRIMARY KEY, layer TEXT PARTITION KEY, "
                f"embedding float[{dim}], embedding_bit bit[{dim}], "
                f"chunk_size={VEC_CHUNK_SIZE})")
    return ("CREATE VIRTUAL TABLE IF NOT EXISTS vec_docs USING vec0("
            f"doc_id INTEGER PRIMARY KEY, layer TEXT PARTITION KEY, "
            f"embedding float[{dim}])")


def _vec_docs_sql(conn: sqlite3.Connection) -> str:
    """The definition of the vector table as this index file stores it."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='vec_docs'").fetchone()
    return (row[0] or "") if row else ""


def vec_layout(conn: sqlite3.Connection) -> int:
    """Layout of this index file's vector table: 3, 2, 1, or 0 without the
    table.

    Read from the table's own definition, not from the meta stamp. The file
    outlives the code: CREATE ... IF NOT EXISTS keeps a table that an older
    version made, an index can be restored from a snapshot (embed-sweep.py),
    and kb-experience-index.db runs through the same ensure_schema. A stamp is
    a second source of truth that can disagree with the table; sqlite_master
    cannot. It costs one indexed read of an in-memory schema row (measured
    74 us on a fresh read-only connection, 29 us after that), and it works
    without the vec0 extension.
    """
    sql = _vec_docs_sql(conn)
    if not sql:
        return 0
    if not _LAYER_PARTITION.search(sql):
        return 1
    return 3 if _BIT_COLUMN.search(sql) else 2


def wanted_layout(conn: sqlite3.Connection) -> int:
    """The layout this index file's vector table should have: what a new
    table of its dimension gets (layout_for); 0 without the table. Lower
    than vec_layout() never; higher means a migration is still to run."""
    sql = _vec_docs_sql(conn)
    found = _FLOAT_COLUMN.search(sql)
    if not found:
        return 0
    return max(layout_for(int(found.group(1))), vec_layout(conn))


#: The insert of one vector, per layout. Layouts 2 and 3 name the layer: an
#: insert without it succeeds and lands in a NULL partition, where no search
#: for one layer ever looks. Layout 3 derives the bits from the same blob in
#: the same statement, so a float cannot be stored without its bits, or with
#: the bits of another vector. (sqlite-vec refuses an insert that leaves a
#: vector column out: that is what stops older code from writing into a
#: layout 3 table.)
_INSERT_VECTOR = {
    1: "INSERT INTO vec_docs(doc_id, embedding) VALUES (?, ?)",
    2: "INSERT INTO vec_docs(doc_id, layer, embedding) VALUES (?, ?, ?)",
    3: ("INSERT INTO vec_docs(doc_id, layer, embedding, embedding_bit) "
        "VALUES (?, ?, ?, vec_quantize_binary(?))"),
}


def _insert_vector(conn: sqlite3.Connection, layout: int, doc_id: int,
                   layer, blob: bytes) -> None:
    """Store one float vector (and on layout 3 its bits) in a table of the
    given layout. The row must not exist yet."""
    if layout >= 3:
        conn.execute(_INSERT_VECTOR[3], (doc_id, layer, blob, blob))
    elif layout == 2:
        conn.execute(_INSERT_VECTOR[2], (doc_id, layer, blob))
    else:
        conn.execute(_INSERT_VECTOR[1], (doc_id, blob))


def ensure_schema(conn: sqlite3.Connection, dim: int, embed_id: str) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS docs ("
        "doc_id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT UNIQUE, "
        "layer TEXT, status TEXT, hash TEXT, title TEXT, created TEXT)")
    # IF NOT EXISTS: an index made in an older layout keeps its table here. It
    # stays fully usable (upsert and search both ask vec_layout), and only
    # migrate_vec_layout() or a rebuild changes it.
    conn.execute(_vec_docs_ddl(dim))
    conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS fts_docs USING fts5(body)")
    # Provenance-sleutels per doc (TASK-88): voedt het bibliographic-coupling-
    # signaal. Eigen tabel (meerdere bronnen per doc), geen migratie nodig:
    # kb-index.db is een wegwerp-cache en ensure_schema draait bij elke build.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS doc_sources ("
        "doc_id INTEGER NOT NULL, source TEXT NOT NULL, "
        "PRIMARY KEY (doc_id, source))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_doc_sources_source "
                 "ON doc_sources(source)")
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('dim', ?)", (str(int(dim)),))
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('embed_id', ?)", (embed_id,))
    # The stamp says what the table IS, so it cannot contradict vec_layout().
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
                 (str(vec_layout(conn)),))
    conn.commit()


def meta_get(conn: sqlite3.Connection, key: str) -> "str | None":
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                 (key, str(value)))
    conn.commit()


def is_valid_for(conn: sqlite3.Connection, embed_id: str) -> bool:
    return meta_get(conn, "embed_id") == embed_id


def embed_mismatch(conn: sqlite3.Connection, live_id: str) -> "tuple | None":
    """(stored, live) when the index was built with a DIFFERENT embed backend
    than the live one; None when they match or the index carries no stamp.

    This is the condition under which recall_hits returns [] without a word —
    is_valid_for gates it silently. doctor.sh renders this tuple as a warning
    with the remedy, so a default flip without a migration (the v0.28.0
    8b -> 4b flip, TASK-182) is VISIBLE instead of just dark."""
    stored = meta_get(conn, "embed_id")
    if not stored or stored == live_id:
        return None
    return (stored, live_id)


def set_unit_norm(conn: sqlite3.Connection, ok: bool) -> None:
    """Markeer of de opgeslagen vectoren genormaliseerd zijn.

    Off de hot path gezet, bij het bouwen van de index: search() leidt de
    cosinus af uit de L2-afstand en die omrekening geldt alleen voor
    eenheidsvectoren. Zonder deze vlag past search() geen drempel toe, zodat
    een index van vóór deze wijziging zich onveranderd gedraagt."""
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('unit_norm', ?)",
                 ("1" if ok else "0",))


def unit(vector):
    """Normaliseer naar lengte 1. Nulvector blijft ongewijzigd.

    Vectoren worden GENORMALISEERD opgeslagen, om twee redenen. Ten eerste
    ordent vec0 op L2-afstand; voor eenheidsvectoren is die ordening identiek
    aan cosinus-ordening, wat is wat een semantische zoek wil. Ten tweede geldt
    dan cos = 1 - d^2/2, zodat search() een echte relevantiedrempel kan
    toepassen zonder een tweede, dure SQL-aanroep.

    De embeddings zelf komen ongenormaliseerd binnen (_embeddings.cosine
    normaliseert daarom bij het vergelijken); normaliseren gebeurt hier, op de
    schrijfweg, niet op de leesweg.
    """
    vals = [float(x) for x in vector]
    norm = math.sqrt(sum(x * x for x in vals))
    if norm == 0.0:
        return vals
    return [x / norm for x in vals]


def _serialize(vector):
    """Vector naar het float32-blob-formaat dat vec0 verwacht.

    Identiek aan sqlite_vec.serialize_float32, maar zonder het pakket te
    importeren -- zie vec0_extension() voor waarom dat 355 ms scheelt.
    """
    v = list(vector)
    return struct.pack("%sf" % len(v), *v)


def indexed_hash(conn: sqlite3.Connection, path: str) -> "str | None":
    row = conn.execute("SELECT hash FROM docs WHERE path=?", (path,)).fetchone()
    return row[0] if row else None


def count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT count(*) FROM docs").fetchone()[0]


def upsert(conn: sqlite3.Connection, *, path: str, layer: str, status: str,
           body: str, vector, file_hash: str, title: str = "",
           created: str = "", sources=()) -> int:
    """Insert/replace een doc over docs+fts_docs+vec_docs onder één doc_id.

    ``sources``: provenance-sleutels (TASK-88); delete+insert onder hetzelfde
    doc_id, zelfde patroon als fts/vec. Leeg = geen rijen (en dat betekent
    "geen herkomst", niet "onbekend" — de dekkingsteller in doctor toont het).
    """
    row = conn.execute("SELECT doc_id FROM docs WHERE path=?", (path,)).fetchone()
    if row:
        doc_id = row[0]
        conn.execute(
            "UPDATE docs SET layer=?, status=?, hash=?, title=?, created=? WHERE doc_id=?",
            (layer, status, file_hash, title, created, doc_id))
        conn.execute("DELETE FROM fts_docs WHERE rowid=?", (doc_id,))
        conn.execute("DELETE FROM vec_docs WHERE doc_id=?", (doc_id,))
        conn.execute("DELETE FROM doc_sources WHERE doc_id=?", (doc_id,))
    else:
        cur = conn.execute(
            "INSERT INTO docs(path, layer, status, hash, title, created) "
            "VALUES (?,?,?,?,?,?)", (path, layer, status, file_hash, title, created))
        doc_id = cur.lastrowid
    conn.execute("INSERT INTO fts_docs(rowid, body) VALUES (?, ?)", (doc_id, body))
    # The statement depends on the table this file has (see _INSERT_VECTOR):
    # layouts 2 and 3 file the vector under its layer, layout 3 stores its
    # bits with it. The delete above took both away on every layout.
    _insert_vector(conn, vec_layout(conn), doc_id, layer, _serialize(unit(vector)))
    for s in sources or ():
        conn.execute("INSERT OR IGNORE INTO doc_sources(doc_id, source) VALUES (?, ?)",
                     (doc_id, str(s)))
    conn.commit()
    return doc_id


def sources_for(conn: sqlite3.Connection, doc_ids) -> dict:
    """{doc_id: set(bron-sleutels)} in één batch-query.

    Fail-soft: een oude index zonder doc_sources-tabel (of welke sqlite-fout
    dan ook) geeft {} — het coupling-signaal degradeert dan naar neutraal.
    """
    ids = [int(d) for d in doc_ids]
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    try:
        rows = conn.execute(
            f"SELECT doc_id, source FROM doc_sources WHERE doc_id IN ({placeholders})",
            ids).fetchall()
    except sqlite3.Error:
        return {}
    out: dict = {}
    for doc_id, source in rows:
        out.setdefault(int(doc_id), set()).add(source)
    return out


def prune(conn: sqlite3.Connection, keep_paths: set, layers=None) -> int:
    """Remove indexed documents that are no longer on disk.

    ``layers`` limits the judgement to the layers the caller actually looked at.
    Without it, a layer that was not collected has an empty keep-set, and every
    one of its documents reads as deleted.

    That is not hypothetical. The settings toggles gate collection per layer, so
    turning one off used to empty that layer out of the index on the next run:
    `embed_index=false` removed 199 wiki documents, `memory_capture=false` the
    remaining 1508, leaving a 23 MB file with zero rows. Retrieval then returned
    nothing relevant, with no notice and no log line, and three eval arms scored
    0.016 / 0.000 / 0.000 before anyone suspected the index rather than the
    experiment (TASK-136).

    "Do not index new or changed files" and "consider these files deleted" are
    different instructions and must not share a code path.
    """
    rows = conn.execute("SELECT doc_id, path, layer FROM docs").fetchall()
    if layers is not None:
        layers = set(layers)
        rows = [(d, p, l) for (d, p, l) in rows if l in layers]
    gone = [(d, p) for (d, p, _l) in rows if p not in keep_paths]
    for doc_id, _ in gone:
        conn.execute("DELETE FROM docs WHERE doc_id=?", (doc_id,))
        conn.execute("DELETE FROM fts_docs WHERE rowid=?", (doc_id,))
        conn.execute("DELETE FROM vec_docs WHERE doc_id=?", (doc_id,))
        try:
            conn.execute("DELETE FROM doc_sources WHERE doc_id=?", (doc_id,))
        except sqlite3.Error:
            pass  # oude index zonder doc_sources-tabel
    conn.commit()
    return len(gone)


# --- an older layout -> the current one ---------------------------------------
#
# From layout 1 or 2 to layout 3 (to layout 2 for an index whose dimension
# cannot carry bits, see layout_for). In place, in ONE transaction, and
# without the embed backend.
#
# In place, because the file cannot be swapped: on Windows neither unlink nor
# os.replace works while a reader holds the index (WinError 32 / 5), and the
# prompt hook and the MCP server are readers. A replaced file next to a
# leftover -wal is worse still: SQLite replays the old log onto the new file.
#
# One transaction, because the old table is dropped on the way. In WAL mode a
# reader keeps seeing the last committed state, so until the commit every
# prompt reads the old table, whole, and after it the new one. A process that
# is killed halfway (the index worker stops a job after 300 s) leaves nothing
# behind: the log is discarded and the next run starts again.
#
# Without the backend, because the vectors are already here. They are copied
# byte for byte, so nothing is embedded, normalised or rounded again, and the
# bits of layout 3 are derived from the copied floats by sqlite-vec itself.

#: Page cache for the migrating connection, in KiB. This is the whole
#: difference between minutes and seconds. vec0 keeps 1024 vectors in one blob
#: (10 MB at 2560 dimensions) and reaches a vector by walking that blob's page
#: chain from the start, for every row read and every row written. With
#: SQLite's default cache of 2 MB the chain never fits and each walk goes back
#: to the file: measured on a synthetic index of 12,829 vectors of 2560
#: dimensions, 215 s for the copy out and back in. With 16 MiB or more: 12-13 s.
MIGRATE_CACHE_KIB = 65536

#: How many written vectors are read back and compared with the copy.
MIGRATE_SAMPLE = 32

#: Emptying the log after the migration: how often it is tried while a reader
#: still reads from the log, and the pause in between, in seconds. Each try
#: also waits the connection's own busy timeout.
MIGRATE_CHECKPOINT_TRIES = 3
MIGRATE_CHECKPOINT_PAUSE = 0.5

#: A log larger than this at the start of an index run was left behind by a
#: writer that could not empty it; the run empties it (build-kb-index.py). An
#: ordinary incremental run writes far less than this.
LOG_LEFTOVER_BYTES = 8 * 1024 * 1024


def _evenly(ids: list, n: int) -> list:
    """About n ids spread over the whole list, first and last included."""
    if len(ids) <= n:
        return list(ids)
    step = max(1, len(ids) // n)
    return sorted(set(ids[::step]) | {ids[-1]})


def empty_log(conn: sqlite3.Connection, tries: int = 1, pause: float = 0.0) -> bool:
    """Write the write-ahead log back into the index file and cut it to zero
    bytes. True when the log is empty afterwards (or the file has none).

    A log is normally emptied when the last connection closes. A writer that
    is not the last one, because a prompt hook or the MCP server holds the
    file, leaves it behind, and a read-only reader cannot remove it: every
    open of the index then reads the whole log through first. After a write
    the size of the index that is paid on every prompt.

    It cannot be done past a reader that is in the middle of a read from the
    log; that is tried ``tries`` times and then left for the next writer.
    """
    for attempt in range(max(int(tries), 1)):
        if attempt:
            time.sleep(pause)
        try:
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        except sqlite3.Error:
            continue
        if row and not row[0]:
            return True
    return False


def migrate_vec_layout(conn: sqlite3.Connection, progress=None) -> "dict | None":
    """Bring a vector table of an older layout to the layout it should have:
    layout 3, or layout 2 when its dimension cannot carry bits (layout_for).
    None when there is nothing to do (already there, or no vector table).

    ``conn`` is a read-write connection (connect()). ``progress`` is an
    optional factory ``progress(total)`` giving a context manager with
    ``step()``, called once per vector written (see _progress.Progress).

    Returns {"from_layout", "layout", "vectors", "orphans", "layers",
    "seconds", "log_emptied"}: the layout it was and the one it is now,
    vectors written, vectors left out because no doc refers to them, the count
    per layer, how long it took, and whether the write-ahead log could be
    emptied afterwards (see empty_log; False is not a failure of the
    migration). Raises, with the old table untouched, when the counts do not
    add up, a vector reads back differently, or its bits are not the bits of
    that vector.

    Every vector is filed under the layer of its document. A layout 2 table
    that older code wrote into without naming the layer (misfiled_vectors) is
    put right on the way.
    """
    layout = vec_layout(conn)
    if not layout or layout >= SCHEMA_VERSION:
        return None
    started = time.monotonic()
    sql = _vec_docs_sql(conn)
    found = _FLOAT_COLUMN.search(sql)
    if not found:
        raise IndexUnavailable("schema_error",
                               f"vec_docs has no embedding float[N] column: {sql}")
    dim = int(found.group(1))
    target = layout_for(dim)
    if layout >= target:
        return None
    conn.commit()
    cache_before = conn.execute("PRAGMA cache_size").fetchone()[0]
    conn.execute(f"PRAGMA cache_size=-{MIGRATE_CACHE_KIB}")
    try:
        # IMMEDIATE: take the write lock now. Another writer on the index
        # (the sweep) makes this raise after the busy timeout, before anything
        # was touched.
        conn.execute("BEGIN IMMEDIATE")
        # Out of the old table. Everything goes through the vec0 table itself,
        # never through its chunk tables: those are sqlite-vec internals.
        conn.execute("DROP TABLE IF EXISTS temp.kb_vec_migrate")
        conn.execute("CREATE TEMP TABLE kb_vec_migrate "
                     "(doc_id INTEGER PRIMARY KEY, embedding BLOB)")
        conn.execute("INSERT INTO temp.kb_vec_migrate(doc_id, embedding) "
                     "SELECT doc_id, embedding FROM vec_docs")
        total = conn.execute("SELECT count(*) FROM vec_docs").fetchone()[0]
        copied, damaged = conn.execute(
            "SELECT count(*), sum(embedding IS NULL OR length(embedding) != ?) "
            "FROM temp.kb_vec_migrate", (dim * 4,)).fetchone()
        if copied != total or damaged:
            raise IndexUnavailable(
                "migration_failed",
                f"copied {copied} of {total} vectors, {damaged or 0} of the wrong size")

        conn.execute("DROP TABLE vec_docs")
        conn.execute(_vec_docs_ddl(dim, target))
        layers = [r[0] for r in conn.execute(
            "SELECT DISTINCT layer FROM docs ORDER BY layer")]
        expected = conn.execute(
            "SELECT count(*) FROM temp.kb_vec_migrate m "
            "JOIN docs d ON d.doc_id = m.doc_id").fetchone()[0]
        per_layer: dict = {}
        written_ids: list = []
        tracker = progress(expected) if progress is not None else None
        if tracker is not None:
            tracker.__enter__()
        try:
            for layer in layers:
                # docs drives the join, so the rows come in doc_id order
                # without a sort over megabytes of vectors.
                rows = conn.execute(
                    "SELECT m.doc_id, m.embedding FROM docs d "
                    "CROSS JOIN temp.kb_vec_migrate m ON m.doc_id = d.doc_id "
                    "WHERE d.layer IS ? ORDER BY d.doc_id", (layer,))
                for doc_id, blob in rows:
                    _insert_vector(conn, target, doc_id, layer, blob)
                    per_layer[layer] = per_layer.get(layer, 0) + 1
                    written_ids.append(doc_id)
                    if tracker is not None:
                        tracker.step()
        finally:
            if tracker is not None:
                tracker.__exit__(None, None, None)

        # Into the new table: all of them, and a sample read back bit for bit.
        written = conn.execute("SELECT count(*) FROM vec_docs").fetchone()[0]
        if written != expected:
            raise IndexUnavailable(
                "migration_failed",
                f"{written} vectors written where {expected} were expected")
        read_back = ("SELECT embedding, embedding_bit = vec_quantize_binary(embedding) "
                     "FROM vec_docs WHERE doc_id = ?" if target >= 3 else
                     "SELECT embedding, 1 FROM vec_docs WHERE doc_id = ?")
        for doc_id in _evenly(written_ids, MIGRATE_SAMPLE):
            kept = conn.execute("SELECT embedding FROM temp.kb_vec_migrate "
                                "WHERE doc_id = ?", (doc_id,)).fetchone()
            now = conn.execute(read_back, (doc_id,)).fetchone()
            if not now or bytes(now[0]) != bytes(kept[0]):
                raise IndexUnavailable(
                    "migration_failed", f"vector of doc {doc_id} changed on the way")
            if not now[1]:
                raise IndexUnavailable(
                    "migration_failed",
                    f"the bit vector of doc {doc_id} is not that of its float vector")
        conn.execute("DROP TABLE temp.kb_vec_migrate")
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
                     (str(target),))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.execute(f"PRAGMA cache_size={int(cache_before)}")
    # The whole vector table went through the log. Empty it now: this
    # connection may not be the last one to close.
    emptied = empty_log(conn, MIGRATE_CHECKPOINT_TRIES, MIGRATE_CHECKPOINT_PAUSE)
    return {"from_layout": layout, "layout": target,
            "vectors": written, "orphans": total - written,
            "layers": {str(k): v for k, v in per_layer.items()},
            "seconds": time.monotonic() - started, "log_emptied": emptied}


def misfiled_vectors(conn: sqlite3.Connection) -> list:
    """[(doc_id, layer)] for every vector of a layout 2 or 3 table that is
    not filed under the layer of its document; ``layer`` is where it belongs.

    upsert() cannot cause this. On layout 2, code from before layout 2 can:
    its insert names no layer, succeeds, and leaves the vector in a partition
    of its own (NULL). A search over every layer still reads it; a search for
    one layer, which is what the prompt hook runs, never does. It happens when
    the tooling is rolled back after the migration, when an older checkout
    runs against the same vault, or when an old builder is still writing while
    the migration commits. On layout 3 older code cannot do it, because its
    insert is refused (see _INSERT_VECTOR); the check stays for a row written
    any other way.

    One scan of the vector table's ids and layers, no vector is read: measured
    145 ms on 12,829 vectors, the same at 64 and at 512 dimensions. For the
    index run, not for the prompt.
    """
    if vec_layout(conn) < 2:
        return []
    return conn.execute(
        "SELECT v.doc_id, d.layer FROM vec_docs v "
        "JOIN docs d ON d.doc_id = v.doc_id "
        "WHERE v.layer IS NOT d.layer ORDER BY v.doc_id").fetchall()


def repair_vec_layers(conn: sqlite3.Connection) -> int:
    """File every misfiled vector under the layer of its document; returns how
    many were moved (see misfiled_vectors).

    A partition key cannot be updated in place, so each vector is taken out
    and put back, byte for byte, in one transaction: all of them or none. On
    layout 3 its bits are derived again from the same float vector.
    """
    if not misfiled_vectors(conn):
        return 0
    conn.commit()
    try:
        conn.execute("BEGIN IMMEDIATE")
        # Again under the write lock: another builder may have moved a document
        # or migrated the table since the check above.
        rows, layout = misfiled_vectors(conn), vec_layout(conn)
        for doc_id, layer in rows:
            blob = bytes(conn.execute(
                "SELECT embedding FROM vec_docs WHERE doc_id = ?", (doc_id,)).fetchone()[0])
            conn.execute("DELETE FROM vec_docs WHERE doc_id = ?", (doc_id,))
            _insert_vector(conn, layout, doc_id, layer, blob)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return len(rows)


def fts_expr(query_text: str) -> str:
    """FTS5 MATCH-expressie uit vrije tekst. Leeg = niets te zoeken.

    Eén bouwer voor zowel de poort (kb-recall.has_fts_match) als de ranking in
    search(). Die gebruikten verschillende expressies: search() gaf de RUWE
    prompt door, en FTS5 leest `?`, `/`, `+` en `"` als syntax. Het resultaat
    was een OperationalError die stil werd ingeslikt, waardoor de FTS-helft van
    de fusie bij precies de prompts wegviel die leestekens bevatten.

    Tokens van >= 4 tekens, ge-OR'd: stopwoorden en losse leestekens leveren
    geen vals signaal.
    """
    tokens = re.findall(r"[\w]{4,}", (query_text or "").lower())
    return " OR ".join(tokens)


def _cosine_from_l2(distance: float) -> float:
    """Cosinus uit de L2-afstand die vec0 al teruggeeft.

    Voor genormaliseerde vectoren geldt |a-b|^2 = 2 - 2*cos, dus
    cos = 1 - d^2/2. Dat is gratis: de afstand komt uit dezelfde KNN-query en
    werd tot nu toe weggegooid. Het alternatief -- vec_distance_cosine als
    aparte SQL-aanroep -- kost 118 ms per aanroep en tweemaal dat per prompt,
    op de weg die sub-seconde hoort te zijn.
    """
    return 1.0 - (distance * distance) / 2.0


def _rrf(rank_lists, k_const: int = 60) -> dict:
    """Reciprocal Rank Fusion: doc_id -> gefuseerde score (hoger = beter)."""
    scores: dict = {}
    for ranking in rank_lists:
        for rank, doc_id in enumerate(ranking):
            scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k_const + rank)
    return scores


#: Armgewichten voor fusion="minmax" (TASK-203). Vector draagt het meeste:
#: TASK-128 mat de armen op wiki "close", maar de vector-arm blijft de
#: sterkste; de eval (AC#5/#6) is wat deze waarden mag verschuiven.
MINMAX_W_VEC = 0.7
MINMAX_W_FTS = 0.3


def _minmax(values: dict) -> dict:
    """Min-max binnen de pool -> [0,1]. Een pool van 1 of met nul spreiding
    krijgt overal 1.0 (beste-van-de-pool), nooit een deling door nul."""
    if not values:
        return {}
    lo, hi = min(values.values()), max(values.values())
    if hi - lo <= 0:
        return {k: 1.0 for k in values}
    return {k: (v - lo) / (hi - lo) for k, v in values.items()}


#: Candidate pool of a single-layer search on an index of layout 2 or 3: the
#: nearest documents of the layer, this many. Both the vector arm and the
#: lexical arm are cut at it. LAYER_POOL_FLOOR is the pool of every layer that
#: LAYER_POOLS below does not name: the memory layer.
#:
#: The pool decides more than cost. "minmax" scales every score between the
#: best and the worst candidate, and "rrf" ranks within it, so another pool is
#: another scoring: change it only with kb-eval next to it. ``KB_LAYER_POOL``
#: in the environment, or ``pool=`` on search(), sets it for a measurement.
#:
#: For the same reason the pool does NOT grow with k. Up to 20 hits every
#: search of a layer scores in the same 20 candidates, so the first three of a
#: search for eight are the three of a search for three, and kb-eval (5 hits)
#: measures the scoring the prompt hook (retrieve_top_n, 3 by default) injects
#: from. Only a search for more hits than the pool holds gets a pool of k, and
#: with it another scale.
LAYER_POOL_FLOOR = 20

#: The pool of a layer that does not take LAYER_POOL_FLOOR, by decision on a
#: measurement: kb-eval on 1553 labelled questions of a real vault (619 wiki
#: and 12,210 memory documents, 2560 dimensions), k=5 and a re-run at k=3.
#:
#: - wiki: the whole layer. VEC0_MAX_K is the most one KNN may ask, and a KNN
#:   inside a partition returns the layer when the layer is smaller, so this
#:   is "every article", up to 4096. With the pool of 20 the wiki layer lost 4
#:   questions and gained 1 at hit@1 against v0.41.0, and injected 51 articles
#:   that only the keyword arm had found, without a cosine, every one of them
#:   of a true cosine below 0.50. With the whole layer: 1 gained, none lost at
#:   hit@1, hit@3 the same, no such article, about 12 ms more per search.
#:   Such a pool is never served from the bit shortlist (SHORTLIST_PER_POOL),
#:   so the wiki layer scans its floats on every layout, also above
#:   SHORTLIST_MIN_LAYER.
#: - memory (not in the table): the floor of 20. The same results as v0.41.0
#:   on 1224 of 1224 questions; a pool of 4096 returned the same lists, cost
#:   about 91 ms more and would turn the bit shortlist off.
LAYER_POOLS = {"wiki": VEC0_MAX_K}


def layer_pool(k: int, layer: "str | None" = None) -> int:
    """How many candidates a single-layer search takes from its layer: the
    layer's own default (LAYER_POOLS, else LAYER_POOL_FLOOR), or
    ``KB_LAYER_POOL`` for every layer when that is a whole number above 0;
    never fewer than the k hits asked, never more than VEC0_MAX_K."""
    pool = LAYER_POOLS.get(layer, LAYER_POOL_FLOOR)
    raw = os.environ.get("KB_LAYER_POOL", "")
    if raw:
        try:
            if int(raw) > 0:
                pool = int(raw)
        except ValueError:
            pass  # not a number: the default
    return min(max(pool, int(k), 1), VEC0_MAX_K)


def _single_layer(layers) -> "str | None":
    """The layer, when the caller asked for exactly one; otherwise None."""
    if layers is None or isinstance(layers, str):
        return None
    names = set(layers)
    if len(names) != 1:
        return None
    name = next(iter(names))
    return name if isinstance(name, str) else None


#: How many documents of a layer a single-layer search on a layout 3 index
#: takes by their bits before it reads an exact distance (see _knn_shortlist).
#:
#: Measured before this was built, on 1553 labelled questions against a real
#: index of 619 wiki and 12,210 memory documents at 2560 dimensions: with 200
#: the five best hits were those of the exact search on every question, and
#: the farthest any of the exact three best stood in the order of the bits was
#: place 43 (wiki) and 59 (memory). It is a margin on a measurement, not a
#: guarantee: see the limit in _knn_shortlist.
#:
#: ``KB_LAYER_SHORTLIST`` in the environment sets another size, and 0 turns
#: the shortlist off, so that every single-layer search scans the floats of
#: its layer again, as on layout 2.
LAYER_SHORTLIST = 200

#: The shortlist is used only in the setting it was measured in: vectors of
#: at least SHORTLIST_MIN_DIM dimensions, a shortlist of at least
#: SHORTLIST_PER_POOL times the pool, and a layer with room for more than
#: SHORTLIST_MIN_LAYER vectors. Outside it a single-layer search scans the
#: floats of its layer, as on layout 2: slower on a large layer, and exact.
#:
#: The fewest dimensions. A bit says on which side of zero one dimension
#: lies, so the order of the bits follows the order of the distances better
#: the more dimensions there are, and the 200 was measured at 2560. Offline,
#: with the same 2560-dimensional vectors cut to their first d dimensions and
#: normalised again (a stand-in for a shorter model, not a measurement of
#: one), 306 labelled questions on the memory layer of 12,210 documents: the
#: exact three best were all among the 200 nearest by bits for 306 questions
#: at 2560 dimensions (farthest place 52) and at 1536 (place 193, next to the
#: edge), for 305 at 1024 (place 745), 302 at 768, 282 at 512. The exact five
#: best: 306, 305, 298, 293, 253. An index of fewer dimensions keeps its bits
#: (layout 3) and does not use them.
SHORTLIST_MIN_DIM = 2560

#: How many times the pool the shortlist must be. The 200 was measured for the
#: pool of 20 (LAYER_POOL_FLOOR), ten for one, and a larger pool reaches
#: farther down the order of the bits than the shortlist goes. On the real
#: index, 102 questions on the memory layer, the shortlist of 200 held the
#: whole exact pool of 20 for 96 questions, of 50 for 61, of 100 for 10 and
#: of 200 for none (on average 74% of it). So a pool is served from the
#: shortlist only when the shortlist is at least this many times as large;
#: any other pool is read by scanning the floats of the layer. That covers
#: the wiki layer, whose pool is the whole layer (LAYER_POOLS),
#: ``KB_LAYER_POOL`` above 20, a k above 20 (scripts/dev/rerank-ceiling.py
#: and rank-factors.py ask the memory layer for 50 hits), ``pool=`` on
#: search() and a ``KB_LAYER_SHORTLIST`` below 200. To serve a larger pool
#: from the bits, set the shortlist to ten times that pool.
SHORTLIST_PER_POOL = 10

#: The smallest layer: only a layer with room for MORE vectors than this is
#: searched through the bits (_layer_slots). Reading 200 float vectors one by
#: one costs a fixed 30-odd ms, whatever the size of the layer; scanning the
#: floats of the layer costs about 0.02 ms a vector. Below the point where
#: the two meet the scan is faster, and it is exact, so nothing is given up
#: for it. Measured in fresh processes, one search each, median of 10, on the
#: 12,829 real vectors of 2560 dimensions filed as layers of several sizes
#: (shortlist against scan, on a machine that was busy with something else):
#:
#:      619 documents   32 ms   18 ms
#:     1000             37 ms   27 ms
#:     1500             38 ms   37 ms
#:     2000             42 ms   46 ms
#:     2500             46 ms   56 ms
#:     3000             46 ms   67 ms
#:
#: The fixed cost includes one pass over the ids of the whole table, so the
#: meeting point moves up a little as the index grows; 2000 is where the
#: shortlist had begun to win on this one.
SHORTLIST_MIN_LAYER = 2000


def layer_shortlist() -> int:
    """The shortlist size in force: LAYER_SHORTLIST, or ``KB_LAYER_SHORTLIST``
    when that is a whole number of 0 or more (0 = no shortlist). Never above
    what one sqlite-vec KNN can return."""
    size = LAYER_SHORTLIST
    raw = os.environ.get("KB_LAYER_SHORTLIST", "")
    if raw.strip():
        try:
            if int(raw) >= 0:
                size = int(raw)
        except ValueError:
            pass  # not a number: the default
    return min(size, VEC0_MAX_K)


def _knn(conn: sqlite3.Connection, blob: bytes, pool: int,
         layer: "str | None" = None) -> list:
    """The vector arm: brute-force vec0 KNN, (doc_id, L2 distance) rows.

    With ``layer`` the scan stays inside that layer's partition (layout 2 and
    up: an older table has no such column). Without it every stored vector
    is read, on any layout.
    """
    if layer is None:
        return conn.execute(
            "SELECT doc_id, distance FROM vec_docs WHERE embedding MATCH ? "
            "ORDER BY distance LIMIT ?",
            (blob, pool)).fetchall()
    return conn.execute(
        "SELECT doc_id, distance FROM vec_docs WHERE embedding MATCH ? "
        "AND layer = ? ORDER BY distance LIMIT ?",
        (blob, layer, pool)).fetchall()


def _layer_slots(conn: sqlite3.Connection, layer: str) -> int:
    """How many vectors the layer's part of a layout 2 or 3 vector table has
    room for: its documents, rounded up to whole chunks. After deletions it
    can be more: sqlite-vec 0.1.9 drops a chunk that is left empty, and a
    place freed in a chunk that still holds vectors stays counted (seen: 10
    vectors left of 100 gave 32). 0 for a layer without vectors, and 0 when
    it cannot be read.

    This is what a scan of the layer walks through, so it is the size that
    decides between the scan and the shortlist (SHORTLIST_MIN_LAYER).

    Read from ``vec_docs_chunks``, sqlite-vec's own list of chunks, as
    scripts/_corpus.py reads its vector chunks: that table is internal to
    sqlite-vec (pinned in requirements.txt). It is read here because nothing
    else answers the question at this price: 0.1 ms, measured on 12,829
    vectors in 803 chunks, where counting the layer's rows in ``docs``, which
    has no index on layer, took 5 to 8 ms for the small layer. Nothing
    depends on it but the choice between two ways to the same hits: should
    the table not be there or look different, the answer is 0 and the search
    scans the floats, which is exact. tests/test_bit_shortlist.py checks the
    number against ``docs`` and fails when the shortlist is never used.
    """
    try:
        row = conn.execute(
            "SELECT sum(size) FROM vec_docs_chunks WHERE partition00 = ?",
            (layer,)).fetchone()
    except sqlite3.Error:
        return 0
    return int(row[0] or 0) if row else 0


def _knn_shortlist(conn: sqlite3.Connection, blob: bytes, pool: int,
                   layer: str, shortlist: int) -> list:
    """The vector arm of one layer on a layout 3 index, without reading every
    float vector of it: (doc_id, L2 distance) rows, the same shape, the same
    distances and the same order as _knn(conn, blob, pool, layer).

    Two statements:

      1. the ``shortlist`` documents of the layer whose bit vector is nearest
         to the bits of the query (Hamming distance; sqlite-vec scans 1 bit
         per dimension instead of a float, 32 times less to read);
      2. the exact distance of those documents, from their float vectors.
         This is the same function over the same stored floats as the KNN's
         own ``distance``, so a document has the same distance to the last
         bit whichever way it was found.

    Statement 2 is not 200 lookups. sqlite-vec answers ``doc_id IN (...)``
    by walking the ids of the whole table, every layer of it (query plan
    ``SCAN vec_docs VIRTUAL TABLE INDEX 0:1``), and reads the float vector
    only of the ids in the list. That walk is a fixed part of every
    shortlisted search and grows with the index, not with the layer: about
    12 ms on 12,829 documents. It is one reason a small layer is scanned
    instead (SHORTLIST_MIN_LAYER). Neither ``AND layer = ?`` (same plan) nor
    200 statements with ``doc_id = ?``, which sqlite-vec does answer as a
    lookup, was faster on that index: 58 and 64 ms against 55 ms for the
    same 200 documents, medians of 41 queries on a busy machine.

    The nearest ``pool`` of them are returned.

    Unless two of them are at exactly the same distance, or the last of them
    and the first one left out are (copies of one vector, or the rare pair of
    different vectors whose float32 distances coincide). The order among
    those is sqlite-vec's own and cannot be derived from the distances, so
    the pool is then read by _knn after all: one float scan of the layer, for
    that query only, and the order is the float scan's because it is the
    float scan.

    THE LIMIT. A document can only be returned when it is in the shortlist. A
    document that is near the query but whose bits differ from the query's in
    more places than those of ``shortlist`` other documents of the layer is
    not found, and the pool is filled with the next ones. With the pool at 20
    and the shortlist at 200 that takes a document among the 20 nearest by
    distance that is not among the 200 nearest by bits. The larger the pool
    is next to the shortlist, the more often that happens, so search() calls
    this only with a shortlist of at least SHORTLIST_PER_POOL times the pool
    and reads any other pool with _knn.
    """
    ids = [row[0] for row in conn.execute(
        "SELECT doc_id FROM vec_docs WHERE embedding_bit MATCH vec_quantize_binary(?) "
        "AND layer = ? ORDER BY distance LIMIT ?", (blob, layer, shortlist))]
    if not ids:
        return []
    # The ids are integers out of the index itself, so they are written into
    # the statement: 200 bound parameters would buy nothing.
    rows = conn.execute(
        "SELECT doc_id, vec_distance_L2(embedding, ?) FROM vec_docs "
        f"WHERE doc_id IN ({','.join(str(int(i)) for i in ids)})", (blob,)).fetchall()
    rows.sort(key=lambda row: row[1])
    head = rows[:pool + 1]
    if any(a[1] == b[1] for a, b in zip(head, head[1:])):
        return _knn(conn, blob, pool, layer)
    return rows[:pool]


class SearchMemo:
    """What several search() calls on ONE connection may compute once.

    The prompt hook searches the same index twice with the same query vector,
    once per layer. What search() reads that does not depend on the statuses,
    the floor or the fusion mode is kept here: the table layout, the document
    count, the size of a layer, the unit_norm flag, and the KNN rows.

    What that saves depends on the layout of the index. On layout 1 the KNN
    has no layer filter, so the wiki search and the memory search ask the very
    same question and the second one skips the scan (the expensive part: every
    stored vector is read). On layout 2 and 3 each layer has a scan of its
    own, and the memo saves the repeated stamps and any repeated search.

    The result cannot differ from a search without a memo, by construction:

      - KNN rows are kept per (query blob, pool, layer, shortlist). The pool is
        the LIMIT, and it depends on k; a search with another k, another query
        vector, another layer or another shortlist size (0 for the float scan)
        runs its own KNN and never reads rows of a query it did not ask.
      - The memo holds its connection and search() refuses a memo of another
        one, so rows of one database never answer a query on another.

    One memo lives as long as its connection is used for one prompt. It is
    not a cache across prompts and holds no document that was not just read.
    """

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self._total = None
        self._layout = None
        self._meta: dict = {}
        self._slots: dict = {}
        self._knn: dict = {}

    def layout(self) -> int:
        if self._layout is None:
            self._layout = vec_layout(self.conn)
        return self._layout

    def total(self) -> int:
        if self._total is None:
            self._total = count(self.conn)
        return self._total

    def meta(self, key: str) -> "str | None":
        if key not in self._meta:
            self._meta[key] = meta_get(self.conn, key)
        return self._meta[key]

    def layer_slots(self, layer: str) -> int:
        if layer not in self._slots:
            self._slots[layer] = _layer_slots(self.conn, layer)
        return self._slots[layer]

    def knn(self, blob: bytes, pool: int, layer: "str | None" = None,
            shortlist: int = 0) -> list:
        """The vector arm's rows: the float scan, or with ``shortlist`` the
        bit shortlist of that size (see _knn_shortlist)."""
        key = (blob, pool, layer, shortlist)
        if key not in self._knn:
            self._knn[key] = (
                _knn_shortlist(self.conn, blob, pool, layer, shortlist) if shortlist
                else _knn(self.conn, blob, pool, layer))
        return self._knn[key]


def search(conn: sqlite3.Connection, *, query_vector, query_text: str = "",
           k: int = 8, layers=None, statuses=("current",), min_cos: float = 0.0,
           fusion: str = "rrf", memo: "SearchMemo | None" = None,
           pool: "int | None" = None) -> list:
    """Hybride zoek: vec0 KNN + FTS5, gefuseerd met RRF.

    `min_cos` is een relevantie-ondergrens op de COSINUS, niet op de
    RRF-score -- die laatste is een rangnummer-artefact en zegt niets over
    inhoudelijke gelijkenis. De drempel geldt alleen wanneer de index als
    genormaliseerd is gemarkeerd (`meta['unit_norm']`); anders klopt de
    afstand-naar-cosinus-omrekening niet en houden we het bestaande gedrag.
    Een document dat door FTS gevonden is passeert altijd: een letterlijke
    trefwoordtreffer is een eigenstandig relevantiesignaal.

    ``fusion`` (TASK-203) kiest de relevantieterm die de score draagt:

      - "rrf" (default): ongewijzigd. 1/(60+rank), top-8-spreiding 1.12x --
        het rangartefact dat de metadata-multipliers (tot 5.68x) liet
        domineren.
      - "cos": de rauwe cosinus als score. Voor de een-armige memory-laag:
        niets nieuws berekend, niets gefuseerd -- de term met de echte
        gradient (gemeten p50 1.25x over echte pools) stopt met weggegooid
        worden.
      - "minmax": gewogen min-max-fusie voor het twee-armige wiki-pad. Elke
        arm wordt BINNEN de pool genormaliseerd, gewogen, en de gewichten
        hernormaliseren op de armen die daadwerkelijk vuurden -- een query
        zonder trefwoordtreffers wordt niet omlaag geschaald. Intra-query
        relatief, nooit cross-query gekalibreerd: de beste treffer van elke
        pool landt bij 1.0, ook voor een off-topic vraag. Daarom blijft
        ``min_cos`` in ELKE modus op de rauwe cosinus drempelen en mag geen
        genormaliseerde score ooit een gate worden.

    ``memo`` (optional, see SearchMemo) lets a caller that searches the same
    connection more than once reuse the table layout, the document count, the
    size of a layer, the unit_norm flag and the KNN rows. None, the default, runs every statement
    itself. The rows returned are the same either way.

    ONE layer or several. On an index of layout 2 or 3 (vectors stored per
    layer, see SCHEMA_VERSION) a search that names exactly one layer stays
    inside it:

      - the KNN reads that layer's partition only, and takes
        layer_pool(k, layer) candidates from it, never fewer than k. The
        default differs per layer (LAYER_POOLS, measured with kb-eval):
        the wiki layer takes the whole layer (4096, which a partition of
        fewer articles answers with all of them), every other layer 20 for
        every k up to 20. ``KB_LAYER_POOL`` in the environment, a whole
        number above 0, sets the pool of every layer at once (as evaluation
        scripts set it); ``pool`` on the call overrides both. A pool over the
        whole corpus is no longer needed to keep a small layer from being
        crowded out by a large one (TASK-10): nothing else is in the scan.
      - on layout 3 those candidates can come from the bit vectors: the
        layer_shortlist() documents (200) nearest by bits, of which the exact
        distance is then read, and the nearest of those fill the pool (see
        _knn_shortlist, and the limit described there). The hits are those of
        the float scan whenever the pool's true candidates are among those
        200. That way is taken only in the setting it was measured in:

          * vectors of at least SHORTLIST_MIN_DIM (2560) dimensions;
          * a layer with room for more than SHORTLIST_MIN_LAYER (2000)
            vectors: on a smaller one the scan is as fast or faster;
          * a shortlist of at least SHORTLIST_PER_POOL (10) times the pool:
            200 for the pool of 20. A larger pool is never filled from a
            shortlist that was not measured for it, and that includes the
            whole-layer pool of the wiki layer: a wiki search scans its
            floats, however large the layer.

        In every other case the search scans the floats of the layer, as on
        layout 2, and the result is exact. So it does with
        ``KB_LAYER_SHORTLIST=0``, and for a pool that holds two documents at
        exactly the same distance.
      - the lexical arm is restricted to the same layer. Its LIMIT is the
        pool, and a pool this small, taken over every layer, could hold no
        document of the requested layer at all.
      - the pool is cut BEFORE the status filter. kb-index.db holds current
        documents only; a caller whose layer mixes statuses passes a ``pool``
        that covers the layer (see _experience.experience_hits).

    What that changes in the RESULT of a single-layer search on layout 2
    and 3, compared with layout 1:

      - fusion "cos" without a lexical arm (the memory block of the prompt
        hook): nothing. Same documents, same order, same scores.
      - "minmax" and "rrf": the score is relative to the pool, which is now
        that layer's pool. The best hit of the layer scores as the best hit,
        where before a nearer document of another layer could set the scale.
        That holds for the wiki layer too, whose pool is the whole layer: its
        ranking (the wiki block of the prompt hook, "minmax") still differs
        from v0.41.0, because the min-max scale and the lexical ranks now
        run over the articles only, not over every layer.
      - any fusion WITH a lexical arm: only the pool's best keyword matches of
        the layer are keyword hits (and pass ``min_cos`` on their words),
        where before up to 4096 matches of every layer were. For the wiki
        layer that is every keyword match of the layer (up to 4096). In a
        pool smaller than the layer (the memory layer, ``KB_LAYER_POOL``, or
        ``pool``) a keyword hit outside the vector pool gets no vector credit
        and has no cosine (``cos`` is None).
      - "cos" with a lexical arm (``KB_WIKI_FUSION=cos``, or ``KB_MEMORY_FTS=1``
        with "cos"): a keyword hit outside the vector pool is scored at the
        lowest cosine in the pool. That was a low number when the pool was the
        corpus; in a pool of 20 it is the cosine of the 20th nearest document,
        a high number that says nothing about the hit. In the wiki layer, whose
        pool is the layer (up to 4096 articles), every keyword hit is in the
        vector pool and scores its own cosine, as in v0.41.0. Use "cos"
        without a lexical arm on a layer with a pool of 20.

    A search over several layers, over all of them (``layers=None``), or on an
    index of layout 1 runs what it always ran: one KNN over every stored
    float vector, a pool over the whole corpus, layers sorted out afterwards.
    ``pool`` is ignored there, and the bits are not used. On layout 1 the
    result is exactly the old one. On layout 2 and 3 it is too, except between
    documents at exactly the same distance (duplicate vectors): sqlite-vec
    promises no order among those and returns them in another order from a
    partitioned table, so two duplicates can swap places and at the cut one
    can take the place of the other.
    """
    if memo is not None and memo.conn is not conn:
        raise ValueError("SearchMemo belongs to another connection")
    layer = _single_layer(layers)
    layout = 0
    if layer is not None:
        layout = vec_layout(conn) if memo is None else memo.layout()
        if layout < 2:
            layer = None  # an older index: no partition to stay inside
    if layer is None:
        total = count(conn) if memo is None else memo.total()
        # vec0 accepteert maximaal k=4096; daarboven gooit de MATCH-query een
        # OperationalError die buiten de FTS-try valt en recall stil op [] zet.
        # De total-term blijft: die voorkomt layer-starvation (TASK-10).
        limit = min(max(k * 4, 20, total), VEC0_MAX_K)
    elif pool is None:
        limit = layer_pool(k, layer)
    else:
        # Never below k: a smaller pool would return fewer hits than asked.
        limit = min(max(int(pool), int(k), 1), VEC0_MAX_K)
    blob = _serialize(unit(query_vector))
    # The bits only where they were measured to fill the pool, and to pay:
    # one layer, a table that has them, vectors of at least the measured
    # dimension (4 bytes per dimension in the blob), a shortlist of at least
    # SHORTLIST_PER_POOL times the pool, and a layer large enough. The size
    # of the layer is asked last, because it is the one that costs a
    # statement.
    shortlist = 0
    if layer is not None and layout >= 3 and len(blob) // 4 >= SHORTLIST_MIN_DIM:
        shortlist = layer_shortlist()
    if limit * SHORTLIST_PER_POOL > shortlist:
        shortlist = 0
    if shortlist:
        slots = _layer_slots(conn, layer) if memo is None else memo.layer_slots(layer)
        if slots <= SHORTLIST_MIN_LAYER:
            shortlist = 0
    if memo is not None:
        vec_rows = memo.knn(blob, limit, layer, shortlist)
    elif shortlist:
        vec_rows = _knn_shortlist(conn, blob, limit, layer, shortlist)
    else:
        vec_rows = _knn(conn, blob, limit, layer)
    vec_ranking = [r[0] for r in vec_rows]
    cos_by_id = {r[0]: _cosine_from_l2(r[1]) for r in vec_rows}
    rankings = [vec_ranking]
    fts_ids: set = set()
    # No lexical arm on the memory layer. RRF weighs both rankings equally,
    # which pays off only when they are comparably strong: a weak ranking pushes
    # good hits out of the top k. On wiki the two arms are close and the fusion
    # beats both, so it stays. On memory they differ by nearly a factor two in
    # MRR and the fusion beats neither -- memories are short and atomic, so a
    # term match says far less about relevance there than in a long article.
    # Measured both rank-only and at the production floor, so it is the fusion
    # and not the threshold. Numbers and method: TASK-128 and
    # docs/research/embedding-model-sweep-2026-08.md.
    #
    # KB_MEMORY_FTS=1 turns the arm back on for re-measurement. On an index of
    # layout 2 or 3 that is the per-layer arm (the pool's best keyword matches
    # of the memory layer), not the arm TASK-128 measured: repeat that
    # measurement on an index of layout 1.
    #
    # The test is the one v0.41.0 had, on every layout: exactly the layer
    # memory, named once.
    memory_only = tuple(layers or ()) == ("memory",)
    fts_allowed = (not memory_only) or os.environ.get("KB_MEMORY_FTS", "") == "1"
    expr = fts_expr(query_text) if fts_allowed else ""
    if expr:
        try:
            if layer is None:
                fts_rows = conn.execute(
                    "SELECT rowid FROM fts_docs WHERE fts_docs MATCH ? "
                    "ORDER BY rank LIMIT ?", (expr, limit)).fetchall()
            else:
                # The best keyword matches OF THIS LAYER. Without the join the
                # LIMIT would be spent on whichever layer matches best.
                fts_rows = conn.execute(
                    "SELECT fts_docs.rowid FROM fts_docs "
                    "JOIN docs ON docs.doc_id = fts_docs.rowid "
                    "WHERE fts_docs MATCH ? AND docs.layer = ? "
                    "ORDER BY fts_docs.rank LIMIT ?", (expr, layer, limit)).fetchall()
            fts_ranking = [r[0] for r in fts_rows]
            rankings.append(fts_ranking)
            fts_ids = set(fts_ranking)
        except sqlite3.OperationalError:
            pass  # FTS-syntaxfout (rare query) -> alleen vector
    if fusion == "cos":
        # Een-armige relevantie: de cosinus IS de score. FTS-treffers zonder
        # vectorafstand (kan alleen buiten de memory-laag) krijgen de laagste
        # poolcosinus, zodat ze meedoen zonder de gradient te vervalsen.
        # (In a per-layer pool of 20 that lowest cosine is a high number: see
        # the docstring, "cos" with a lexical arm.)
        fused = dict(sorted(
            ((doc_id, cos_by_id.get(doc_id)) for doc_id in
             dict.fromkeys(vec_ranking + sorted(fts_ids))),
            key=lambda t: -(t[1] if t[1] is not None else -1)))
        floor_cos = min(cos_by_id.values()) if cos_by_id else 0.0
        fused = {d: (c if c is not None else floor_cos) for d, c in fused.items()}
    elif fusion == "minmax":
        arm_scores = []
        weights = []
        if cos_by_id:
            arm_scores.append(_minmax(cos_by_id))
            weights.append(MINMAX_W_VEC)
        if fts_ids:
            n = len(rankings[-1]) if len(rankings) > 1 else len(fts_ids)
            pos = {doc_id: 1.0 - (idx / max(n - 1, 1))
                   for idx, doc_id in enumerate(rankings[-1] if len(rankings) > 1 else sorted(fts_ids))}
            arm_scores.append(_minmax(pos))
            weights.append(MINMAX_W_FTS)
        total_w = sum(weights) or 1.0
        fused = {}
        for arm, w in zip(arm_scores, weights):
            for doc_id, v in arm.items():
                fused[doc_id] = fused.get(doc_id, 0.0) + (w / total_w) * v
    else:
        fused = _rrf(rankings)
    if not fused:
        return []
    placeholders = ",".join("?" for _ in fused)
    meta = {r[0]: r for r in conn.execute(
        f"SELECT doc_id, path, layer, status, title, created FROM docs "
        f"WHERE doc_id IN ({placeholders})", tuple(fused)).fetchall()}
    # Alleen drempelen als de index expliciet genormaliseerd is; ontbreekt de
    # vlag (index van vóór deze wijziging) dan blijft het gedrag ongewijzigd
    # tot de eerstvolgende herbouw.
    gate = 0.0
    if min_cos > 0.0:
        unit_norm = (meta_get(conn, "unit_norm") if memo is None
                     else memo.meta("unit_norm"))
        gate = min_cos if unit_norm == "1" else 0.0
    out = []
    for doc_id, score in fused.items():
        row = meta.get(doc_id)
        if not row:
            continue
        _, path, layer, status, title, created = row
        if layers is not None and layer not in layers:
            continue
        if statuses is not None and status not in statuses:
            continue
        cos = cos_by_id.get(doc_id)
        by_fts = doc_id in fts_ids
        if gate and not by_fts and (cos is None or cos < gate):
            continue
        out.append({"path": path, "layer": layer, "status": status,
                    "title": title, "created": created, "score": score,
                    "cos": cos, "fts": by_fts, "doc_id": doc_id})
    out.sort(key=lambda d: d["score"], reverse=True)
    # Afkappen NA het filteren: andersom zou een onder de drempel liggende
    # treffer een plek innemen die een geldige treffer had moeten krijgen.
    return out[:k]


# --- kennisgraaf in de index (TASK-71) --------------------------------------
#
# graph.json is inmiddels 4,2 MB. Dat bestand per prompt parsen past niet in
# het hot-path-budget van kb-retrieve (2,0s inclusief embed). Daarom leeft de
# graaf ook hier, als twee tabellen met indexen: "geef de buren van dit
# bestand" wordt dan een indexed lookup in plaats van een JSON-parse.
#
# Bewust GEEN voorberekende buurtabel. De buurvraag IS een query op
# graph_edges; een afgeleide tabel zou een tweede verouderingssignaal
# introduceren zonder eigen guard, en dat is precies de faalvorm die TASK-49
# voor .needs-rebuild documenteerde.
#
# Versheid heeft hier TWEE onafhankelijke assen. is_valid_for() bewaakt het
# embedding-model; de graaf kan verouderd zijn terwijl de embeddings vers zijn,
# of andersom. Vandaar een eigen vingerafdruk in meta. Een stale graaf degradeert
# naar GEEN buur, nooit naar een verkeerde buur.

#: contains-edges verbinden een documentnode met zijn eigen concepten (zie
#: graph-link-layer.py). Als buur-relatie zijn ze waardeloos: ze wijzen altijd
#: naar het bestand waar je al bent. Standaard dus uitgesloten.
GRAPH_SELF_RELATIONS = ("contains",)


def graph_index_path() -> Path:
    """De graaf woont in een EIGEN bestand, niet in kb-index.db.

    TASK-71 zette de graaftabellen in kb-index.db. Dat bestand wordt door
    build-kb-index.py in zijn geheel weggegooid -- `idx.unlink()` bij --rebuild
    en bij een embed_id- of unit_norm-mismatch. De graaf ging daar als bijvangst
    mee: waargenomen als `no such table: graph_nodes` na een herbouw, zonder dat
    iets dat meldde of herstelde.

    Een eigen bestand kost hier niets: graph_neighbors() bevraagt uitsluitend de
    graaftabellen op source_file en joint NIET met docs. Er is dus geen query die
    beide bestanden tegelijk nodig heeft. De alternatieven -- tabellen bewaren
    over een herbouw heen, of de bouwer erna opnieuw draaien -- laten de
    koppeling in stand en daarmee de kans dat iemand hem later opnieuw breekt.
    """
    return vault_root() / ".claude" / "kb-graph.db"


def graph_connect(path=None) -> sqlite3.Connection:
    """Verbinding met de graafindex.

    Bewust GEEN sqlite_vec: de graaftabellen zijn gewone SQL zonder vectoren.
    Dat scheelt niet alleen laadtijd, het maakt de graaf ook leesbaar op een
    machine waar de extensie ontbreekt -- bijvoorbeeld voor de statusregel bij
    de sessiestart, die alleen wil weten of de graaf actueel is.

    WAL, en dat is een bewuste keuze TEGEN de snelste optie. Deze index kan
    meerdere agents tegelijk bedienen (Claude, Codex en Copilot delen een vault)
    terwijl de achtergrondworker hem herbouwt.

    Gemeten, openen + een enkele meta-lookup, mediaan van 11 op de echte index:

        WAL       23,5 ms      DELETE   1,2 ms

    Dat verschil is echt: WAL legt per verse lezer een -shm-bestand aan, en dat
    is op Windows de hele kostenpost. Toch WAL, om twee redenen.

    Ten eerste: een race-proef met drie gelijktijdige lezers naast een schrijver
    die de graaf doorlopend herbouwde gaf in BEIDE modes nul geblokkeerde
    lezers, maar WAL haalde 93 schrijfrondes tegen 50 voor DELETE. WAL houdt
    lezers en schrijvers by design uit elkaar; DELETE leunt erop dat de
    busy-timeout het exclusieve commit-venster toevallig opvangt. Dat gaat goed
    tot een trage schijf of een grotere graaf dat venster oprekt.

    Ten tweede: die 23 ms staan tegenover een sessiestart van ~1230 ms. Op de
    plek waar de gebruiker het merkt is het ruis, en robuustheid onder
    gelijktijdig gebruik is dat niet.

    test_graafindex_gebruikt_wal legt deze keuze vast, zodat een latere
    snelheidsronde hem niet stilzwijgend terugdraait.
    """
    p = Path(path) if path is not None else graph_index_path()
    if path is None:
        p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def ensure_graph_schema(conn: sqlite3.Connection) -> None:
    """Maak de graaftabellen. Idempotent.

    Maakt ook een eigen `meta`-tabel aan, waarin de vingerafdruk van de graaf
    komt te staan. Sinds de graaf een eigen bestand heeft (zie graph_index_path)
    is dat niet dezelfde meta als die van de embedding-index, en dat is precies
    de bedoeling: de twee indexen hebben geen gedeelde staat meer en kunnen dus
    onafhankelijk herbouwd worden.
    """
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS graph_nodes ("
        "id TEXT PRIMARY KEY, label TEXT, source_file TEXT, "
        "file_type TEXT, community INTEGER)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS graph_edges ("
        "source TEXT, target TEXT, relation TEXT, confidence_score REAL)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_graph_nodes_src "
                 "ON graph_nodes(source_file)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_graph_edges_source "
                 "ON graph_edges(source)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_graph_edges_target "
                 "ON graph_edges(target)")
    conn.commit()


def graph_fingerprint(graph_path) -> str:
    """Goedkope vingerafdruk van graph.json: mtime + grootte.

    Bewust geen sha256: het bestand is megabytes groot en deze functie wordt
    ook op de leesweg aangeroepen om de versheid te toetsen. mtime+grootte
    verandert bij elke herbouw die de graaf echt wijzigt; een herbouw die
    byte-identieke inhoud oplevert hoeft ook niet opnieuw geladen te worden.
    """
    try:
        st = Path(graph_path).stat()
        return f"{int(st.st_mtime)}:{st.st_size}"
    except OSError:
        return ""


def set_graph_fingerprint(conn: sqlite3.Connection, fingerprint: str) -> None:
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('graph_fingerprint', ?)",
                 (fingerprint,))
    conn.commit()


def graph_is_current(conn: sqlite3.Connection, graph_path) -> bool:
    """Komt de opgeslagen graaf overeen met graph.json op schijf?

    False bij een ontbrekend bestand, een ontbrekende vingerafdruk of een
    verschil. De leesweg gebruikt dit om te degraderen naar 'geen buur'.
    """
    fp = graph_fingerprint(graph_path)
    if not fp:
        return False
    try:
        return meta_get(conn, "graph_fingerprint") == fp
    except sqlite3.Error:
        # Index zonder meta-tabel (nooit gebouwd): geen graaf, dus geen buur.
        return False


def graph_count(conn: sqlite3.Connection) -> "tuple[int, int]":
    try:
        n = conn.execute("SELECT count(*) FROM graph_nodes").fetchone()[0]
        e = conn.execute("SELECT count(*) FROM graph_edges").fetchone()[0]
        return n, e
    except sqlite3.Error:
        return 0, 0


def replace_graph(conn: sqlite3.Connection, nodes, edges) -> "tuple[int, int]":
    """Vervang de hele graaf in één transactie.

    Vervangen in plaats van bijwerken: de graaf wordt als geheel herbouwd door
    graphify, dus een incrementele merge zou alleen maar een tweede plek zijn
    waar verouderde nodes kunnen achterblijven. Nodes zonder id worden
    overgeslagen; edges naar een onbekende node blijven staan (de query filtert
    ze vanzelf weg) zodat een halve graaf niet stil half verdwijnt.
    """
    ensure_graph_schema(conn)
    conn.execute("DELETE FROM graph_edges")
    conn.execute("DELETE FROM graph_nodes")
    node_rows = []
    for n in nodes:
        nid = n.get("id")
        if not nid:
            continue
        src = str(n.get("source_file") or "").replace("\\", "/")
        node_rows.append((str(nid), str(n.get("label") or ""), src,
                          str(n.get("file_type") or ""), n.get("community")))
    conn.executemany(
        "INSERT OR REPLACE INTO graph_nodes(id, label, source_file, file_type, community) "
        "VALUES (?, ?, ?, ?, ?)", node_rows)
    edge_rows = []
    for e in edges:
        s, t = e.get("source"), e.get("target")
        if s is None or t is None:
            continue
        try:
            score = float(e.get("confidence_score", 1.0))
        except (TypeError, ValueError):
            score = 1.0
        edge_rows.append((str(s), str(t), str(e.get("relation") or ""), score))
    conn.executemany(
        "INSERT INTO graph_edges(source, target, relation, confidence_score) "
        "VALUES (?, ?, ?, ?)", edge_rows)
    conn.commit()
    return len(node_rows), len(edge_rows)


def graph_neighbors(conn: sqlite3.Connection, source_file: str, *, limit: int = 5,
                    min_confidence: float = 0.0,
                    exclude_relations=GRAPH_SELF_RELATIONS) -> list:
    """Bestanden die via de graaf aan source_file grenzen, gewogen.

    Werkt op BESTANDSNIVEAU, niet op conceptniveau: alle nodes van het
    bronbestand vormen samen het startpunt, en de buren worden weer naar hun
    bronbestand teruggerekend en opgeteld. Zo telt een bestand dat via drie
    concepten verbonden is zwaarder dan een dat via één verbinding hangt.

    Ongericht: een edge telt in beide richtingen. De graaf is als undirected
    gebouwd (build_from_json zonder --directed), dus richting zou hier een
    betekenis suggereren die de data niet draagt.

    Geeft [{"source_file": ..., "weight": float, "hops": int}], aflopend op
    gewicht, met een deterministische tie-break op pad.
    """
    src = str(source_file or "").replace("\\", "/")
    if not src:
        return []
    excl = tuple(exclude_relations or ())
    placeholders = ",".join("?" for _ in excl)
    rel_filter = f"AND e.relation NOT IN ({placeholders})" if excl else ""
    sql = f"""
        SELECT n2.source_file AS nbr, sum(e.confidence_score) AS w, count(*) AS hops
        FROM graph_nodes n1
        JOIN graph_edges e
          ON (e.source = n1.id OR e.target = n1.id)
        JOIN graph_nodes n2
          ON n2.id = CASE WHEN e.source = n1.id THEN e.target ELSE e.source END
        WHERE n1.source_file = ?
          AND n2.source_file <> ''
          AND n2.source_file <> n1.source_file
          AND e.confidence_score >= ?
          {rel_filter}
        GROUP BY n2.source_file
        ORDER BY w DESC, nbr ASC
        LIMIT ?
    """
    params = [src, float(min_confidence), *excl, int(limit)]
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.Error:
        return []
    return [{"source_file": r[0], "weight": float(r[1]), "hops": int(r[2])} for r in rows]
