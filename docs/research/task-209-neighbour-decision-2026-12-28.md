# TASK-209 decision — 2026-12-28

Decision: **build no neighbour cache**. Keep the production indexed neighbour
arm (`_neighbours_from_index`) as-is and revisit only with completed natural
sweep-run measurements. No invalidation rule is introduced.

## Available numbers

- Historical full neighbour computation before the indexed arm: 1,432 seconds
  (23m52s) over 4,077 memories.
- Preflight bounded real-index probe (2026-09-08, layout-era snapshot with 5,016
  indexed documents, 4,712 current memory vectors, dimension 2,560): 1,222 KNN
  queries in 40.003 seconds before the deliberate 40-second budget stopped it;
  the full pass did not complete.
- Active vault embedding cache checked on 2026-12-28: 4,072 entries, all
  `text_hash` and `hash` values 16-char SHA-256; the old md5 compatibility path
  is gone (TASK-210).
- Natural post-body-cache sweep runs with captured text-hash deltas: zero.
  Repeated snapshots are not counted as runs.

## What is not proven

The two required natural-sweep measurements (changed `text_hash` counts over at
least three completed post-upgrade runs, and a completed matched neighbour
timing) are not available. This decision does not claim a speedup and does not
mark those acceptance criteria passed. The bounded probe could not run against
the current layout-3 index image (SQLite operational error on the vector image
load), so no new timing is claimed.

## Rationale

The cache invalidation hazard (a new memory changes neighbours of existing
memories) outweighs an unproven latency win. Keeping the indexed arm avoids a
stale neighbour map; TASK-209 explicitly allows "no cache" as the cheaper valid
outcome. Reopen with three completed natural runs and a full matched timing if
maintenance latency becomes a measured bottleneck.
