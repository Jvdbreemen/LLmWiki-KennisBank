---
id: TASK-265
title: Per-layer vector index with a bit shortlist for the prompt hook
status: In Progress
assignee: []
created_date: '2026-12-21T21:51:39Z'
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
- [ ] #1 Memory results are identical to v0.41.0 on the labelled set
- [ ] #2 Wiki hit@3 does not drop on the labelled set
- [ ] #3 Existing indexes migrate in place without re-embedding
- [ ] #4 Full CI and Copilot review processed before merge
<!-- AC:END -->
