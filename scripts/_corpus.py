#!/usr/bin/env python3
"""_corpus.py - the 09-memory corpus as one numpy matrix, loaded once per process.

memory-sweep used to read every memory file twice at the start of each call
(_dedup_items and _maintenance.current_items), turn the index vectors into
Python float lists, and then compare each candidate with emb.cosine in pure
Python. Here the corpus is read once into a unit-norm float32 matrix plus
parallel metadata lists, and a lookup is one matrix-vector product.

Optional on purpose: without numpy, with KB_CORPUS=0, or when loading fails,
shared() returns None and every caller keeps its original code path. A missing
numpy must never stop capture.

Vector source per file (same rule as _maintenance.current_items): the index
vector when its stored hash equals the hash of the file bytes as they are now,
otherwise the embedding cache / a fresh embed through emb.get_cached.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _embeddings as emb  # noqa: E402
import _sweeputil as su  # noqa: E402
from _frontmatter import parse_frontmatter, split_frontmatter  # noqa: E402
from _vaultpath import vault_root  # noqa: E402

try:
    import numpy as np
except Exception:  # numpy is optional
    np = None

OPEN_STATUSES = ("current", "unverified")
#: Vectors that are not in the index (kb-index.db holds only status=current) are kept
#: here between processes, keyed like the embeddings cache: by the hash of the text
#: that is embedded and the embed_id. Without it every process embeds them again.
SIDECAR = "corpus-sidecar.npz"
_GROW = 4096
_SHARED: dict = {}


def enabled() -> bool:
    return np is not None and os.environ.get("KB_CORPUS", "1") != "0"


def _norm_newlines(text: str) -> str:
    """What Path.read_text returns: the old dedup pool hashed bodies read that way."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _raw_vectors(conn, docs: dict):
    """{doc_id: vector} for the doc ids in docs, straight from the vec0 shadow tables.

    None when the layout is not the one verified here (sqlite-vec v0.1.x, float32
    vectors in fixed-size chunks) or when a sample of rows differs from what the
    vec0 table itself returns.
    """
    ver = conn.execute("SELECT vec_version()").fetchone()[0]
    if not str(ver).startswith("v0.1."):
        return None
    chunks = {int(cid): blob for cid, blob in conn.execute(
        "SELECT rowid, vectors FROM vec_docs_vector_chunks00")}
    size = {int(cid): int(sz) for cid, sz in conn.execute("SELECT chunk_id, size FROM vec_docs_chunks")}
    if not chunks:
        return None
    cid0 = next(iter(chunks))
    dim = len(chunks[cid0]) // (size[cid0] * 4)
    if dim * size[cid0] * 4 != len(chunks[cid0]):
        return None
    out = {}
    for did, cid, off in conn.execute("SELECT rowid, chunk_id, chunk_offset FROM vec_docs_rowids"):
        if int(did) in docs:
            out[int(did)] = np.frombuffer(chunks[int(cid)], dtype=np.float32,
                                          count=dim, offset=int(off) * dim * 4)
    for did in list(out)[:: max(1, len(out) // 8)]:
        row = conn.execute("SELECT embedding FROM vec_docs WHERE doc_id = ?", (did,)).fetchone()
        if row is None or not np.array_equal(np.frombuffer(row[0], dtype=np.float32), out[did]):
            return None
    return out


class Corpus:
    """All memory files that have a vector, in sorted-path order, plus appended ones.

    Two views share the matrix. The DEDUP view is every row (what _dedup_items
    returned); its status and valid_until are those at load time and are not
    updated when a memory is closed later in the same call, as before. The POOL
    view is the rows whose status is open and that were not dropped (what
    current_items(statuses=(current, unverified)) returned).
    """

    def __init__(self):
        self.dim = 0
        self.n = 0
        self.M = None
        self.path, self.title, self.status, self.created = [], [], [], []
        self.valid_from, self.valid_until, self.volatility = [], [], []
        self.body, self.body_key, self.stat = [], [], []
        self.pool = None          # bool mask, open and not dropped
        self.alive = None         # bool mask, file still exists
        self.row = {}             # path -> row
        self.stats = {"from_index": 0, "from_sidecar": 0, "from_cache_or_embed": 0, "skipped": 0}
        self._index = None
        self._cache = None
        self._side = None       # path -> (text_hash, vector), from the sidecar file
        self._side_new = {}     # same shape: vectors this process had to take from cache/embed

    # -- loading ---------------------------------------------------------
    def _index_vectors(self):
        """path -> (file hash, float32 vector) for the memory layer of kb-index.db.

        Read from the sqlite-vec shadow tables: a join on the vec0 table re-reads
        the 10 MB chunk for every row (measured 77 s for 8450 vectors, against
        0.4 s for the chunk tables). The layout is internal to sqlite-vec, so
        _raw_vectors checks it against the vec0 table on a sample and returns
        None when anything differs; then the join below is used.
        """
        if self._index is not None:
            return self._index
        self._index = {}
        try:
            import _maintenance as mnt
            conn = mnt._index_conn()
            if conn is None:
                return self._index
            try:
                docs = {int(i): (str(p), h) for i, p, h in conn.execute(
                    "SELECT doc_id, path, hash FROM docs WHERE layer='memory'")}
                raw = _raw_vectors(conn, docs)
                if raw is not None:
                    self._index = {docs[i][0]: (docs[i][1], v) for i, v in raw.items()}
                else:
                    for p, h, blob in conn.execute(
                            "SELECT d.path, d.hash, v.embedding FROM docs d "
                            "JOIN vec_docs v ON v.doc_id = d.doc_id WHERE d.layer='memory'"):
                        self._index[str(p)] = (h, np.frombuffer(blob, dtype=np.float32))
            finally:
                conn.close()
        except Exception:
            self._index = {}
        return self._index

    def _load_sidecar(self) -> dict:
        if self._side is None:
            self._side = {}
            try:
                z = np.load(vault_root() / ".claude" / SIDECAR, allow_pickle=False)
                if str(z["embed_id"]) == emb.embed_id():
                    V = z["vecs"]
                    self._side = {str(p): (str(h), V[i]) for i, (p, h) in
                                  enumerate(zip(z["paths"], z["text_hash"]))}
            except Exception:
                self._side = {}
        return self._side

    def _save_sidecar(self) -> None:
        """Fold the vectors taken from cache/embed into the sidecar. Fail-soft, atomic."""
        if not self._side_new:
            return
        try:
            merged = dict(self._load_sidecar())
            merged.update(self._side_new)
            keep = [p for p in merged if os.path.exists(p)]
            dst = vault_root() / ".claude" / SIDECAR
            tmp = dst.with_name(f"{dst.name}.{os.getpid()}.tmp")
            with open(tmp, "wb") as fh:
                np.savez(fh, embed_id=np.array(emb.embed_id()), paths=np.array(keep),
                         text_hash=np.array([merged[p][0] for p in keep]),
                         vecs=np.stack([merged[p][1] for p in keep]).astype(np.float32))
            os.replace(tmp, dst)
            self._side = {p: merged[p] for p in keep}
            self._side_new = {}
        except Exception:
            pass

    def _vector(self, f: Path, raw: bytes, text: str):
        ent = self._index_vectors().get(str(f))
        if ent and ent[0] == emb.bytes_hash(raw):
            self.stats["from_index"] += 1
            return ent[1]
        dtext = split_frontmatter(_norm_newlines(text))[1].strip()[:emb.EMBED_DOC_CAP]
        th = emb.bytes_hash(dtext.encode("utf-8")) if dtext else ""
        side = self._load_sidecar().get(str(f))
        if side and th and side[0] == th:
            self.stats["from_sidecar"] += 1
            return side[1]
        if self._cache is None:
            self._cache = emb.load_cache()
        v = emb.get_cached(f, self._cache)
        self.stats["from_cache_or_embed"] += 1
        if not v:
            return None
        v = np.asarray(v, dtype=np.float32)
        if th:
            self._side_new[str(f)] = (th, v)
        return v

    def _record(self, f: Path):
        """Parse one file into a row dict, or None when it is unusable."""
        try:
            st = f.stat()
            raw = f.read_bytes()
            text = raw.decode("utf-8")
            fm, body = parse_frontmatter(text)
        except Exception:
            return None
        v = self._vector(f, raw, text)
        if v is None or (self.dim and v.shape[0] != self.dim):
            self.stats["skipped"] += 1
            return None
        n = float(np.linalg.norm(v))
        v = v / n if n > 0 else np.zeros_like(v)
        import _memory
        stripped = body.strip()
        return {
            "path": str(f), "title": fm.get("title", ""), "status": fm.get("status", ""),
            "created": fm.get("created", ""),
            "valid_from": fm.get("valid_from", fm.get("created", "")),
            "valid_until": fm.get("valid_until", ""),
            "volatility": _memory.coerce_volatility(fm.get("volatility"), body),
            "body": stripped, "body_key": su.body_key(_norm_newlines(body)),
            "stat": (st.st_mtime_ns, st.st_size), "vec": v,
        }

    def _append(self, r: dict) -> int:
        if self.M is None:
            self.dim = r["vec"].shape[0]
            self.M = np.zeros((_GROW, self.dim), dtype=np.float32)
            self.pool = np.zeros(_GROW, dtype=bool)
            self.alive = np.zeros(_GROW, dtype=bool)
        if self.n >= self.M.shape[0]:
            cap = self.M.shape[0] + _GROW
            self.M = np.concatenate([self.M, np.zeros((_GROW, self.dim), dtype=np.float32)])
            self.pool = np.concatenate([self.pool, np.zeros(_GROW, dtype=bool)])
            self.alive = np.concatenate([self.alive, np.zeros(_GROW, dtype=bool)])
            assert self.M.shape[0] == cap
        i = self.n
        self.M[i] = r["vec"]
        self.pool[i] = r["status"] in OPEN_STATUSES
        self.alive[i] = True
        for col, key in ((self.path, "path"), (self.title, "title"), (self.status, "status"),
                         (self.created, "created"), (self.valid_from, "valid_from"),
                         (self.valid_until, "valid_until"), (self.volatility, "volatility"),
                         (self.body, "body"), (self.body_key, "body_key"), (self.stat, "stat")):
            col.append(r[key])
        self.row[r["path"]] = i
        self.n += 1
        return i

    def load(self) -> "Corpus":
        mdir = vault_root() / "09-memory"
        if mdir.exists():
            for f in sorted(mdir.glob("**/*.md")):
                r = self._record(f)
                if r is not None:
                    self._append(r)
        self._cache = None   # the JSON cache is large; only needed to fill misses
        self._save_sidecar()
        return self

    def sync(self) -> int:
        """Pick up files that were added, edited or removed since the last look.

        One stat per file; only changed files are read again. Returns how many
        files were re-read. This is what keeps a corpus loaded once correct for
        a caller that runs later in the same process (the end-of-run passes
        close memories on disk).
        """
        mdir = vault_root() / "09-memory"
        files = sorted(mdir.glob("**/*.md")) if mdir.exists() else []
        seen = set()
        changed = 0
        for f in files:
            p = str(f)
            seen.add(p)
            i = self.row.get(p)
            try:
                st = f.stat()
            except OSError:
                continue
            if i is not None and self.stat[i] == (st.st_mtime_ns, st.st_size):
                continue
            r = self._record(f)
            changed += 1
            if i is not None:
                self.alive[i] = False
                self.pool[i] = False
                del self.row[p]
            if r is not None:
                self._append(r)
        for p, i in list(self.row.items()):
            if p not in seen:
                self.alive[i] = False
                self.pool[i] = False
                del self.row[p]
        self._cache = None
        self._save_sidecar()
        return changed

    # -- the two lookups the sweep needs --------------------------------
    def _query(self, vec):
        if self.n == 0 or vec is None:
            return None
        q = np.asarray(vec, dtype=np.float32)
        if q.ndim != 1 or q.shape[0] != self.dim:
            return None
        n = float(np.linalg.norm(q))
        return q / n if n > 0 else None

    def dup_skip(self, vec, valid_from: str, threshold: float = 0.92) -> bool:
        """Same decision as memory-sweep._dup_skip over every row."""
        q = self._query(vec)
        if q is None:
            return False
        s = self.M[:self.n] @ q
        for i in np.flatnonzero((s > threshold) & self.alive[:self.n]):
            if self.status[i] in OPEN_STATUSES:
                return True
            vu = self.valid_until[i]
            if not vu or (valid_from or "") <= vu:
                return True
        return False

    def body_keys(self) -> set:
        return {k for i, k in enumerate(self.body_key) if self.alive[i] and k}

    def item(self, i: int) -> dict:
        return {"path": self.path[i], "title": self.title[i], "status": self.status[i],
                "created": self.created[i], "valid_from": self.valid_from[i],
                "volatility": self.volatility[i], "body": self.body[i], "vec": self.M[i]}

    def similar(self, vec, threshold: float, k: int) -> list:
        """Top-k pool items with cosine > threshold, highest first (ties keep file order)."""
        q = self._query(vec)
        if q is None:
            return []
        s = self.M[:self.n] @ q
        idx = np.flatnonzero((s > threshold) & self.pool[:self.n] & self.alive[:self.n])
        if idx.size == 0:
            return []
        order = idx[np.argsort(-s[idx], kind="stable")][:k]
        return [self.item(int(i)) for i in order]

    def items(self, statuses=OPEN_STATUSES) -> list:
        """current_items() shape for every live row whose status is in statuses."""
        return [self.item(i) for i in range(self.n)
                if self.alive[i] and self.status[i] in statuses]

    # -- keeping the pool in step with what the sweep writes -------------
    def add(self, path: str, title: str, status: str, created: str, valid_from: str,
            volatility: str, body: str, vec) -> None:
        v = np.asarray(vec, dtype=np.float32)
        n = float(np.linalg.norm(v))
        v = v / n if n > 0 else np.zeros_like(v)
        try:
            stt = Path(path).stat()
            stat = (stt.st_mtime_ns, stt.st_size)
        except OSError:
            stat = None
        self._append({"path": path, "title": title, "status": status, "created": created,
                      "valid_from": valid_from, "valid_until": "", "volatility": volatility,
                      "body": body.strip(), "body_key": su.body_key(body), "stat": stat, "vec": v})

    def drop_from_pool(self, path: str) -> None:
        i = self.row.get(path)
        if i is not None:
            self.pool[i] = False


class PoolView:
    """Stands in for the reconcile pool list: _reconcile.similar_existing asks it directly."""

    def __init__(self, corpus: Corpus):
        self.corpus = corpus

    def similar(self, vec, threshold, k):
        return self.corpus.similar(vec, threshold, k)

    def __iter__(self):
        return iter(self.corpus.items(OPEN_STATUSES))

    def __len__(self):
        c = self.corpus
        return int((c.pool[:c.n] & c.alive[:c.n]).sum()) if c.n else 0


def shared(sync: bool = False):
    """The process-wide corpus for the current vault, or None to use the old path."""
    if not enabled():
        return None
    key = (str(vault_root()), emb.embed_id())
    c = _SHARED.get(key)
    try:
        if c is None:
            t0 = time.monotonic()
            c = Corpus().load()
            _SHARED[key] = c
            print(f"_corpus: {c.n} memories in {time.monotonic() - t0:.1f}s {c.stats}", file=sys.stderr)
        elif sync:
            c.sync()
        return c
    except Exception as e:
        print(f"_corpus: fallback to the list path ({type(e).__name__}: {e})", file=sys.stderr)
        _SHARED.pop(key, None)
        return None


def reset() -> None:
    _SHARED.clear()
