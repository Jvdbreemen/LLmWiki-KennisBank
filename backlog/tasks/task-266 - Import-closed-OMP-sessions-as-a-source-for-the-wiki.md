---
id: TASK-266
title: Import closed OMP sessions as a source for the wiki
status: In Progress
assignee:
  - '@claude'
created_date: '2026-12-22T00:45:12Z'
labels: []
dependencies: []
ordinal: 198600
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Bring the OMP (oh-my-pi) session import from a deployed vault upstream: read the native session store in place, write metadata-only stubs, and distil closed sessions in the nightly run.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 import-cc-history.py --source-format omp writes one metadata-only stub per closed session
- [ ] #2 Sessions in use, unprobed or changed during reading are left for the next run
- [ ] #3 The start notice and /destilleer never see or mark an OMP session
- [ ] #4 Users without OMP see no change
<!-- AC:END -->
