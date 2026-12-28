---
id: TASK-271
title: >-
  Make plugin-installed KennisBank bootstrap the vault and stop clobbering local
  hook patches
status: Done
assignee: []
created_date: '2026-12-28T16:06:02Z'
updated_date: '2026-12-28T16:42:49Z'
field_updated_at:
  status: '2026-12-28T16:42:49.322Z'
  content: '2026-12-28T16:42:49.322Z'
labels:
  - distribution
  - setup
dependencies:
  - TASK-268
priority: high
type: feature
ordinal: 199400
workflow_history:
  - at: '2026-12-28T16:06:04Z'
    status: To Do
  - at: '2026-12-28T16:09:26Z'
    from: To Do
    status: In Progress
  - at: '2026-12-28T16:42:49Z'
    from: In Progress
    status: Done
    checked: {ac: [1, 2, 3, 4, 5]}
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
A marketplace plugin cannot run setup.sh at install time, and the vault scripts live in <vault>/.claude/scripts. Add a bootstrap path: setup.sh (or a plugin bin/kb-setup wrapper) writes a machine pointer file (~/.config/kennisbank/vault) the launchers read, and the OMP extension/skills surface a clear instruction when the active vault is not provisioned. Also move the live vault local kb-retrieve.py patches (OTGW build lock and test-queue pause) into the repo as supported settings, because setup.sh copy_force overwrites them on every deploy/upgrade.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 setup.sh writes the active vault to ~/.config/kennisbank/vault and launchers prefer KENNISBANK_VAULT, then that pointer, then ~/KennisBank
- [x] #2 on a clean machine the plugin install plus one bootstrap command (setup.sh or bin/kb-setup) provisions the vault, MCP and hooks without hand editing
- [x] #3 when the resolved vault has no .claude/scripts/kb-mcp.py the session surfaces a short actionable notice and stays fail-open
- [x] #4 the OTGW build-lock and test-queue pause behaviour of kb-retrieve.py becomes a supported setting in the repo with tests, so a setup.sh re-run does not destroy it
- [x] #5 setup.sh and the plugin are idempotent together: no duplicate MCP server, hook or rule entries in either client
<!-- AC:END -->

## Final Summary

<!-- SECTION:FINAL_SUMMARY:BEGIN -->
setup.sh + installer write ~/.config/kennisbank/vault; scripts/_vaultpath.py resolves env -> pointer -> script vault -> default; bin/kb-mcp/kb-hook and OMP/OpenCode/Hermes adapters use it; launchers fail with actionable message when vault not provisioned. setup.sh preserves differing local scripts in <vault>/.claude/scripts-local instead of silent clobber; OTGW-specific patches were reverted from upstream at user request and stay vault-local. Tests: test_vaultpath + test_plugin_package pass.
<!-- SECTION:FINAL_SUMMARY:END -->
