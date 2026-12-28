# ADR-013: Distribute KennisBank as a Claude-format marketplace plugin with cross-client hook adapters

## Status

Proposed, 2026-12-28.

## Context

KennisBank was distributed only through `setup.sh`, which provisions a vault
and writes per-client configuration. OMP, OpenCode and Hermes all run JS/TS or
Python plugin surfaces that can execute lifecycle hooks, while Claude Code,
Codex and Copilot use command hooks or plugins. Without a plugin package, users
had to clone the repository and run setup, and OMP received no lifecycle hooks
at all.

The vault scripts (166 Python files, ~40k LOC) and their calibrated retrieval
and evaluation suites remain the single implementation. Rewriting them in
TypeScript for integration alone is not justified: MCP is language-neutral and
thin adapters already provide parity.

## Decision

1. Ship a Claude-format marketplace plugin at the repository root
   (`.claude-plugin/marketplace.json` and `.claude-plugin/plugin.json`) that both
   Claude Code and OMP can install. It exposes `plugin-skills/`, commands,
   `.mcp.json` through a vault-agnostic `bin/kb-mcp` launcher, Claude plugin
   hooks, and `package.json` with `omp.extensions`.
2. Keep `setup.sh` as the only vault provisioner (scripts into
   `<vault>/.claude/scripts`, indexes, migrations, models). The plugin is the
   agent surface and never hardcodes a vault path; launchers resolve
   `KENNISBANK_VAULT`, then the pointer file `~/.config/kennisbank/vault`, then
   `~/KennisBank`.
3. Provide one thin adapter per runtime that maps native events onto the
   existing Python hook scripts, fail-open and bounded:
   - OMP: `omp/extension.js` (also deployed to
     `~/.omp/agent/hooks/pre/kennisbank.js` by `setup.sh --agents omp`);
   - OpenCode: generated `~/.config/opencode/plugins/kennisbank.js`;
   - Hermes: native plugin `hermes/` installed to
     `$HERMES_HOME/plugins/kennisbank`.
   Claude plugin hooks use `hooks/hooks.json` with `${CLAUDE_PLUGIN_ROOT}` and
   `bin/kb-hook`.
4. `scripts/_vaultpath.py` gains the pointer-file step; `setup.sh` and the
   installer write it.
5. Python stays the implementation for retrieval, indexing, memory, activity
   and evaluation. A TypeScript read-path package is evaluated separately
   (TASK-274) before any core migration.

## Consequences

- One install path per client covers all lifecycle hooks without duplicating
  logic; every adapter calls the same vault scripts.
- OMP sessions need a new session after installing or updating the extension
  (extensions load at startup; `/reload-plugins` reloads skills/MCP only).
- OpenCode is not on PATH on this machine, so the generated plugin is verified
  through a Bun harness and syntax tests, not a live OpenCode desktop session.
- Hermes config migration removes only the exact legacy KennisBank shell hook
  and backs up `config.yaml` first.
