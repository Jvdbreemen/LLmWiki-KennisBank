# TASK-237 owner review — 2026-12-28

Status: owner chose **amend, keep Proposed** for ADR-010. TASK-225/236/237 are
closed as a documented hold (owner decision 2026-12-28); no gate that failed is
claimed as passed.

## Gate review (from TASK-236 packet and TASK-245 evidence)

| Gate | State | Evidence |
| --- | --- | --- |
| Source provenance / candidate leakage | source pass, experience absent | 10/10 source reconstructions, provenance precision 1.000, leakage 0 |
| Locked experience regression hit@3 / precision | pass, historical evidence | immutable 70-case aggregate; not a new holdout |
| Normal recall compatibility / overhead | pass | shape identical; +0.0020 / +0.0021 ms p95 |
| Warm route latency budgets | pass, ordinary | experience 129.338 ms, source FTS 129.071 ms, exact hydration 16.671 ms |
| Failure injection / recovery | pass | focused failure-injection suite green |
| Ten source reconstructions before experience canary | pass | 10/10; experience canary not started |
| Twenty natural explicit experience reviews | **unmet (hold)** | 0/20 naturally occurring explicit recalls; ledger today: 3267 events, 3267 outcomes, 1 review |
| Applicability gates (TASK-245) | **unmet documented hold** | no tested arm reached both >=85% hit@3 and >=90% negative specificity; no production policy selected |
| Gateway latency under maintenance (TASK-245) | **unmet documented hold** | ordinary p95 249.6 ms passes; concurrent-maintenance p95 282.2 ms fails; initial failed run preserved |
| ADR-010 owner lifecycle | amended, still Proposed | `adr propose` appended status history 2026-12-28 via adr-kit |

## Owner decision and release state

- v0.39.0 shipped the explicit-only source/experience routes before this owner
  lifecycle decision; production defaults stayed off and automatic advice,
  fallback, mixed ranking, boosts, and promotion stayed absent.
- The owner chose **amend, keep Proposed**: acceptance remains gated on the
  natural-use experience canary (TASK-236 AC7), and TASK-245 records the
  applicability/latency hold. No gate was averaged away.
- Flag-only rollback boundary remains the existing setting pair
  (`source_explicit_recall`, `experience_explicit_recall`): ordinary recall and
  the canonical ledger are independent; disabling the routes does not delete
  ledger/source evidence. No additional production change was made today.
- Deployed-vault doctor after the v0.43.0 upgrade: 201 PASS, 3 WARN, 1 FAIL.
  The FAIL is pre-existing provenance lint (25 articles missing/dangling after
  TASK-243) and is outside TASK-237. Source/experience doctor lines report the
  explicit routes enabled and ledger/projection integrity OK; an independent
  explicit recall smoke was not run in this review.

## Residual hold

The hold is explicit: TASK-236 AC7 (0/20 natural reviews) and the TASK-245
applicability/latency gaps are not satisfied. Reopening acceptance needs a new
owner decision and new evidence; nothing in this review upgrades production
authority.
