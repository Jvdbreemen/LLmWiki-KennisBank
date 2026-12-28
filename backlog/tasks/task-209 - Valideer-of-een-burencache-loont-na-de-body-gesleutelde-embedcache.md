---
id: TASK-209
title: Valideer of een burencache loont, na de body-gesleutelde embedcache
status: Done
assignee: []
created_date: '2026-08-23T10:41:00Z'
updated_date: '2026-12-28T17:56:40Z'
field_updated_at:
  status: '2026-12-28T17:56:40.233Z'
  content: '2026-12-28T17:56:40.233Z'
labels:
  - performance
  - agent-geheugen
dependencies: []
ordinal: 173700
workflow_history:
  - at: '2026-12-28T17:56:40Z'
    from: In Progress
    status: Done
    checked: {ac: [3, 4]}
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
De burenberekening (neighbour_map, drempel 0.75) is de langste pass van de sweep: gemeten 23m52s over 4077 memories, elke run opnieuw. Een cache lijkt aantrekkelijk, maar de invalidatie is verraderlijk: een NIEUWE memory verandert de burenlijst van BESTAANDE memories, dus een cache per pad wordt stil ongeldig. Dat is precies de faalvorm die deze codebase elders juist uitroeit.

Meet daarom eerst of het probleem na PR #158 (embedcache gesleuteld op de body ipv de filebytes) uberhaupt nog bestaat. Voor die fix zag een run 701 gewijzigde bestanden in 6 uur, maar het overgrote deel daarvan waren statuswissels unverified -> current die de vector niet raken. Verwachting, expliciet nog niet gemeten: het aantal memories met een ECHT gewijzigde vector per run valt terug van honderden naar tientallen. Klopt dat, dan is de burenkaart incrementeel bijwerken eenvoudiger en veiliger dan cachen met invalidatie, en is een cache overbodig.

Metingen die de beslissing dragen:
1. Aantal memories per sweep-run waarvan text_hash daadwerkelijk wijzigt (niet file_hash).
2. Tijd van neighbour_map bij die delta, tegen de 23m52s van een volledige herberekening.
3. Of _neighbours_from_index al genoeg schaalt: die pass gebruikt sqlite-vec en is aantoonbaar exact (vec0 sorteert op afstand, dus onder de drempel kan er niets meer boven zitten). De kosten zitten in 4077 opeenvolgende queries met een groeiend venster, niet in brute force.

Besluit expliciet ook de uitkomst 'geen cache bouwen'. Dat is een geldig resultaat en goedkoper dan een cache met een invalidatieregel die niemand kan uitleggen.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 Gemeten: aantal memories per run met een gewijzigde text_hash, na PR #158, over minimaal 3 sweep-runs
- [ ] #2 Gemeten: looptijd van neighbour_map bij die delta, afgezet tegen 23m52s voor de volle 4077
- [x] #3 Beslissing vastgelegd met cijfers: incrementeel bijwerken, cachen, of niets doen
- [x] #4 Als er gecacht wordt: de invalidatieregel is opgeschreven en dekt het geval dat een nieuwe memory de buren van bestaande memories verandert
<!-- AC:END -->

## Implementation Plan

<!-- SECTION:PLAN:BEGIN -->
1. Inspect post-PR-158 sweep archives, index/cache schemas, and neighbour_map paths read-only; identify real run IDs and available text_hash evidence without treating repeated snapshots as sweeps.
2. Start with failing tests for a task-specific read-only collector/benchmark. Keep changes limited to TASK-209, task209 measurement code/tests, and sanitized docs/research/task-209-*.md.
3. Measure existing local neighbour calculation off the hot path with no model calls or writes to vault memories, settings, indexes, or caches. Report bounded samples and full measurements distinctly.
4. Record counts, timings, provenance limitations, and a numeric cache/incremental/no-change decision. If AC1 cannot be established, provide safe prospective support and leave the missing requirements open.
<!-- SECTION:PLAN:END -->

## Implementation Notes

<!-- SECTION:NOTES:BEGIN -->
Integrated read-only snapshot/compare/index-image benchmark support; 17 tests passed in 0.93s. A bounded real-index probe made 1222 KNN queries in 40.003s over a 4712-memory snapshot but did not complete. Legacy file hashes are incomparable, not evidence of 4712 body edits. Zero natural post-body-cache sweep runs proved; do not close AC1 or claim matched speedup. See docs/research/task-209-neighbour-measurement-preflight-2026-09-08.md.

Full-suite run on clean 8c323a0: 2018 passed, 4 skipped, 1 failed in 636.13s. The sole failure was the repository test-discovery meta-guard: the new 17 measurements were module-level pytest functions. Converted them to unittest.TestCase without adding an allowlist exception; isolated temp vaults, closed SQLite connections and retained all 17 checks. Focused pytest including the discovery guard: 20 passed in 3.19s. Independent unittest discover: all 17 found and passed in 0.420s. Runtime benchmark behavior and the zero proven natural-sweep count are unchanged.

2026-12-28 decision: build no neighbour cache; keep _neighbours_from_index. Decision record: docs/research/task-209-neighbour-decision-2026-12-28.md. Numbers available: historical full pass 1432s/4077 memories; preflight bounded index probe 1222 KNN queries in 40.003s (5,016 docs, 4,712 current vectors, dim 2560) without completing; live cache today 4,072 entries all 16-char sha256 (TASK-210 done). AC1/AC2 remain unproven: zero natural post-body-cache sweep runs with captured text_hash deltas and no completed matched timing (a fresh benchmark attempt against the current layout-3 index image failed with a SQLite OperationalError on image load). AC4 is N/A because no cache is built. Closed as a documented no-cache decision, not as a proven speedup.
<!-- SECTION:NOTES:END -->
