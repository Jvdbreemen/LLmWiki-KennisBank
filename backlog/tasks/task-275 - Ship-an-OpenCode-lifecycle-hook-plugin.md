---
id: TASK-275
title: Ship an OpenCode lifecycle hook plugin
status: Done
assignee: []
created_date: '2026-12-28T16:42:52Z'
updated_date: '2026-12-28T16:43:03Z'
field_updated_at:
  status: '2026-12-28T16:43:03.004Z'
  content: '2026-12-28T16:43:03.004Z'
labels:
  - opencode
  - hooks
dependencies: []
priority: high
type: feature
ordinal: 199800
workflow_history:
  - at: '2026-12-28T16:42:53Z'
    status: To Do
  - at: '2026-12-28T16:43:03Z'
    from: To Do
    status: Done
    checked: {ac: [1, 2]}
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Upgrade the generated OpenCode plugin from maintenance-only to a full lifecycle adapter over the vault Python hooks, including jsonc config support.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 generated plugin maps chat.message/system transform to session start + kb-retrieve, tool.execute.before to kb-presearch, experimental.session.compacting to kb-checkpoint, session.deleted to kb-session-end, session.idle to maintenance and exports KENNISBANK_VAULT
- [x] #2 installer updates existing opencode.jsonc in place and never creates a duplicate opencode.json
<!-- AC:END -->

## Final Summary

<!-- SECTION:FINAL_SUMMARY:BEGIN -->
Rewrote OpenCode plugin generator in install-agent-envs.py: maps chat.message/system transform -> kb-session-start + kb-session-end-recover + kb-retrieve, tool.execute.before websearch/webfetch -> kb-presearch, experimental.session.compacting -> kb-checkpoint, session.deleted -> kb-session-end, session.idle -> maintenance, shell.env -> KENNISBANK_VAULT; pause-aware; instance dedupe. Installer updates existing opencode.jsonc in place. Verified: tests/test_opencode_hooks.py (bun harness) + install on machine wrote ~/.config/opencode/plugins/kennisbank.js and updated opencode.jsonc; combined validation PASS.
<!-- SECTION:FINAL_SUMMARY:END -->
