# TASK-274 — TypeScript read-path spike: sanitized evidence

Date: 2026-12-28
Scope: bounded spike comparing a TypeScript/Bun read path over a read-only
copy of `kb-index.db` with the current Python recall/hook path.
Status: research evidence for ADR-014; no production script was replaced.

Private vault content (question text, document paths, eval labels) is not
reproduced here. The spike reads the eval sets read-only; intermediate result
files stayed in the system temp directory.

## Prototype

Location: `scripts/dev/task274-ts-spike/` (ADR-012: not deployed).

Files:
- `recall.ts` — read-only `bun:sqlite` + sqlite-vec reader; layout detection
  (1/2/3 from `vec_docs` DDL + `meta.schema_version`), fail-open `unusable`
  result on unknown schema/version/extension; Ollama HTTP `/api/embeddings`
  with the production query prefix and `num_ctx=2048`; per-layer vec0 KNN,
  layout-3 bit shortlist rules, FTS5 arm, rrf/cos/minmax fusion and cosine
  gate; memory status filter and `_rank` rewighting (recency, importance,
  trust, usage/noise; coupling off by default).
- `vec-probe.ts` — Bun sqlite-vec `loadExtension` probe.
- `schema_probe.ts` — fail-open cases on synthetic temp databases.
- `reference_runner.py` — Python reference using `scripts/kb-recall.py` on
  the same eval sets and a temp vault copy.
- `parity.ts` — runs TS on the same query vectors and reports aggregate parity.
- `latency_bench.ts` — in-process TS versus spawned `kb-retrieve.py`.

Not implemented (out of bounded scope, does not change top-3 hit scores):
graph-neighbour expansion, provenance coupling (config default off), snippet
extraction, usage telemetry writes.

## Environment and DB copy

- Windows 10.0.26300 x64, Bun 1.3.14, Python 3.12.9.
- sqlite-vec extension: `C:/Python312/Lib/site-packages/sqlite_vec/vec0.dll`,
  `vec_version() = v0.1.9`.
- Config `/api/embeddings`: model `qwen3-embedding:4b`, `num_ctx=2048`,
  `keep_alive=-1`, query prefix from vault config; embed_id
  `ollama:qwen3-embedding:4b`; query_embed_id matched Python's.
- Source index (live): 173,813,760 bytes, WAL. Copied with Python
  `sqlite3.Connection.backup` into a temp vault copy (1.21 s); copied
  `kennisbank-embed.json`, `kb-usage.db`, `kb-graph.db` for the temp vault.
  Live vault DB was not opened read-write and not modified.
- Copy metadata: `dim=2560`, `schema_version=3`, `unit_norm=1`,
  wiki 699 current, memory 12,626 current.

## (1) sqlite-vec on Bun — AC4

Command:

```text
bun scripts/dev/task274-ts-spike/vec-probe.ts
```

Output (exit 0):

```text
dll + auto entrypoint: OK vec_version=v0.1.9
dll + sqlite3_vec_init: OK vec_version=v0.1.9
no suffix + auto entrypoint: OK vec_version=v0.1.9
```

Findings:
- `new Database(path, { readonly: true })` + `db.loadExtension(path, "sqlite3_vec_init")`
  works on Windows with the Python package's `vec0.dll`; Bun does not require
  an explicit `enable_load_extension` call.
- Auto entrypoint (no second argument) and the path without `.dll` also work.
- Linux: **verified on 2026-12-28** in WSL2 Ubuntu x86_64 with Bun 1.5.0 and
  `sqlite-vec` 0.1.9 `sqlite-vec-linux-x64/vec0.so`. Command:
  `KB_VEC0_PATH=/tmp/task274-vec/node_modules/sqlite-vec-linux-x64/vec0.so bun run vec-probe.ts`
  gave `OK vec_version=v0.1.9` for auto-entrypoint, `sqlite3_vec_init` and the
  no-suffix form; `schema_probe.ts` reported 5/5 PASS (same cases as Windows).


## (2) Fail-open / layout detection — AC1 support

Command:

```text
bun scripts/dev/task274-ts-spike/schema_probe.ts
```

Output (exit 0):

```text
PASS missing vec_docs fails open {"ok":false,"code":"schema_unknown"}
PASS unknown vec_docs DDL fails open {"ok":false,"code":"schema_unknown","message":"vec_docs has no embedding float[N] column"}
PASS future schema_version fails open {"ok":false,"code":"schema_version_unknown"}
PASS valid layout opens {"ok":true,"code":"ok","schema":{"layout":3,"schema_version":"3","dim":8,"has_bits":true,"has_partition":true}}
PASS unloadable extension fails open {"ok":false,"code":"vec0_unavailable"}
summary: 5/5 pass
```

CLI on a synthetic `schema_version=99` database:

```text
{"status":"unusable","code":"schema_version_unknown","message":"unsupported meta.schema_version=99","hits":[]}
exit=0
```

## (3) Parity on the labelled eval sets — AC2

Reference run (Python, full sets, k=3, production knobs resolved via
`kb-retrieve.retrieve_params`; temp vault copy; `expand=False` for the wiki
top-3 because graph expansion appends after `out[:k]`):

```text
KENNISBANK_VAULT=<temp> python scripts/dev/task274-ts-spike/reference_runner.py \
  --eval-set <temp>/eval-wiki.json --layer wiki --out <temp>/ref-wiki.json --k 3
  -> wiki: 329 questions in 28.23s

KENNISBANK_VAULT=<temp> python scripts/dev/task274-ts-spike/reference_runner.py \
  --eval-set <temp>/eval-memory.json --layer memory --out <temp>/ref-memory.json --k 3
  -> memory: 1224 questions in 124.51s
```

Parity run (TS on the same query vectors; 10-question Ollama embedding check
per set):

```text
bun scripts/dev/task274-ts-spike/parity.ts --db <temp>/.claude/kb-index.db \
  --vault <temp> ref-wiki.json ref-memory.json --embed-sample 10
```

Aggregate output:

```text
[wiki] n=329
  ordered_equal=329/329 (100.00%)
  set_equal(top3)=329/329 (100.00%)
  both_empty=0
  score_max_abs_diff=0
  score_mean_abs_diff=0
  score_mismatches_over_1e-6=0
  hit@3 python=328/329 (99.70%) ts=328/329 (99.70%)
  stems only_python=0 only_ts=0
  ts_embed_check={"checked":10,"min_cosine_vs_python_vector":0.9999999999999999,"max_abs_component_diff":0,"ts_ollama_embed_ms_avg":58.3}

[memory] n=1224
  ordered_equal=1224/1224 (100.00%)
  set_equal(top3)=1224/1224 (100.00%)
  both_empty=2
  score_max_abs_diff=0
  score_mean_abs_diff=0
  score_mismatches_over_1e-6=0
  hit@3 python=751/1224 (61.36%) ts=751/1224 (61.36%)
  stems only_python=0 only_ts=0
  ts_embed_check={"checked":10,"min_cosine_vs_python_vector":0.9999999999999998,"max_abs_component_diff":0,"ts_ollama_embed_ms_avg":56.9}
```

Differences documented: none in top-3 stem sets, ordering, cosines or reranked
scores on either full set. Two memory questions had no hits on both sides.
The TS Ollama embedding matched Python's vector on all 20 sampled queries
(max component diff 0). Parity depends on mirroring production parameters
(currently wiki `minmax` fusion + threshold 0.50, memory `cos` fusion +
memory threshold 0.45, layout-3 bit-shortlist eligibility, memory frontmatter
status filter and `_rank` rewighting including usage/noise). The spike does
not implement graph expansion, coupling (off by default), snippets or usage
writes.

The memory eval-set hit@3 (~61%) matches Python exactly; the spike was not
asked to improve retrieval quality and did not change thresholds.

## (4) Latency — AC3

Command (50 prompts: 25 evenly spaced from each eval set; same prompt list
for both paths; one untimed warm-up each; `KB_USAGE_DISABLE=1`; temp vault):

```text
bun scripts/dev/task274-ts-spike/latency_bench.ts --vault <temp> \
  --db <temp>/.claude/kb-index.db \
  --python-hook <vault>/.claude/scripts/kb-retrieve.py \
  --per-set 25 <temp>/ref-wiki.json <temp>/ref-memory.json
```

Result (milliseconds, nearest-rank percentiles):

| path | n | min | p50 | p95 | max | mean |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| TS in-process total (embed + recall) | 50 | 89.4 | 114.8 | 156.6 | 219.7 | 120.6 |
| TS embed only | 50 | 40.8 | 48.8 | 72.1 | 77.7 | 50.6 |
| TS retrieval+rerank only | 50 | 48.5 | 65.8 | 108.0 | 154.4 | 70.1 |
| Python hook path (spawn + retrieval) | 50 | 367.1 | 511.1 | 724.2 | 813.7 | 550.5 |

Errors: 0 on both paths. TS returned 298 hits across the 50 prompts
(wiki+memory combined).

Notes:
- Python hook path used the deployed vault `kb-retrieve.py` (SHA-256 matched
  the repository copy: `5de0818e…1b9dad6`) pointed at the temp vault copy, so
  telemetry could not touch the live vault. It includes Python startup,
  module imports, one Ollama embed and wiki+memory recall, exactly the shipped
  hook route.
- TS in-process opens the index once per process; the first open/extension
  load is excluded from the timed loop. Process startup of the Bun caller is
  excluded, as is Python startup for the TS side; the Python column includes
  startup because that is what the current hook path pays per prompt.
- A single separate cold-ish shell invocation of the Python hook before the
  benchmark took ~1.08 s; warm samples shown above are the comparable set.

## (5) Acceptance mapping

- AC1: TS prototype reads a read-only DB copy, detects layout 3, returns
  wiki+memory top-k, fails open on unknown schema/version (see sections 2, 3).
- AC2: parity measured on both full labelled sets; 0 differences (section 3).
- AC3: p50/p95 measured for in-process TS vs Python hook spawn path (section 4).
- AC4: Bun sqlite-vec load recorded on Windows (vec0.dll) and Linux WSL2 (vec0.so, Bun 1.5.0); fail-open probe 5/5 on both (section 1).
- AC5: ADR-014 records the recommendation and evidence.
- AC6: production scripts untouched; spike lives in `scripts/dev/`.
