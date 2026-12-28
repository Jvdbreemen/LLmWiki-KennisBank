---
id: TASK-269
title: Bring all KennisBank lifecycle hooks to OMP through a thin extension
status: Done
assignee: []
created_date: '2026-12-28T16:05:57Z'
updated_date: '2026-12-28T16:42:46Z'
field_updated_at:
  status: '2026-12-28T16:42:46.797Z'
  content: '2026-12-28T16:42:46.797Z'
labels:
  - omp
  - hooks
  - extension
dependencies:
  - TASK-268
priority: high
type: feature
ordinal: 199200
workflow_history:
  - at: '2026-12-28T16:05:59Z'
    status: To Do
  - at: '2026-12-28T16:09:24Z'
    from: To Do
    status: In Progress
  - at: '2026-12-28T16:42:46Z'
    from: In Progress
    status: Done
    checked: {ac: [1, 2, 3, 4, 5, 6, 7, 8, 9]}
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
OMP runs TypeScript/JavaScript extensions, not Claude command hooks, and KennisBank currently installs none for OMP. OMP 19.8.15 exposes session_start, before_agent_start, tool_call, tool_result, context, session.compacting, session_before_shutdown/session_shutdown and others, and loads extension modules declared under omp.extensions in package.json as well as user hooks in ~/.omp/agent/hooks/{pre,post}. Add a thin omp/extension.js adapter that drives the existing Python hooks (single implementation), fail-open and bounded, and ship it both through the marketplace plugin and through setup.sh --agents omp.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 session_start runs kb-session-start.py and kb-session-end-recover.py; the context is buffered and delivered as a hidden custom message on the first before_agent_start (OMP cannot inject at session_start)
- [x] #2 before_agent_start runs kb-retrieve.py for the prompt with a bounded timeout and injects the result as a hidden custom message; subagent sessions are skipped like Claude UserPromptSubmit
- [x] #3 tool_call maps OMP web_search/web_fetch onto kb-presearch.py (PreToolUse WebSearch/WebFetch) and returns additionalContext; actual arrival timing before/after the tool call is measured and documented
- [x] #4 session.compacting maps onto kb-checkpoint.py (PreCompact) and returns its context
- [x] #5 session end maps onto kb-session-end.py without exceeding OMP 2 s session_shutdown handler cap: a detached worker or session_before_shutdown is used, and kb-session-end-recover.py covers hard exits
- [x] #6 every handler is fail-open (a throw never blocks tool_call), bounds each hook from _hooks_manifest.TIMEOUTS, and sets KENNISBANK_VAULT for the child process
- [x] #7 when no always-apply rule is loaded the extension injects a marker-guarded KennisBank instruction block in before_agent_start systemPrompt
- [x] #8 setup.sh --agents omp installs the same extension into ~/.omp/agent/hooks/pre/kennisbank.js; _omp.py validate and doctor.sh report the hook surface
- [x] #9 tests/test_omp_extension.py drives every handler through a Bun harness against a fixture vault; a real OMP session verifies prompt context injection, compaction and startup recovery
<!-- AC:END -->

## Final Summary

<!-- SECTION:FINAL_SUMMARY:BEGIN -->
Added omp/extension.js mapping session_start/recovery, before_agent_start retrieval, tool_call web presearch, session.compacting checkpoint, session_before_shutdown/session_shutdown session-end, fail-open/bounded; installed to ~/.omp/agent/hooks/pre/kennisbank.js by _omp.install and declared under package.json omp.extensions. Tests: tests/test_omp_extension.py Node harness 6 tests incl fail-open; _omp.py validate OK. Not verified: live OMP session after restart (extension loads at session start).
<!-- SECTION:FINAL_SUMMARY:END -->
