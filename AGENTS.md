# AGENTS.md

**Language policy: all documentation in this repository (README, CHANGELOG,
docs/, commit messages, PR descriptions, code comments) is written in English
by default. Dutch translations may exist alongside as explicitly named
variants (e.g. `README.nl.md`), never as the primary document.**

Operational instructions for AI coding agents installing or upgrading this repo.
The human-facing guide is `README.md`; this file is the deployment contract.

## Purpose

LLmWiki-KennisBank deploys a local personal knowledge vault plus agent
integrations. It is not Claude-Code-only. Supported install targets are:

- `claude` - Claude Code commands, skills, and hooks.
- `codex` - Codex skills, prompt aliases, MCP config, and `AGENTS.md`.
- `opencode` - OpenCode commands, skills, MCP config, `AGENTS.md`, and plugin.
- `copilot` - standalone GitHub Copilot CLI: MCP config, personal
  instructions, and a custom agent profile under `~/.copilot/`. Opt-in and
  cloud-backed; not in the default target set.
- `hermes` - Hermes agent client: MCP registration, namespaced skills, and
  a managed `SOUL.md` instruction block. Opt-in; not in the default target set.
- `omp` - OMP (oh-my-pi): MCP config and an always-apply instructions rule
  under `~/.omp/agent/`, plus the shared `~/.agents/skills`. Opt-in; not in the
  default target set.

`setup.sh` is the single supported entrypoint for both initial install and
upgrade. Do not hand-copy files unless `setup.sh` itself is broken and you are
repairing it.

The current feature set includes Temporal Activity Recall, local LiteParse
document intake, and offline subtitle/mail intake. Setup must deploy
`build-activity-index.py`, `kb-activity.py`, `kb-activity-eval.py`,
`parse-document.py`, `_liteparse.py`, `_media_transcript.py`, `_graph.py`, the commands
`/weeklog`, `/timeline`, `/watdeedik`, `/intake`, `/import`, and MCP tools
`what_did_i_do`, `timeline`, `weeklog`, `topic_timeline`, and `shortest_path`.

## Vault Path Rule

Never assume the active vault is `~/KennisBank` or
`C:\Users\rvdbr\KennisBank`.

Resolve the active vault in this order:

1. `KENNISBANK_VAULT`, if set.
2. A user-provided path.
3. Only then the product default `~/KennisBank`.

When the user names a non-default vault, run setup with that exact path:

```bash
KENNISBANK_VAULT="/absolute/path/to/vault" bash setup.sh --yes --agents claude,codex
```

On Windows PowerShell with Git Bash:

```powershell
$env:KENNISBANK_VAULT = "D:/Users/Robert/Documents/Claude/Projects/Kluis"
& "C:\Program Files\Git\bin\bash.exe" setup.sh --yes --agents claude,codex,opencode
```

All generated Claude hooks and all MCP configs must contain this explicit vault
path.

## Pre-Flight

Run these before installation or upgrade:

```bash
test -f ./setup.sh && test -d ./commands && test -d ./scripts && echo OK || echo "WRONG DIR"
git status --short --branch
python3 --version
```

On Windows, prefer Git Bash from `C:\Program Files\Git\bin\bash.exe`; the
System32 `bash.exe` is WSL and may write Linux-shaped paths into Windows agent
configs. A plain `bash` can resolve to it even inside Git Bash, and Windows
`HOME`/`KENNISBANK_VAULT` do not reach WSL, so `setup.sh` refuses to run under
WSL from a checkout on a Windows drive (`/mnt/<letter>/`). Pass `--allow-wsl`
only for a deliberate install into a vault inside WSL.

The post-install MCP smoke is model-free (empty queries, no embedding) and has
a 60 s budget per check; a real vault needs 5-9 s idle. On a slow or busy
machine set `KENNISBANK_MCP_SMOKE_TIMEOUT` (seconds) rather than skipping
validation.

Check local model availability when model validation is expected:

```bash
ollama list
```

The default embedding model is `qwen3-embedding:4b`. The local judge/extraction
model should match `<vault>/.claude/kennisbank-llm.json`; the default is
`qwen3.5:4b`, chosen because it fits beside the embedding model on a 16 GB GPU
(4.06 + 3.13 GB). A larger judge such as `gemma4:12b` (8.06 GB) evicts the
embedder and turns retrieval off without saying so.

If the user chooses OpenRouter for judge/extraction, keep it explicit:

- The default setup answer is still `ollama`.
- OpenRouter is a cloud API; warn that memory-sweep content leaves the machine.
- Store only `providers`, `model`, `endpoint`, and `api_key_env` in
  `<vault>/.claude/kennisbank-llm.json`.
- Never write API keys into the repo or vault. Use the named env var or the
  user-local `~/.config/kennisbank/secrets.json` written by setup.

## Install Or Upgrade

Use `setup.sh` for both first install and upgrades:

```bash
KENNISBANK_VAULT="/absolute/path/to/vault" bash setup.sh --yes --agents claude,codex
```

Agent target options:

- `--agents claude`
- `--agents codex`
- `--agents opencode`
- `--agents copilot`
- `--agents hermes`
- `--agents omp`
- `--agents claude,codex`
- `--agents all`

Interactive setup asks which agent environments to install unless `--yes` or
`--agents` is supplied.

`setup.sh` must complete only after:

- vault files and scripts are deployed,
- selected agent configs are installed or repaired,
- migrations have run,
- the temporal activity index has been built/refreshed,
- `doctor.sh` has passed,
- selected agent skills/MCP config and any selected Claude hooks validate,
- local Ollama and/or OpenRouter backend smoke checks pass, unless
  `--skip-model-check` is explicit.
- LiteParse document parsing is installed or reported accurately by doctor.

Use `--skip-model-check` only for CI/offline tests or when the user explicitly
accepts that model validation is skipped.

### Copilot integration (opt-in, hook-driven since ADR-006)

`--agents copilot` targets the standalone `@github/copilot` CLI (invoked
`copilot`, v1.0.70+), not the `gh copilot` extension or VS Code agent mode. It is
idempotent for both install and upgrade and never overwrites unmanaged Copilot
config:

- Structured MCP config (`~/.copilot/mcp-config.json`) gets a key-scoped
  read-modify-write of the `mcpServers.kennisbank` key — never a whole-file
  overwrite.
- Freeform files (`~/.copilot/copilot-instructions.md`, the agent profile) get a
  marker-delimited managed block, with a backup before any edit.
- KennisBank installs no Copilot lifecycle hooks. During install or upgrade it
  removes only known legacy KennisBank entries and preserves unrelated user
  hooks. Session work is explicit through `/sessiestart` and `/sessielog`.
- Registration and validation are login-free; only a live model turn needs
  `copilot` `/login`. On Windows/nvm4w, if `copilot --version` reports "no
  platform package found", also install `@github/copilot-<platform>-<arch>` at
  the same version.
- All user-level paths honor `COPILOT_HOME`. Repair is a re-run of the same
  command; `doctor.sh` is read-only. Never store or log the user's auth tokens
  (`COPILOT_GITHUB_TOKEN` / `GH_TOKEN` / `GITHUB_TOKEN`).

## Client Expectations

Claude Code:

- Commands go to `~/.claude/commands/`.
- Skills go to `~/.claude/skills/`.
- Hooks go to `~/.claude/settings.json`.
- Temporal commands `/weeklog`, `/timeline`, and `/watdeedik` are installed
  alongside the existing KennisBank commands.

Codex:

- Skills go to `~/.agents/skills/`.
- Prompt aliases go to `~/.codex/prompts/` and are invoked as
  `/prompts:<name>`.
- MCP server `kennisbank` goes in `~/.codex/config.toml`.
- KennisBank installs no Codex lifecycle hooks. Upgrades remove only known
  legacy KennisBank entries and preserve unrelated user hooks.
- Global KennisBank instructions go in `~/.codex/AGENTS.md`.
- Temporal prompt aliases go to `~/.codex/prompts/weeklog.md`,
  `timeline.md`, and `watdeedik.md`.

OpenCode:

- Commands go to `~/.config/opencode/commands/` and are invoked directly as
  `/sessielog`, `/sessiestart`, `/kennisbank-upgrade`, etc.
- Skills go to `~/.agents/skills/`.
- MCP server `kennisbank` goes in the existing `~/.config/opencode/opencode.json`
  or `opencode.jsonc` (the one already present is updated; a second config is
  not created).
- The local plugin goes to `~/.config/opencode/plugins/kennisbank.js` and is a
  full lifecycle adapter: session start/recovery, prompt retrieval, web
  presearch, compaction checkpoint, session end and background maintenance.
- Global rules go in `~/.config/opencode/AGENTS.md`.
- Temporal commands go to `~/.config/opencode/commands/`.

Copilot (standalone GitHub Copilot CLI, opt-in):

- MCP server `kennisbank` goes in `~/.copilot/mcp-config.json` (key
  `mcpServers.kennisbank`, key-scoped JSON merge, login-free).
- No KennisBank lifecycle hooks are installed. Use `/sessiestart` and
  `/sessielog`; upgrades selectively clean up legacy KennisBank hook entries.
- Personal instructions go in `~/.copilot/copilot-instructions.md` (managed
  marker block).
- Custom agent profile goes in `~/.copilot/agents/kennisbank.agent.md` (the
  `.agent.md` extension is required), selected with `copilot --agent kennisbank`.
- Skills are the shared `~/.agents/skills/` set — no separate install.
- Capture/import: `kb-copilot-capture.py` writes redacted events to
  `<vault>/.claude/copilot-events/`; `import-copilot.py` normalizes them into
  `01-raw/transcripts/` with `agent=github-copilot-cli` provenance.

Hermes (opt-in):

- MCP server `kennisbank` is written to `$HERMES_HOME/config.yaml` (or
  `~/.hermes/config.yaml`) with the non-interactive `hermes config set
  mcp_servers.kennisbank '<json>'` (the interactive `hermes mcp add` is avoided).
- Skills go to `$HERMES_HOME/skills/kennisbank/<skill>/SKILL.md`, namespaced so
  no existing skill directory is overwritten.
- Global instructions go in `$HERMES_HOME/SOUL.md` as a managed marker block.
- A native Hermes plugin is installed to `$HERMES_HOME/plugins/kennisbank`
  (`plugin.yaml` + `__init__.py` + `python.txt`) and enabled with `hermes
  plugins enable kennisbank`. It wires session start/recovery, prompt retrieval,
  web presearch, compaction checkpoint and session end to the vault scripts.
  A legacy `pre_llm_call` shell hook pointing at `kb-recall-hermes.py` is
  removed (config backed up first) so retrieval is not injected twice.
- Repair is a re-run of `bash setup.sh --agents hermes`; `doctor.sh` is
  read-only.

OMP (oh-my-pi, opt-in):

- MCP server `kennisbank` goes in `~/.omp/agent/mcp.json` (key
  `mcpServers.kennisbank`, key-scoped JSON merge; every other server and key is
  preserved). `PI_CODING_AGENT_DIR` relocates `~/.omp/agent`; named OMP
  profiles are not targeted.
- Global instructions go in `~/.omp/agent/rules/kennisbank.md`, a
  KennisBank-owned rule with `alwaysApply: true`. Never write
  `~/.omp/agent/AGENTS.md`: OMP keeps one user-level context file and that one
  outranks the rest, so it would hide the user's `~/.claude/CLAUDE.md` or
  `~/.codex/AGENTS.md`.
- Skills are the shared `~/.agents/skills/` set, invoked as `/skill:<name>`.
- Lifecycle hooks run through the KennisBank OMP extension
  `~/.omp/agent/hooks/pre/kennisbank.js` (installed by setup.sh) or the
  marketplace plugin's `omp.extensions`: session start/recovery, prompt
  retrieval, web presearch, compaction checkpoint and session end, all
  fail-open and bounded. The extension calls the same vault Python scripts.
- Repair is a re-run of `bash setup.sh --agents omp`; `doctor.sh` is read-only.

## Validation

After setup, verify:

```bash
KENNISBANK_VAULT="/absolute/path/to/vault" bash "<vault>/.claude/scripts/doctor.sh"
python3 scripts/install-agent-envs.py --vault "/absolute/path/to/vault" --agents claude,codex --validate
python3 "<vault>/.claude/scripts/kb-activity.py" --vault "/absolute/path/to/vault" status
```

Expected: no `[FAIL]` from doctor and `validation: PASS` from the agent
validator. WARN messages are not always blockers, but report them accurately.

For Codex specifically:

```bash
codex mcp list
```

Expected: a `kennisbank` server pointing to
`<vault>/.claude/scripts/kb-mcp.py`.
The MCP validator must list `recall`, `source_recall`, `experience_recall`,
`capture`, `shortest_path`, `what_did_i_do`, `timeline`, `weeklog`, and `topic_timeline`, then
call ordinary recall plus both explicit deeper routes without an MCP error.

For OpenCode, inspect:

```bash
ls ~/.config/opencode/commands
cat ~/.config/opencode/opencode.json
```

Expected: KennisBank commands present and an MCP server named `kennisbank`.

For Copilot specifically:

```bash
copilot mcp list
python3 "<vault>/.claude/scripts/_copilot.py" validate --vault "<vault>" --json
python3 "<vault>/.claude/scripts/agent-status.py" --vault "<vault>"
```

Expected: a `kennisbank` server visible to Copilot (login-free), and
`_copilot.py validate` reporting `OK`. `agent-status.py` is the multi-agent
rollup. Validation requires each KennisBank lifecycle hook to appear exactly
once in `~/.copilot/hooks/kennisbank.json`; every command ends in `; exit 0`
because exit code 2 means DENY for this client. When Copilot is
not selected, `doctor.sh` reports
`copilot integration: not configured` as INFO (0 FAIL) — that is expected, not a
blocker.

## Safety Rules

- Never overwrite vault `CLAUDE.md` or global agent instruction files wholesale.
  Use append/managed blocks.
- Never overwrite user agent settings with a full template. Merge only the
  KennisBank entries.
- Keep Claude hook scripts fail-open.
- Long backfills or sweeps must emit meaningful progress at least every five
  minutes; do not replace progress with dot-only output.
- Do not force-close setup as complete when model validation failed, unless
  the user explicitly requested `--skip-model-check`.
- Do not tunnel the local vault to hosted/cloud agents unless the user
  explicitly accepts that data boundary.
