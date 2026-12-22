---
id: TASK-266
title: Import closed OMP sessions as a source for the wiki
status: Done
assignee:
  - '@claude'
created_date: '2026-12-22T00:45:12Z'
updated_date: '2026-12-22T02:44:49Z'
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
- [x] #1 import-cc-history.py --source-format omp writes one metadata-only stub per closed session
- [x] #2 Sessions in use, unprobed or changed during reading are left for the next run
- [x] #3 The start notice and /destilleer never see or mark an OMP session
- [x] #4 Users without OMP see no change
<!-- AC:END -->

## Implementation Notes

<!-- SECTION:NOTES:BEGIN -->
Shipped in PR #191 (merge 5ea4ff4), released in v0.42.0.

AC#1 tests/test_omp_sessions.py; an import of a real store into a scratch vault gave 24 stubs, 0 errors, and 0 new on a second run.

AC#2 Leases and fingerprints are checked before reading and again before writing. Tests: a session opened during the import, an unprobed lease, a changed file.

AC#3 distill-notify.py pending() reads the archive only; OMP sessions need --list-pending --with-omp. On the real store the archive queue held 0 of the 24.

AC#4 Without a store nightly-dream.py runs no OMP import, and without omp on the PATH it leaves a note. Tests cover both.

Not tested: distilling an OMP session with a real model, a session held by a running OMP, and the store location on Linux and macOS outside unit tests.
<!-- SECTION:NOTES:END -->
