---
id: "ADR-014"
title: "Keep the Python vault core and use thin TypeScript adapters for the read path"
status: "Proposed"
date: "2026-12-28"
binding: false
gate: "TASK-274"
documents_shipped: false
verified_in: []
supersedes: []
superseded_by: null
format: "madr"
topics:
  - architecture
  - retrieval
  - typescript
  - spike
components:
  - retrieval
  - mcp
  - hooks
---

# ADR-014: Keep the Python vault core and use thin TypeScript adapters for the read path

## Status

Proposed, 2026-12-28. Recommendation from the TASK-274 spike; not yet Accepted.
No production script is replaced while this record is Proposed.

## Status History

```yaml
status_history:
  - date: 2026-12-28
    status: Proposed
    changed_by: OMP worker (TASK-274)
    reason: Spike and parity/latency measurements completed; owner must accept or reject
    changed_via: manual
```

## Context and Problem Statement

KennisBank's agent-facing read path (MCP server, prompt hook, session hooks)
runs as Python scripts that spawn per call. OMP, OpenCode and other JS harnesses
make a TypeScript/Bun package attractive for in-process integration: no
interpreter startup, shared process state, and native Bun APIs. The core,
however, is ~40k LOC of Python plus ~43k LOC of tests, calibrated retrieval
and evaluation suites, and a versioned index layout. ADR-013 already keeps
Python as the implementation and leaves this evaluation to TASK-274.

TASK-274 ran a bounded spike under `scripts/dev/task274-ts-spike/` against a
read-only copy of the live layout-3 `kb-index.db` (699 wiki + 12,626 memory
documents, dimension 2560, `unit_norm=1`, `qwen3-embedding:4b`). It asked:
can TypeScript reproduce the read-path results, and how much latency would a
rewrite actually buy?

## Decision Drivers

* Agent harnesses (OMP, OpenCode, other JS clients) value low-latency in-process
  read access and simple packaging.
* The vault core carries ~40k LOC Python, ~43k LOC tests, calibrated retrieval
  evaluation and versioned index layouts; a second implementation would need
  permanent parity evidence.
* The production prompt hook pays Python process startup on every prompt, so
  the measurable latency gap must be separated from language preference.
* Index, memory and migration writes must remain single-owner.

## Considered Options

* **Keep the Python core and thin TypeScript adapters** (status quo plus
  bounded improvements to the hook/process path).
* **Start a strangler TypeScript read-path package**: reimplement recall in
  TypeScript behind the existing MCP/hook interfaces, keeping Python for
  indexing, memory writes and evaluation.
* **Rewrite the core in TypeScript**.

## Decision Outcome

Recommended option: **keep the Python core and use thin TypeScript adapters for
the read path**. Do not start a strangler TypeScript read-path package now.

The write, ingestion, memory lifecycle, source/experience projections,
evaluation harnesses and migrations stay in Python. The marketplace plugin
(ADR-013) continues to expose thin JS adapters that call the shipped Python
scripts; MCP remains language-neutral.

### Evidence

Measured on 2026-12-28 on the Windows workstation (Bun 1.3.14, Python 3.12.9,
sqlite-vec 0.1.9, RTX 3080 host with the embedding model warm). Full commands
and aggregates are in
`docs/research/task-274-typescript-read-path-spike-2026-12-28.md`.

Parity on the vault's labelled eval sets (top-3, same query vectors, same
retrieval/rerank parameters):

| eval set | questions | ordered top-3 identical | score max abs diff | hit@3 Python | hit@3 TS |
| --- | ---: | ---: | ---: | ---: | ---: |
| wiki (`kb-eval-set.json`) | 329 | 329/329 (100%) | 0 | 328/329 (99.70%) | 328/329 (99.70%) |
| memory (`kb-memory-eval-set.json`) | 1224 | 1224/1224 (100%) | 0 | 751/1224 (61.36%) | 751/1224 (61.36%) |

Latency over 50 realistic prompts (25 evenly spaced from each eval set;
nearest-rank percentiles):

| path | p50 | p95 | notes |
| --- | ---: | ---: | --- |
| TS in-process (embed + wiki + memory recall) | 114.8 ms | 156.6 ms | embed p50 48.8 ms; retrieval p50 65.8 ms |
| Python hook path (spawn `kb-retrieve.py` + embed + recall) | 511.1 ms | 724.2 ms | production script, temp vault copy |

Bun `Database.loadExtension` loads the Python-installed `sqlite_vec/vec0.dll`
with entry point `sqlite3_vec_init` on Windows; auto-entrypoint and no-suffix
forms also worked. Unknown schema, an unsupported `meta.schema_version` and an
unloadable extension all returned a soft `unusable` result (5/5 probe cases;
CLI exits 0). Linux was verified on 2026-12-28 in WSL2 Ubuntu with Bun 1.5.0 and
sqlite-vec 0.1.9 `vec0.so`: all three load forms returned vec_version v0.1.9
and the fail-open probe passed 5/5.

### Why not the strangler rewrite

* The measured gain is mostly **process startup**, not the language: p50 drops
  ~396 ms, while the Python retrieval itself inside a warm process is not the
  dominant term. A long-lived Python MCP/worker or a slimmer hook launcher can
  capture most of that without forking the implementation.
* The spike had to mirror `_kbindex` layout 3 bit-shortlist selection,
  minmax/cos fusion, cosine gates, frontmatter status filtering and `_rank`
  reranking to reach parity. Every future index layout, calibration knob or
  ranking change would need a matching TypeScript change and its own parity
  evidence.
* The spike deliberately omitted graph-neighbour expansion, provenance
  coupling, snippet extraction and usage telemetry writes; the production read
  path is larger than the measured slice.
* Python already owns the calibrated eval suite (ADR-009, ADR-008) that gates
  retrieval changes; a second read implementation splits the thing being
  measured from the measurement.

## Consequences

* Good: one retrieval implementation; the existing eval and migration
  machinery remains authoritative; no dual maintenance in the hot path.
* Good: parity and latency numbers are now recorded, with a runnable isolated
  spike under `scripts/dev/` if the question is reopened.
* Bad: interactive hooks still pay Python process spawn unless a long-lived
  worker or lighter hook entry point is adopted. That is a separate, narrower
  optimisation with its own measurement.
* Neutral: MCP and plugin adapters stay thin JS/launchers; JS harnesses get
  no in-process library from this decision.

### Revisit trigger

Reopen the strangler option only when a measured bottleneck cannot be resolved
inside Python (e.g. a JS harness requires in-process APIs with no acceptable
IPC/MCP path, or license/packaging constraints require a self-contained JS
runtime). A revisit must repeat the full parity and latency evidence on the
current index layout and eval sets before replacing any production script.

## Related Decisions

* ADR-013: marketplace plugin and cross-client hook adapters; leaves this
  evaluation to TASK-274.
* ADR-012: research and evaluation tools live in `scripts/dev/` and are not
  deployed (this spike lives there).
* ADR-009: default embedding model `qwen3-embedding:4b` (used by both sides).

## References

* `docs/research/task-274-typescript-read-path-spike-2026-12-28.md`
* `scripts/dev/task274-ts-spike/` (isolated, not deployed per ADR-012)
* ADR-013: marketplace plugin and cross-client hook adapters
* ADR-009: default embedding model `qwen3-embedding:4b`
