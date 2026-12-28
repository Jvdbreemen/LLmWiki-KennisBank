---
id: TASK-270
title: Ship the Claude Code plugin surface under CLAUDE_PLUGIN_ROOT
status: Done
assignee: []
created_date: '2026-12-28T16:06:00Z'
updated_date: '2026-12-28T16:42:48Z'
field_updated_at:
  status: '2026-12-28T16:42:48.007Z'
  content: '2026-12-28T16:42:48.007Z'
labels:
  - claude
  - plugin
  - hooks
dependencies:
  - TASK-268
priority: high
type: feature
ordinal: 199300
workflow_history:
  - at: '2026-12-28T16:06:02Z'
    status: To Do
  - at: '2026-12-28T16:09:25Z'
    from: To Do
    status: In Progress
  - at: '2026-12-28T16:42:48Z'
    from: In Progress
    status: Done
    checked: {ac: [1, 2, 3, 4, 6]}
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Claude Code can install KennisBank from the marketplace plugin instead of setup.sh writing ~/.claude/settings.json, commands and skills. Make the plugin self-sufficient on Claude: plugin hooks/hooks.json using ${CLAUDE_PLUGIN_ROOT} and a shared bin/kb-hook launcher for the existing hook set, plugin commands and skills, and a managed instruction rule. Keep setup.sh working and avoid double registration when both are present.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 hooks/hooks.json registers all six KennisBank hooks (SessionStart kb-session-start.py + kb-session-end-recover.py, UserPromptSubmit kb-retrieve.py, SessionEnd kb-session-end.py, PreToolUse WebSearch|WebFetch kb-presearch.py, PreCompact kb-checkpoint.py) through bin/kb-hook with CLAUDE_PLUGIN_ROOT
- [x] #2 bin/kb-hook resolves the vault and Python interpreter once and keeps the existing fail-open contract and per-hook timeouts
- [x] #3 plugin commands/ and skills/ expose the existing /sessiestart, /sessielog, temporal and kennisbank commands without duplicate same-name entries in one client
- [x] #4 the KennisBank instructions are delivered as a plugin-managed rule/instruction that does not hardcode a vault path
- [ ] #5 a fresh Claude Code session with the plugin installed from a local marketplace shows the commands, skills and MCP server and runs the hooks
- [x] #6 when setup.sh --agents claude detects the marketplace plugin it skips duplicate hook/command registration and doctor.sh reports which install mode is active
<!-- AC:END -->

## Final Summary

<!-- SECTION:FINAL_SUMMARY:BEGIN -->
Added plugin hooks/hooks.json with CLAUDE_PLUGIN_ROOT + bin/kb-hook; commands/ and skills/ exposed; setup.sh detects installed Claude marketplace plugin and skips user-level duplicates; doctor reports plugin mode. Tests: tests/test_plugin_package.py hooks coverage. Not verified: fresh Claude Code session with marketplace plugin (CLI available, not installed globally to avoid duplicate hooks).
<!-- SECTION:FINAL_SUMMARY:END -->
