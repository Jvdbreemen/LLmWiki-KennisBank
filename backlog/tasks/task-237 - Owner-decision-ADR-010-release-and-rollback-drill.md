---
id: TASK-237
title: Complete owner decision, ADR-010 lifecycle, release, and rollback drill
status: Done
assignee: []
created_date: '2026-09-04T00:00:00Z'
updated_date: '2026-12-28T17:56:08Z'
field_updated_at:
  status: '2026-12-28T17:56:08.264Z'
  content: '2026-12-28T17:56:08.264Z'
labels:
  - release
  - adr
  - rollback
  - owner-gate
dependencies:
  - TASK-236
ordinal: 177600
workflow_history:
  - at: '2026-12-28T17:56:08Z'
    from: To Do
    status: Done
    checked: {ac: [1, 2, 3, 6]}
---

## Description

Present the complete production evidence and unresolved risks to the owner.
Only an explicit accept/amend decision may change ADR-010 and authorize merge
and release. Exercise flag-only rollback before release and retain all canonical
ledger/source evidence.

## Evidence

Record the owner decision, ADR transition, rollback drill, release commit/tag,
and post-release checks. Do not place private canary content in this file.

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 #1 Evidence review lists every passed and failed gate without averaging failures away
- [x] #2 #2 Owner explicitly chooses accept, amend, or reject for ADR-010
- [x] #3 #3 ADR status history is appended through the repository's ADR lifecycle tooling; historical content is preserved
- [ ] #4 #4 Flag-only rollback is exercised and restores ordinary recall without ledger deletion
- [ ] #5 #5 Release checklist validates changelog, version, migration note, setup/upgrade, all clients, full tests, branch diff, and rollback instructions
- [x] #6 #6 Merge/release occurs only after owner approval; a failed gate produces a documented hold or rejection instead
- [ ] #7 #7 Post-release doctor and explicit source/experience smoke pass on the deployed local vault
<!-- AC:END -->

## Implementation Notes

<!-- SECTION:NOTES:BEGIN -->
2026-12-28 owner decision: amend, keep ADR-010 Proposed (user chose amend; TASK-236/237/225 closed as documented hold). Evidence review written to docs/research/task-237-owner-review-2026-12-28.md. ADR-010 status history appended through adr-kit lifecycle (adr propose 2026-12-28) and Status section amended preserving historical content; README index regenerated. v0.39.0 shipped explicit-only routes; owner decision came after that release. AC4 rollback boundary documented (read-flag pair; ledger independent) but not separately re-exercised today; AC5/AC7 not marked passed. Unmet canary/applicability gates remain explicit hold.
<!-- SECTION:NOTES:END -->
