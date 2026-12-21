"""The older index layouts, frozen: what `_kbindex` created and wrote before.

An index file outlives the code that made it: `ensure_schema` uses
`CREATE ... IF NOT EXISTS`, so an existing vault keeps its old `vec_docs` table
until it is migrated, and `kb-experience-index.db` keeps it for as long as that
file lives. Tests that claim "new code still works on an old index" need an old
index that the new code did not make.

So the statements below are copied from `scripts/_kbindex.py` and must NOT
follow later changes of that module. They are the reference, not the subject.

  - layout 1: v0.41.0 (commit e88c722), one vector table over every layer;
  - layout 2: commit 95fbfd4, the same table with `layer TEXT PARTITION KEY`.

Layout 3 (a bit vector next to every float vector) is what the module under
test makes today; `make_index(conn, 3, ...)` hands out the live statements.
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


# --- search() as it was at v0.41.0 ------------------------------------------
#
# The reference for "the same result as before". Logic copied statement for
# statement from scripts/_kbindex.py at e88c722 (comments shortened); it shares
# nothing with the module under test except the vector serialisation.

VEC0_MAX_K = 4096
MINMAX_W_VEC = 0.7
MINMAX_W_FTS = 0.3


def _legacy_fts_expr(query_text: str) -> str:
    import re
    tokens = re.findall(r"[\w]{4,}", (query_text or "").lower())
    return " OR ".join(tokens)


def _legacy_cosine_from_l2(distance: float) -> float:
    return 1.0 - (distance * distance) / 2.0


def _legacy_rrf(rank_lists, k_const: int = 60) -> dict:
    scores: dict = {}
    for ranking in rank_lists:
        for rank, doc_id in enumerate(ranking):
            scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k_const + rank)
    return scores


def _legacy_minmax(values: dict) -> dict:
    if not values:
        return {}
    lo, hi = min(values.values()), max(values.values())
    if hi - lo <= 0:
        return {k: 1.0 for k in values}
    return {k: (v - lo) / (hi - lo) for k, v in values.items()}


def legacy_search(conn: sqlite3.Connection, *, query_vector, query_text: str = "",
                  k: int = 8, layers=None, statuses=("current",), min_cos: float = 0.0,
                  fusion: str = "rrf") -> list:
    """`_kbindex.search` as it was at v0.41.0: one KNN over every layer, pool
    over the whole corpus, layers sorted out afterwards."""
    import os
    total = conn.execute("SELECT count(*) FROM docs").fetchone()[0]
    pool = min(max(k * 4, 20, total), VEC0_MAX_K)
    vec_rows = conn.execute(
        "SELECT doc_id, distance FROM vec_docs WHERE embedding MATCH ? "
        "ORDER BY distance LIMIT ?",
        (_kbindex._serialize(_kbindex.unit(query_vector)), pool)).fetchall()
    vec_ranking = [r[0] for r in vec_rows]
    cos_by_id = {r[0]: _legacy_cosine_from_l2(r[1]) for r in vec_rows}
    rankings = [vec_ranking]
    fts_ids: set = set()
    memory_only = tuple(layers or ()) == ("memory",)
    fts_allowed = (not memory_only) or os.environ.get("KB_MEMORY_FTS", "") == "1"
    expr = _legacy_fts_expr(query_text) if fts_allowed else ""
    if expr:
        try:
            fts_ranking = [r[0] for r in conn.execute(
                "SELECT rowid FROM fts_docs WHERE fts_docs MATCH ? ORDER BY rank LIMIT ?",
                (expr, pool)).fetchall()]
            rankings.append(fts_ranking)
            fts_ids = set(fts_ranking)
        except sqlite3.OperationalError:
            pass
    if fusion == "cos":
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
            arm_scores.append(_legacy_minmax(cos_by_id))
            weights.append(MINMAX_W_VEC)
        if fts_ids:
            n = len(rankings[-1]) if len(rankings) > 1 else len(fts_ids)
            pos = {doc_id: 1.0 - (idx / max(n - 1, 1))
                   for idx, doc_id in enumerate(rankings[-1] if len(rankings) > 1 else sorted(fts_ids))}
            arm_scores.append(_legacy_minmax(pos))
            weights.append(MINMAX_W_FTS)
        total_w = sum(weights) or 1.0
        fused = {}
        for arm, w in zip(arm_scores, weights):
            for doc_id, v in arm.items():
                fused[doc_id] = fused.get(doc_id, 0.0) + (w / total_w) * v
    else:
        fused = _legacy_rrf(rankings)
    if not fused:
        return []
    placeholders = ",".join("?" for _ in fused)
    meta = {r[0]: r for r in conn.execute(
        f"SELECT doc_id, path, layer, status, title, created FROM docs "
        f"WHERE doc_id IN ({placeholders})", tuple(fused)).fetchall()}
    unit_norm = conn.execute("SELECT value FROM meta WHERE key='unit_norm'").fetchone()
    gate = min_cos if (min_cos > 0.0 and unit_norm and unit_norm[0] == "1") else 0.0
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
    return out[:k]


# --- layout 2 as commit 95fbfd4 made and wrote it ------------------------------

#: The vector table of layout 2: stored per layer, floats only.
V2_VEC_DDL = ("CREATE VIRTUAL TABLE IF NOT EXISTS vec_docs USING vec0("
              "doc_id INTEGER PRIMARY KEY, layer TEXT PARTITION KEY, "
              "embedding float[{dim}])")


def ensure_v2_schema(conn: sqlite3.Connection, dim: int, embed_id: str) -> None:
    """`_kbindex.ensure_schema` as it was at 95fbfd4, for a file without a
    vector table: layout 2, stamped as 2."""
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS docs ("
        "doc_id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT UNIQUE, "
        "layer TEXT, status TEXT, hash TEXT, title TEXT, created TEXT)")
    conn.execute(V2_VEC_DDL.format(dim=int(dim)))
    conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS fts_docs USING fts5(body)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS doc_sources ("
        "doc_id INTEGER NOT NULL, source TEXT NOT NULL, "
        "PRIMARY KEY (doc_id, source))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_doc_sources_source "
                 "ON doc_sources(source)")
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('dim', ?)", (str(int(dim)),))
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('embed_id', ?)", (embed_id,))
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', '2')")
    conn.commit()


def v2_upsert(conn: sqlite3.Connection, *, path: str, layer: str, status: str,
              body: str, vector, file_hash: str, title: str = "",
              created: str = "", sources=()) -> int:
    """`_kbindex.upsert` as it was at 95fbfd4 on a layout 2 table: the vector
    row names its layer and nothing else."""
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
    conn.execute("INSERT INTO vec_docs(doc_id, layer, embedding) VALUES (?, ?, ?)",
                 (doc_id, layer, _kbindex._serialize(_kbindex.unit(vector))))
    for s in sources or ():
        conn.execute("INSERT OR IGNORE INTO doc_sources(doc_id, source) VALUES (?, ?)",
                     (doc_id, str(s)))
    conn.commit()
    return doc_id


def make_index(conn: sqlite3.Connection, layout: int, dim: int, embed_id: str):
    """Create an index of the given layout on ``conn``; returns the upsert that
    belongs to it: the frozen ones for layouts 1 and 2, the live one for
    layout 3 (which needs a dimension that is a multiple of 8)."""
    if layout == 1:
        ensure_legacy_schema(conn, dim, embed_id)
        return legacy_upsert
    if layout == 2:
        ensure_v2_schema(conn, dim, embed_id)
        return v2_upsert
    if layout != 3:
        raise ValueError(f"no such index layout: {layout}")
    _kbindex.ensure_schema(conn, dim=dim, embed_id=embed_id)
    if _kbindex.vec_layout(conn) != 3:
        raise AssertionError(f"a new index of {dim} dimensions is not layout 3")
    return _kbindex.upsert
