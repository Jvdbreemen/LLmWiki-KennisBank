---
id: TASK-276
title: Ship the native Hermes hook plugin
status: Done
assignee: []
created_date: '2026-12-28T16:42:53Z'
updated_date: '2026-12-28T16:43:04Z'
field_updated_at:
  status: '2026-12-28T16:43:04.249Z'
  content: '2026-12-28T16:43:04.249Z'
labels:
  - hermes
  - hooks
dependencies: []
priority: high
type: feature
ordinal: 199900
workflow_history:
  - at: '2026-12-28T16:42:55Z'
    status: To Do
  - at: '2026-12-28T16:43:04Z'
    from: To Do
    status: Done
    checked: {ac: [1, 2]}
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Add the native Hermes plugin that bridges on_session_start/on_session_end/pre_llm_call/pre_tool_call/post_compaction to the vault Python hooks and switch MCP registration to non-interactive hermes config set.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 hermes/plugin.yaml + __init__.py implemented and installed+enabled by install_hermes with python.txt pointer
- [x] #2 legacy pre_llm_call kb-recall-hermes shell hook removed after backup; tests cover hooks and migration
<!-- AC:END -->

## Final Summary

<!-- SECTION:FINAL_SUMMARY:BEGIN -->
Added hermes/plugin.yaml + hermes/__init__.py bridging on_session_start, on_session_end, pre_llm_call, pre_tool_call, post_compaction to vault hooks; installer copies plugin to HERMES_HOME/plugins/kennisbank, writes python.txt, enables with hermes plugins enable --no-allow-tool-override, switches MCP registration to non-interactive hermes config set, migrates legacy kb-recall-hermes.py shell hook with backup. Verified on machine: plugin enabled, MCP listed, hooks list clean, tests/test_hermes_plugin.py passes.
<!-- SECTION:FINAL_SUMMARY:END -->
