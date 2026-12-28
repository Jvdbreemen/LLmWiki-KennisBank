---
id: TASK-274
title: >-
  Evaluate a TypeScript read-path package over the existing Python vault core
  (spike + ADR-014)
status: Done
assignee: []
created_date: '2026-12-28T16:12:46Z'
updated_date: '2026-12-28T17:54:38Z'
field_updated_at:
  status: '2026-12-28T17:54:38.142Z'
  content: '2026-12-28T17:54:38.142Z'
labels:
  - omp
  - typescript
  - architecture
  - research
dependencies: []
priority: medium
type: spike
ordinal: 199700
workflow_history:
  - at: '2026-12-28T16:12:47Z'
    status: To Do
  - at: '2026-12-28T17:54:38Z'
    from: To Do
    status: Done
    checked: {ac: [1, 2, 3, 4, 5, 6]}
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Question: should KennisBank's agent-facing read path (MCP server, prompt retrieval, session hooks) move from Python to a TypeScript/Bun package for better in-process integration with OMP, OpenCode and other JS harnesses? Research on 2026-12-28 shows the core is 40k LOC Python plus 43k LOC tests, while MCP is language-neutral and thin JS adapters already work. Run a bounded spike that reads the same kb-index.db (layout 2/3, read-only) via bun:sqlite + sqlite-vec, calls Ollama HTTP for query embeddings, and proves parity and latency before any rewrite is considered.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 Spike prototype implements recall (wiki+memory top-k) in TypeScript against a read-only copy of the current kb-index.db with layout detection and fail-open on unknown schema
- [x] #2 Parity is measured on the existing labelled eval question set: top-3 hit sets/scores compared with Python kb-recall, differences documented
- [x] #3 Latency p50/p95 is measured for in-process TS retrieval versus the current Python hook path (process spawn + retrieval)
- [x] #4 Bun sqlite-vec loadExtension works on Windows and Linux in the spike; findings recorded
- [x] #5 ADR-014 records the decision (keep Python core + TS adapters, or start a strangler TS read-path package) with the measured evidence
- [x] #6 No production script is replaced before the ADR is accepted
<!-- AC:END -->

## Implementation Notes

<!-- SECTION:NOTES:BEGIN -->
2026-12-28 completion: bounded TS/Bun spike in scripts/dev/task274-ts-spike/ reading a read-only copy of the layout-3 kb-index.db with bun:sqlite + sqlite-vec, Ollama HTTP embeddings, layout detection and fail-open on unknown schema. Eval parity: wiki 329/329 and memory 1224/1224 top-3 ordered identical, max score abs diff 0; hit@3 identical (wiki 328/329, memory 751/1224). Latency over 50 prompts: TS in-process p50 114.8 ms / p95 156.6 ms vs Python hook spawn p50 511.1 ms / p95 724.2 ms. Bun sqlite-vec loadExtension verified on Windows with C:/Python312/Lib/site-packages/sqlite_vec/vec0.dll (vec_version v0.1.9, entry sqlite3_vec_init); Linux verified 2026-12-28 in WSL2 Ubuntu x86_64 with Bun 1.5.0 + sqlite-vec 0.1.9 vec0.so: all three loadExtension forms returned vec_version v0.1.9 and schema_probe 5/5 passed. ADR-014 written (Proposed; recommends keep Python core + thin TS adapters) and lint PASS; evidence in docs/research/task-274-typescript-read-path-spike-2026-12-28.md. No production script replaced; spike does not cover graph-neighbour expansion, snippets or telemetry writes.
<!-- SECTION:NOTES:END -->
