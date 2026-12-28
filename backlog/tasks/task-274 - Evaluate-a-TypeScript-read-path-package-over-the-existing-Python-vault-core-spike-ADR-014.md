---
id: TASK-274
title: >-
  Evaluate a TypeScript read-path package over the existing Python vault core
  (spike + ADR-014)
status: To Do
assignee: []
created_date: '2026-12-28T16:12:46Z'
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
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Question: should KennisBank's agent-facing read path (MCP server, prompt retrieval, session hooks) move from Python to a TypeScript/Bun package for better in-process integration with OMP, OpenCode and other JS harnesses? Research on 2026-12-28 shows the core is 40k LOC Python plus 43k LOC tests, while MCP is language-neutral and thin JS adapters already work. Run a bounded spike that reads the same kb-index.db (layout 2/3, read-only) via bun:sqlite + sqlite-vec, calls Ollama HTTP for query embeddings, and proves parity and latency before any rewrite is considered.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 Spike prototype implements recall (wiki+memory top-k) in TypeScript against a read-only copy of the current kb-index.db with layout detection and fail-open on unknown schema
- [ ] #2 Parity is measured on the existing labelled eval question set: top-3 hit sets/scores compared with Python kb-recall, differences documented
- [ ] #3 Latency p50/p95 is measured for in-process TS retrieval versus the current Python hook path (process spawn + retrieval)
- [ ] #4 Bun sqlite-vec loadExtension works on Windows and Linux in the spike; findings recorded
- [ ] #5 ADR-014 records the decision (keep Python core + TS adapters, or start a strangler TS read-path package) with the measured evidence
- [ ] #6 No production script is replaced before the ADR is accepted
<!-- AC:END -->
