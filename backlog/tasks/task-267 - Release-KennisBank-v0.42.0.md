---
id: TASK-267
title: Release KennisBank v0.42.0
status: Done
assignee:
  - '@claude'
created_date: '2026-12-22T01:06:38Z'
updated_date: '2026-12-22T02:44:50Z'
labels: []
dependencies: []
ordinal: 199600
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Release the prompt hook speed-up (TASK-265), the OMP session import (TASK-266) and sweep-chain.py (TASK-248) as v0.42.0.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 Changelog, both READMEs and the compare links name v0.42.0
- [x] #2 CI and the Copilot review are processed before the merge
- [x] #3 The tag points at the verified merge commit on origin/main
<!-- AC:END -->

## Implementation Notes

<!-- SECTION:NOTES:BEGIN -->
AC#1 The documentation tests pass; CI on the merged head is green.

AC#2 Three Copilot reviews with 14, 10 and 5 comments, processed in PR #191. One part was left: a redirect sent by the user's own Ollama on loopback is followed. The last two commits had CI and no further review.

AC#3 git rev-list -n1 v0.42.0 gives 5ea4ff4, the merge commit on origin/main. The release body holds 30559 characters.
<!-- SECTION:NOTES:END -->
