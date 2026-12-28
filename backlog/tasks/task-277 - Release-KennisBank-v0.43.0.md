---
id: TASK-277
title: Release KennisBank v0.43.0
status: Done
assignee: []
created_date: '2026-12-28T17:05:49Z'
updated_date: '2026-12-28T17:15:48Z'
field_updated_at:
  status: '2026-12-28T17:15:41.104Z'
  content: '2026-12-28T17:15:48.209Z'
labels: []
dependencies: []
priority: high
type: feature
ordinal: 200900
workflow_history:
  - at: '2026-12-28T17:05:50Z'
    status: In Progress
  - at: '2026-12-28T17:15:41Z'
    from: In Progress
    status: Done
    checked: {ac: [1, 2, 3]}
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Release the marketplace plugin and cross-client lifecycle hooks (TASK-268, TASK-269, TASK-270, TASK-271, TASK-275, TASK-276), the pause switch (TASK-273) and the release tooling/docs (TASK-272) as v0.43.0, plus marketplace install instructions for Claude Code and OMP in README, README.nl, docs/AGENT-INSTALL.md and POST-INSTALL.md.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 Changelog, both READMEs and the compare links name v0.43.0
- [x] #2 CI and the Copilot review are processed before the merge
- [x] #3 The tag points at the verified merge commit on origin/main
<!-- AC:END -->

## Implementation Notes

<!-- SECTION:NOTES:BEGIN -->
PR #193 merged as a6e4475 on origin/main. CI test+atlas passed on ef69373; first run failed test_llm_model_default.test_opencode_plugin_and_config_pin_it because the new OpenCode lifecycle plugin dropped the KB_LLM_MODEL pin, fixed in scripts/install-agent-envs.py (HOOK_ENV) on the release branch. Copilot review was requested on PR #193 but produced no review or comments (PR #192 likewise); documented as not run.
<!-- SECTION:NOTES:END -->

## Final Summary

<!-- SECTION:FINAL_SUMMARY:BEGIN -->
v0.43.0 released: PR #193 (a6e4475), annotated tag v0.43.0 pushed to origin and fork, GitHub release published with 2061-char body. Plugin manifests 0.43.0; marketplace install docs added for Claude Code and OMP in README, README.nl, docs/AGENT-INSTALL.md and POST-INSTALL.md.
<!-- SECTION:FINAL_SUMMARY:END -->
