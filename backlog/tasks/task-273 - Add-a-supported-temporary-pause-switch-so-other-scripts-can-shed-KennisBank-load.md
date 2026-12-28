---
id: TASK-273
title: >-
  Add a supported temporary pause switch so other scripts can shed KennisBank
  load
status: Done
assignee: []
created_date: '2026-12-28T16:09:57Z'
updated_date: '2026-12-28T16:42:51Z'
field_updated_at:
  status: '2026-12-28T16:42:51.903Z'
  content: '2026-12-28T16:42:51.904Z'
labels:
  - hooks
  - performance
  - scripts
dependencies: []
priority: high
type: feature
ordinal: 199600
workflow_history:
  - at: '2026-12-28T16:09:58Z'
    status: To Do
  - at: '2026-12-28T16:42:51Z'
    from: To Do
    status: Done
    checked: {ac: [1, 2, 3, 4, 5, 6]}
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Local vault patches (OTGW kb-retrieve.py) needed to disable retrieval during firmware builds and test queues because the embedding model competes for memory/GPU, and upstream must not carry OTGW-specific code. Add a generic KennisBank pause mechanism that any external script can switch on/off with expiry: a vault-level JSON file with per-owner pauses and component scopes (retrieve, maintenance, embed, all), a kb-pause.py CLI, and gates in the prompt hooks, embedding seam, session-start maintenance launch and MCP/recall paths. OTGW keeps its local patches but can call the supported API instead.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 scripts/kb-pause.py on/off/status toggles a vault-level pause with --owner, --reason, --minutes/--until and --component retrieve,maintenance,embed,all
- [x] #2 pauses expire automatically; multiple owners coexist and off --owner removes only that owner's pause; writes are atomic
- [x] #3 scripts/_pause.py is the single gate used by kb-retrieve.py, kb-presearch.py, _embeddings.embed/warm_async, kb-session-start.py maintenance launch and the MCP recall path
- [x] #4 when paused, retrieval hooks emit one short notice and skip embedding; maintenance is not launched; embedding calls return the existing fail-soft empty result without contacting Ollama
- [x] #5 KENNISBANK_PAUSED=1 env override pauses all components for child processes
- [x] #6 tests cover CLI, expiry, owner scoping, component gating, hooks and embeddings; docs describe the switch without adding OTGW-specific code upstream
<!-- AC:END -->

## Final Summary

<!-- SECTION:FINAL_SUMMARY:BEGIN -->
Added scripts/_pause.py + scripts/kb-pause.py (on/off/status, owner, expiry, components retrieve/maintenance/embed/mcp/all, atomic writes, KENNISBANK_PAUSED env); gates in kb-retrieve, kb-presearch, _embeddings.embed/warm_async, kb-session-start maintenance/prewarm and kb-mcp recall; tests/test_kb_pause.py covers CLI, expiry, owner scoping, hooks, embed seam and MCP. Not included: OTGW-specific hooks (stay vault-local).
<!-- SECTION:FINAL_SUMMARY:END -->
