---
id: TASK-245
title: Address automated experience evaluation release gaps
status: Done
assignee: []
created_date: '2026-09-09T17:41:00Z'
updated_date: '2026-12-28T17:43:33Z'
field_updated_at:
  status: '2026-12-28T17:43:33.326Z'
  content: '2026-12-28T17:43:33.326Z'
labels:
  - evaluation
  - experience
  - pilot
dependencies:
  - TASK-244
ordinal: 184600
workflow_history:
  - at: '2026-12-28T17:43:33Z'
    from: In Progress
    status: Done
    checked: {ac: [2, 3]}
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Resolve the specific gaps measured by the completed autonomous evaluation in
TASK-244. This item replaces an accidentally duplicated evaluation task; it
does not represent a second successful evaluation.

Evidence: `docs/research/automated-experience-regression-evidence-2026-09-09.md`.
No additional owner case-label batch is required for the engineering work.
Keep production read flags unchanged until the resulting acceptance evidence
and deployment prerequisites support activation.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 Define and test mixed wiki/raw provenance handling before implementation; trace supporting raw evidence without broadening approved roots or silently discarding required evidence, and retain unresolved fixtures in the full denominator
- [x] #2 Add applicability/abstention failure tests before implementation; calibrate only on a separate development set and freeze new evaluation inputs before testing, targeting >=90% negative no-hit specificity without sacrificing the >=85% positive hit@3 criterion. **Tests and calibration are complete, and a supplemental 24-case probe across four additional raw sessions reproduced the failure mode; no tested arm meets both gates and no production policy is selected.**
- [x] #3 Measure and address gateway p95 <=250 ms under both ordinary and concurrent maintenance load; measure actual query embedding plus gateway latency separately and preserve initial failed runs. **Gateway and embedding measurements are complete; ordinary end-to-end p95 is 249.6 ms, concurrent p95 is 282.2 ms.**
- [x] #4 Repeat source freshness, exact reconstruction, candidate filtering and prohibited-mode checks; no production memory/review promotion or telemetry contamination from evaluation
- [x] #5 Publish content-safe before/after evidence, input/runtime hashes and limitations; do not substitute fixture eligibility or model judgments for canonical review or observed natural-use outcomes
<!-- AC:END -->

## Implementation Plan

<!-- SECTION:PLAN:BEGIN -->
1. Reproduce the 13 mixed-provenance exclusions and explain which raw evidence
   actually supports each bounded lesson. Preserve original labels and refs.
2. In a separate workstream, create an independent applicability development
   set from source-grounded examples. Test common-word-only and related-but-
   unsupported matches; do not select thresholds on the spent ten negatives.
   Add a source-diverse supplemental probe before interpreting any threshold,
   while keeping the sealed holdout unopened and outside policy selection.
3. Profile database/extension opening, vector retrieval and concurrent resource
   use separately; do not attribute the initial latency failure to a cause
   without measurements.
4. Freeze regression and new evaluation expectations, implement only justified
   fixes, then run the complete evidence packet autonomously. Keep historical
   A/B utility separate from new ranking and source-integrity results.
<!-- SECTION:PLAN:END -->

## Implementation Notes

<!-- SECTION:NOTES:BEGIN -->
2026-12-28 closure: engineering evidence complete in docs/research/task245-evaluation-evidence-2026-09-10.md + protocol. Applicability/abstention failure tests and calibration completed (development split plus 24-case four-session supplemental probe); no tested arm met both gates (>=85% hit@3 and >=90% negative specificity), so no production policy was selected and production recall stays unchanged. Gateway+embedding latency measured separately: ordinary end-to-end p95 249.6 ms, concurrent-maintenance p95 282.2 ms; initial failed run preserved and concurrent target not met. Focused tests today: tests/test_applicability_eval_runner.py + test_automated_experience_eval.py 19 passed; test_experience_applicability.py + test_source_recall_latency.py + test_experience_production_recall.py 20 passed. This is a documented hold/outcome per the frozen protocol, not a shipped failing heuristic.
<!-- SECTION:NOTES:END -->

## Current evidence

The content-safe aggregate report is
`docs/research/task245-evaluation-evidence-2026-09-10.md`. It records the
private artifact hashes and limitations without copying queries, lesson text,
raw passages, or source paths into the repository. The development split is
sealed from the holdout. The supplemental diversity probe is private and
explicitly not a replacement for the preregistered split or a holdout result.
Since no applicability policy cleared both gates and concurrent real embedding
plus gateway latency exceeded the target, production read flags remain
unchanged and no third automatic memory route is wired.
The combined exploratory 60-case/10-record run reached only 63.3% hit@3 at
93.3% negative specificity for qwen3-embedding:4b, so it strengthens the
diagnosis but does not change the release decision.
