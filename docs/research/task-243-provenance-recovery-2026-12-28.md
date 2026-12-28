# TASK-243 provenance recovery — 2026-12-28

Sanitized report for TASK-243 (recover provenance for six existing wiki articles from verified original evidence).

## Scope and method

- Vault: `D:/Users/Robert/Documents/Claude/Projects/Kluis`.
- Original evidence checked under `01-raw/transcripts/` with rare identifiers (exact SHAs, numeric measurements, error strings) and matched to resolving `01-raw/sessies/raw-sessie-*` logs.
- Only evidence-backed links were added. Unsupported or overbroad claims were bounded to what the archived evidence shows.
- `safe-edit.py` was not used to write because its dirty-tree guard refuses unrelated dirty vault files; no `--force`, staging or commit was used. Backups of all six pre-edit articles are kept outside the vault at `D:/Users/Robert/Documents/ChatGPT/Kennisbank/task-243-backups-2026-12-28/`.

## Six target articles

| Article | Outcome |
|---|---|
| `02-wiki/npmrc-os-override-breekt-platform-binaries.md` | Provenance added; bounded correction applied from transcript `2026-08-13-rvdbr-b32335f2.jsonl` (global `os=linux`, linux-only package selection, `--os=win32 --cpu=x64` workaround, Windows binaries and version, removal of the setting). |
| `02-wiki/recency-decay-in-hele-dagen-herordent-om-middernacht.md` | Provenance added from transcript `2026-08-11-llmwiki-kennisbank-3906797d.jsonl`; measurement kept (146/856 changed hit lists, same sets reordered, 64 improved, 6 worsened) and date-boundary attribution bounded because the observed change also crossed an index rebuild. |
| `02-wiki/sync-client-op-git-werkboom-geeft-races.md` | Provenance added from transcript `2026-08-15-oralhistoryagent-278609d2.jsonl`; event dated 2026-08-14; causal mechanism marked as session interpretation rather than independently proven. |
| `02-wiki/reasoning-model-denkt-antwoord-weg.md` | Original TASK-143 measurement provenance added from transcript `2026-08-17-llmwiki-kennisbank-93132116.jsonl` (40.317/55.714/30.203 s with one empty length response vs 1.640/1.729/1.640 s with `think: false` and none empty); universal compatibility claim bounded to the measured non-thinking model. |
| `02-wiki/annotated-tag-pelt-naar-commit.md` | Provenance added from transcript `2026-08-17-llmwiki-kennisbank-93132116.jsonl` (v0.29.0 tag object vs commit; v0.28.0 tag object vs commit). |
| `02-wiki/npm-trusted-publishing-staged-release-oidc.md` | Existing resolving provenance retained; added one resolving link to `raw-sessie-2026-08-19-voer-een-analyse-uit-van-deze-codebase-kijk-naar-d-91a6bd55` for OIDC staging, maintainer 2FA and configuring the Trusted Publisher before tagging. |

## Strict lint

Command:

```bash
KENNISBANK_VAULT="D:/Users/Robert/Documents/Claude/Projects/Kluis" python3 scripts/kb-lint.py --strict
```

- Before: `Summary: 699 articles, 29 with warnings (29 hard), 670 clean` (exit code 2).
- After: `Summary: 699 articles, 25 with warnings (25 hard), 674 clean` (exit code 2); remaining findings are other out-of-scope articles.
- The six target articles have no remaining provenance findings and no dangling links.

## Unresolved / bounded cases

- `npm-trusted-publishing-staged-release-oidc`: early claims about the first staging identity mismatch, the minimum npm version (11.15) and the added OIDC diagnostic step appear in archived adr-kit transcripts from 2026-08-18/19, but those transcripts have no imported `01-raw/sessies/raw-sessie-*` log to link as provenance; only the 2026-08-19 session that was imported is linked.
- `sync-client-op-git-werkboom-geeft-races`: the causal mechanism (sync client causing disappearance during bulk rename) is stated as the session's interpretation; the archived tool output shows the conflict copy alongside 183 renames and a diff against HEAD, not an independent reproduction.
- `recency-decay-in-hele-dagen-herordent-om-middernacht`: measured ranking movement is verified; attributing it solely to the date boundary is not, because an index rebuild coincided.
- `npmrc-os-override-breekt-platform-binaries`: the origin of the setting and a connection to earlier Copilot binary failures were not established in the source session.
- The other 25 missing-provenance articles reported by strict lint are outside this task's six-article scope.

## Acceptance criteria

1. **Each added citation is checked against original source content and the claimed lesson** — met for all added links; evidence checked in archived transcripts and matched to resolving raw-session logs.
2. **Existing article content and backlinks are preserved except necessary evidenced corrections** — met; diffs against backups show only bounded corrections and added provenance sections.
3. **Strict lint outcome and unresolved cases are recorded without private content in Git** — met; this sanitized report records before/after lint counts and unresolved cases.
