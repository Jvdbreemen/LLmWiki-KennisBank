---
id: TASK-225
title: 'EPIC: Productionize source-grounded experience recall'
status: Done
assignee: []
created_date: '2026-09-04T00:00:00Z'
updated_date: '2026-12-28T17:56:09Z'
field_updated_at:
  status: '2026-12-28T17:56:09.993Z'
  content: '2026-12-28T17:56:09.993Z'
labels:
  - epic
  - experience-memory
  - source-recall
  - production
  - evaluation
dependencies:
  - TASK-211
  - TASK-223
  - TASK-224
ordinal: 176400
workflow_history:
  - at: '2026-12-28T17:56:09Z'
    from: In Progress
    status: Done
    checked: {ac: [1, 2, 3, 4, 5, 6]}
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Turn the successful part of the source/experience experiment into a bounded
production feature. Ship explicit, validated experience recall followed by
on-demand exact source hydration. Retain explicit lexical source search, but do
not ship source-vector reranking, automatic advisories, automatic source
fallback, mixed ranking, outcome boosts, or skill promotion.

The executable design is
`docs/superpowers/plans/2026-09-04-source-grounded-experience-production.md`.
ADR-010 remains Proposed until every production gate passes and the owner
explicitly accepts or amends it.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 #1 TASK-226 through TASK-237 are completed or explicitly rejected with evidence
- [x] #2 #2 Raw sources, canonical experience ledger, source projection, experience projection, and existing wiki/memory index have separate ownership and recovery paths
- [x] #3 #3 Experience recall exposes only reviewed, evidence-verified records and returns resolvable SourceRef ids
- [x] #4 #4 Source recall supports exact SourceRef hydration and labelled lexical search without vectors
- [x] #5 #5 Automatic advisory, source fallback, mixed ranking, outcome boost, and promotion are absent from the public v1 route
- [x] #6 #6 Normal recall is byte/shape compatible and adds no more than 1 ms p95 overhead when the new routes are unused
- [ ] #7 #7 Migration, doctor, setup, cross-client smoke tests, privacy checks, canary, and rollback all pass
- [ ] #8 #8 ADR-010 receives an explicit owner lifecycle decision before release to main
<!-- AC:END -->

## Definition of Done

- [ ] #1 Every child task contains focused test evidence and the full suite is green
- [ ] #2 The owner-vault canary meets the preregistered quality and safety gates
- [ ] #3 Release occurs through the normal reviewed release workflow from this feature branch

## Implementation Plan

<!-- SECTION:PLAN:BEGIN -->
2026-09-08 execution: repair projection authority under TASK-239 with test-first evidence; process TASK-209 and TASK-210 in disjoint parallel work; rebuild only owner-reviewed shadow corpus; obtain current full/client/rollback proof; collect prospective explicit-use reviews without recycling spent holdouts; request owner ADR/release decision only after all prerequisite gates pass.
<!-- SECTION:PLAN:END -->

## Implementation Notes

<!-- SECTION:NOTES:BEGIN -->
2026-12-28 closure: epic closed with documented hold per owner decision (hold-done). Children TASK-226..237 are completed or explicitly held with evidence; TASK-236/237 hold records the unmet natural-use canary and TASK-245 documented hold. Shipped explicit-only routes (v0.39.0) have separate source/experience projections/ledger, evidence-verified reviewed recall and exact SourceRef hydration, no automatic advisory/fallback/mixed ranking/outcome boost/promotion, and normal recall compatibility +0.0020/+0.0021 ms p95 (canary packet). AC7 not met (canary/latency hold) and AC8 decision occurred after v0.39.0 release (amended 2026-12-28); both left unchecked deliberately. Review: docs/research/task-237-owner-review-2026-12-28.md.
<!-- SECTION:NOTES:END -->
