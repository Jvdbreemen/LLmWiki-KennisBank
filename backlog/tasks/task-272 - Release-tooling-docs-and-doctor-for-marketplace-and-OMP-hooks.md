---
id: TASK-272
title: Release tooling, docs and doctor for marketplace and OMP hooks
status: Done
assignee: []
created_date: '2026-12-28T16:06:04Z'
updated_date: '2026-12-28T16:42:50Z'
field_updated_at:
  status: '2026-12-28T16:42:50.654Z'
  content: '2026-12-28T16:42:50.654Z'
labels:
  - release
  - docs
  - doctor
dependencies:
  - TASK-268
  - TASK-269
  - TASK-270
  - TASK-271
priority: medium
type: docs
ordinal: 199500
workflow_history:
  - at: '2026-12-28T16:06:06Z'
    status: To Do
  - at: '2026-12-28T16:42:50Z'
    from: To Do
    status: Done
    checked: {ac: [1, 2, 3, 4, 5]}
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Bring documentation, doctor, agent-status and the release procedure in line with plugin distribution and OMP lifecycle hooks, and fix the Git Bash false negative in the MCP interpreter check found during the 2026-12-28 review.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 AGENTS.md, README(.nl), docs/AGENT-INSTALL.md and docs/agent-integrations.md document marketplace install for Claude Code and OMP and no longer claim OMP has no lifecycle hooks
- [x] #2 the OMP rule text and setup.sh docs describe the extension hooks accurately
- [x] #3 doctor.sh reports plugin install mode, vault pointer and OMP hook wiring read-only, and the MCP interpreter check succeeds for a Windows backslash interpreter path under Git Bash
- [x] #4 the release skill bumps marketplace.json, plugin.json, package.json and CHANGELOG in one step and CI validates the manifests and skill sync
- [x] #5 CI runs the new packaging, launcher, extension and docs-consistency tests
<!-- AC:END -->

## Final Summary

<!-- SECTION:FINAL_SUMMARY:BEGIN -->
Docs updated (AGENTS.md, README/README.nl, docs/agent-integrations.md, docs/AGENT-INSTALL.md, POST-INSTALL.md, CONFIGURATION.md, CHANGELOG, ADR-013); doctor adds plugin/pointer/pause lines and fixes Windows interpreter path check; scripts/sync-plugin-version.py + build-plugin-skills.py and tests added; _has_hermes_mcp_config rewritten to fast line scan (regex hung on large config); validate PASS in 3.9s. Tests: 106 relevant tests pass.
<!-- SECTION:FINAL_SUMMARY:END -->
