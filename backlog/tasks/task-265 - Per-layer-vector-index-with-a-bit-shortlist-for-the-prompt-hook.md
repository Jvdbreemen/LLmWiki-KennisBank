---
id: TASK-265
title: Per-layer vector index with a bit shortlist for the prompt hook
status: Done
assignee: []
created_date: '2026-12-21T21:51:39Z'
updated_date: '2026-12-21T22:17:40Z'
labels: []
dependencies: []
ordinal: 197600
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
The prompt hook scanned every stored vector twice per prompt. Store vectors per layer with a bit vector beside each float vector, share one index connection, and stop the hook from aborting a cold model load.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 Memory results are identical to v0.41.0 on the labelled set
- [x] #2 Wiki hit@3 does not drop on the labelled set
- [x] #3 Existing indexes migrate in place without re-embedding
- [x] #4 Full CI and Copilot review processed before merge
<!-- AC:END -->

## Final Summary

<!-- SECTION:FINAL_SUMMARY:BEGIN -->
PR #190. On a copy of a 12,829 document index at k=3: memory lists identical on 1224 of 1224 questions, wiki hit@3 328 of 329 before and after, hook main() median 771 to 135 ms, migration 7 to 12 s without embedding. CI green; the Copilot findings and an independent review were fixed test-first before the merge.
<!-- SECTION:FINAL_SUMMARY:END -->
