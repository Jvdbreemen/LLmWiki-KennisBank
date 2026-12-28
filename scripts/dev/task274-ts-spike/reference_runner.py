#!/usr/bin/env python3
"""TASK-274 spike: Python reference side of the parity measurement.

Runs kb-recall's own wiki_hits/memory_hits over a labelled eval set and writes
per-question results (query vector, top-k hits, scores) to a caller-chosen
TEMP file. Output contains private vault eval data, so it must never be
committed to the repository.

Usage:
  KENNISBANK_VAULT=<temp-vault-copy> python scripts/dev/task274-ts-spike/reference_runner.py \
      --eval-set <vault>/06-claude/kb-eval-set.json --layer wiki \
      --out <temp>/ref-wiki.json [--limit N]
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SCRIPTS = REPO / "scripts"
sys.path.insert(0, str(SCRIPTS))


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--eval-set", required=True)
    ap.add_argument("--layer", choices=("wiki", "memory"), required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--k", type=int, default=3)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    import _embeddings as emb
    kb_recall = _load("kb_recall_spike", "kb-recall.py")
    kb_retrieve = _load("kb_retrieve_spike", "kb-retrieve.py")
    from _vaultpath import vault_root

    cfg = kb_retrieve.load_embed_cfg(vault_root)
    params = kb_retrieve.retrieve_params(cfg)
    layer = args.layer
    k = args.k
    if emb.embed("ping") is None:
        print("embedding backend unreachable", file=sys.stderr)
        return 2

    items = json.loads(Path(args.eval_set).read_text(encoding="utf-8"))
    if args.limit > 0:
        items = items[: args.limit]

    out = []
    started = time.perf_counter()
    for n, item in enumerate(items, 1):
        q = item.get("q", "")
        qv = emb.embed_query(q)
        if qv is None:
            out.append({"q": q, "type": item.get("type", ""),
                        "expect": item.get("expect", []), "qvec": None,
                        "hits": []})
            continue
        if layer == "memory":
            rows = kb_recall.recall_hits(
                qv, query_text=q, k=k, layers=("memory",),
                min_cos=params["memory_min_cos"],
                fusion=params.get("memory_fusion", "rrf"))
        else:
            rows = kb_recall.recall_hits(
                qv, query_text=q, k=k, layers=("wiki",),
                expand=False, min_cos=params["min_cos"],
                fusion=params.get("wiki_fusion", "rrf"))
        out.append({
            "q": q,
            "type": item.get("type", ""),
            "expect": item.get("expect", []),
            "qvec": qv,
            "hits": [
                {
                    "path": r.get("path", ""),
                    "stem": Path(r.get("path", "")).stem,
                    "score": r.get("score", 0.0),
                    "cos": r.get("cos"),
                    "fts": bool(r.get("fts", False)),
                }
                for r in rows
            ],
        })
        if n % 100 == 0:
            print(f"  {layer}: {n}/{len(items)} ({time.perf_counter()-started:.1f}s)",
                  file=sys.stderr)

    payload = {
        "layer": layer,
        "k": k,
        "eval_set": Path(args.eval_set).name,
        "amount": len(out),
        "seconds": round(time.perf_counter() - started, 2),
        "embed_id": emb.embed_id(),
        "query_embed_id": emb.query_embed_id(),
        "params": {
            "retrieve_top_n": params["top_n"],
            "retrieve_threshold": params["min_cos"],
            "memory_top_n": params["memory_top_n"],
            "memory_min_cos": params["memory_min_cos"],
            "wiki_fusion": params.get("wiki_fusion", "rrf"),
            "memory_fusion": params.get("memory_fusion", "rrf"),
        },
        "results": out,
    }
    Path(args.out).write_text(json.dumps(payload), encoding="utf-8")
    print(f"{layer}: {len(out)} questions in {payload['seconds']}s -> {args.out}",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
