"""The v1 index layout, frozen: what `_kbindex` created and wrote up to v0.41.0.

An index file outlives the code that made it: `ensure_schema` uses
`CREATE ... IF NOT EXISTS`, so an existing vault keeps its old `vec_docs` table
until it is migrated, and `kb-experience-index.db` keeps it for as long as that
file lives. Tests that claim "new code still works on an old index" need an old
index that the new code did not make.

So the statements below are copied from `scripts/_kbindex.py` at v0.41.0
(commit e88c722) and must NOT follow later changes of that module. They are the
reference, not the subject.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import _kbindex  # noqa: E402  (only for connect helpers: unit, _serialize)

#: The vector table of layout 1: no layer column, every layer in one table.
LEGACY_VEC_DDL = ("CREATE VIRTUAL TABLE IF NOT EXISTS vec_docs USING vec0("
                  "doc_id INTEGER PRIMARY KEY, embedding float[{dim}])")


def ensure_legacy_schema(conn: sqlite3.Connection, dim: int, embed_id: str) -> None:
    """`_kbindex.ensure_schema` as it was at v0.41.0. No schema stamp."""
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS docs ("
        "doc_id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT UNIQUE, "
        "layer TEXT, status TEXT, hash TEXT, title TEXT, created TEXT)")
    conn.execute(LEGACY_VEC_DDL.format(dim=int(dim)))
    conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS fts_docs USING fts5(body)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS doc_sources ("
        "doc_id INTEGER NOT NULL, source TEXT NOT NULL, "
        "PRIMARY KEY (doc_id, source))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_doc_sources_source "
                 "ON doc_sources(source)")
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('dim', ?)", (str(int(dim)),))
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('embed_id', ?)", (embed_id,))
    conn.commit()


def legacy_upsert(conn: sqlite3.Connection, *, path: str, layer: str, status: str,
                  body: str, vector, file_hash: str, title: str = "",
                  created: str = "", sources=()) -> int:
    """`_kbindex.upsert` as it was at v0.41.0: the vector row carries no layer."""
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
    conn.execute("INSERT INTO vec_docs(doc_id, embedding) VALUES (?, ?)",
                 (doc_id, _kbindex._serialize(_kbindex.unit(vector))))
    for s in sources or ():
        conn.execute("INSERT OR IGNORE INTO doc_sources(doc_id, source) VALUES (?, ?)",
                     (doc_id, str(s)))
    conn.commit()
    return doc_id


def vec_docs_sql(conn: sqlite3.Connection) -> str:
    """The CREATE statement of vec_docs as this index file stores it."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='vec_docs'").fetchone()
    return row[0] if row else ""
