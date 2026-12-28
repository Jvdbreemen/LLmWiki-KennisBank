# Agent Integrations

KennisBank is local-only. Every supported local client points at the same vault
and the same stdio MCP server:

```text
<vault>/.claude/scripts/kb-mcp.py
```

Do not rely on the default `~/KennisBank` path when the user has a different
vault. Run setup with the active vault path:

```bash
KENNISBANK_VAULT="/absolute/path/to/vault" bash setup.sh --yes --agents claude,codex,copilot
```

Add `opencode` to that list when the additional OpenCode integration is also
wanted.

`setup.sh` is the only supported install and upgrade entrypoint. It refreshes the
deployed tooling, repairs agent configuration, runs migrations, validates hooks
and skills, validates MCP runtime startup for MCP-enabled agents, and runs local
Ollama model smoke tests unless `--skip-model-check` is explicitly used.

## Claude Code

Installed by `--agents claude`.

- Commands: `~/.claude/commands/*.md`
- Skills: `~/.claude/skills/<name>/SKILL.md`
- Hooks: `~/.claude/settings.json`
- Vault env: `KENNISBANK_VAULT`

Claude Code receives one coordinated `SessionStart`, one coordinated
`SessionEnd`, plus `UserPromptSubmit` and `PreToolUse`. Startup runs independent
index work concurrently and dependent notices afterward. Exit archives the
transcript first, then attributes recall usage. All scripts are time-bounded,
fail-open, and preserve user settings. Claude may still show one client-owned
row per lifecycle event; retaining automation means those generic rows cannot
be hidden portably.

## Codex

Installed by `--agents codex`.

- Skills: `~/.agents/skills/<name>/SKILL.md`
- Prompt aliases: `~/.codex/prompts/*.md`
- Global instructions: `~/.codex/AGENTS.md`
- Hooks: `~/.codex/hooks.json`
- MCP: `~/.codex/config.toml`, server name `kennisbank`

Use native skills for the common session workflows:

```text
$sessiestart
$sessielog
```

Codex custom prompt compatibility files are invoked as `/prompts:<name>`, not
as bare custom slash commands. For example:

```text
/prompts:sessielog
/prompts:sessiestart
/prompts:kennisbank-upgrade
/prompts:weeklog
/prompts:timeline
/prompts:watdeedik
```

Codex uses the installed skills for reusable workflows and the MCP tools for
live vault access. For an explicit prior-lesson question, use
`experience_recall` first and `source_recall` only on demand for underlying
evidence or reconstruction; neither route is automatic. For temporal questions, use
`what_did_i_do`, `timeline`, `weeklog`, or `topic_timeline` before generic
recall. Codex registers exactly one KennisBank SessionStart coordinator and one
Stop/exit coordinator. No-change work emits no KennisBank detail; changed
startup indexes and warnings become one agent-context payload. Exit capture is
silent. Codex may still render one generic row per lifecycle event because the
client owns that UI. Setup migrates old start/exit entries while preserving
unrelated hooks and KennisBank prompt/presearch behavior.
Setup installs the Python MCP SDK and validates Codex MCP with a real
initialize/list-tools/call smoke before it reports success.

Manual MCP shape:

```bash
py -3 -m pip install mcp==1.28.1
```

```toml
[mcp_servers.kennisbank]
command = "py"
args = ["-3", "/absolute/path/to/vault/.claude/scripts/kb-mcp.py"]

[mcp_servers.kennisbank.env]
KENNISBANK_VAULT = "/absolute/path/to/vault"
KB_LLM_PROVIDERS = "ollama"
KB_LLM_MODEL = "qwen3.5:4b"
KB_LLM_ENDPOINT = "http://localhost:11434"
```

## OpenCode

Installed by `--agents opencode`.

- Commands: `~/.config/opencode/commands/*.md`
- Skills: `~/.agents/skills/<name>/SKILL.md`
- Global rules: `~/.config/opencode/AGENTS.md`
- Local plugin: `~/.config/opencode/plugins/kennisbank.js`
- MCP: the existing `~/.config/opencode/opencode.json` or `opencode.jsonc`
  (whichever exists; `opencode.json` is created only when neither does), server
  name `kennisbank`

OpenCode supports real custom command names, so `/sessielog`,
`/sessiestart`, `/kennisbank-upgrade`, and the other KennisBank commands are
available directly after restart. Setup validates OpenCode's generated MCP
server command with the same local Python MCP runtime used by Codex.
Temporal commands `/weeklog`, `/timeline`, and `/watdeedik` are installed as
regular OpenCode commands; temporal agent recall should use the MCP temporal
tools when a structured API is available.

Manual MCP shape:

```bash
py -3 -m pip install mcp==1.28.1
```

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "kennisbank": {
      "type": "local",
      "enabled": true,
      "command": ["py", "-3", "/absolute/path/to/vault/.claude/scripts/kb-mcp.py"],
      "environment": {
        "KENNISBANK_VAULT": "/absolute/path/to/vault",
        "KB_LLM_PROVIDERS": "ollama",
        "KB_LLM_MODEL": "qwen3.5:4b",
        "KB_LLM_ENDPOINT": "http://localhost:11434"
      }
    }
  }
}
```

OpenCode local plugins are loaded automatically from
`~/.config/opencode/plugins/`. The generated plugin is a fail-open lifecycle
adapter that maps OpenCode hooks onto the vault Python scripts: session
start/recovery and `kb-retrieve.py` on `chat.message` (context delivered through
the system transform), `kb-presearch.py` on web tool calls, `kb-checkpoint.py`
on `experimental.session.compacting`, `kb-session-end.py` on
`session.deleted`, and background maintenance on `session.idle`. It also exports
`KENNISBANK_VAULT` to OpenCode shell tools and honours the pause switch.

## GitHub Copilot CLI

Installed by `--agents copilot`. Targets the **standalone** GitHub Copilot CLI
(`npm install -g @github/copilot`, invoked as `copilot`, v1.0.70+), not the older
`gh copilot` gh-extension and not Copilot's VS Code agent mode. The authoritative
original design is [ADR-0003](adr/0003-copilot-cli-integration.md). Its
SessionStart fan-out is refined by
[ADR-006](adr/ADR-006-coordinate-sessionstart-work-behind-one-client-hook.md); the wrapper's
"trivial exec, not a proxy" stance is derived in
[docs/copilot-headroom-evaluation.md](copilot-headroom-evaluation.md).

- Skills: `~/.agents/skills/<name>/SKILL.md` (shared with Codex/OpenCode; no
  separate install — list with `copilot skill list`)
- MCP: `~/.copilot/mcp-config.json`, server name `kennisbank`
- Hooks: `~/.copilot/hooks/kennisbank.json`
- Personal instructions: `~/.copilot/copilot-instructions.md` (KennisBank managed block)
- Custom agent profile: `~/.copilot/agents/kennisbank.agent.md`, selected with
  `copilot --agent kennisbank` (the `.agent.md` extension is required)
- Wrapper/launcher: `<vault>/.claude/scripts/kennisbank-copilot.py`
- Config home: `~/.copilot` (Windows `%USERPROFILE%\.copilot`); `COPILOT_HOME` overrides it

All user-level paths honor `COPILOT_HOME`. KennisBank writes **only** its own
namespaced keys and marker-delimited blocks: `mcpServers.kennisbank` in the MCP
file, KennisBank hook entries, and a managed block in freeform instruction
files. During upgrade it replaces only known legacy start/exit commands. It
never rewrites unmanaged Copilot config, and it backs up
any freeform file before editing.

`setup.sh --agents copilot` registers the MCP server by a key-scoped JSON merge
(login-free and idempotent, not `copilot mcp add`) and validates it with the same
real initialize/list-tools/call smoke used for Codex/OpenCode. `copilot mcp list`
(login-free) then shows the server. MCP, skill, and instruction installation
work **without** a GitHub login; only a live model turn
needs `copilot` `/login`.

The Copilot MCP registration sets `KENNISBANK_MCP_COMPACT_OUTPUT=1`. It returns
short, human-readable temporal summaries (up to three events) and trims recall
results, avoiding duplicated full JSON in interactive tool output. This setting
is Copilot-specific; other clients retain the structured temporal contract.

Copilot exposes the generated personal skills as slash commands. Use
`/sessiestart` for explicit maintenance and `/sessielog` to capture the session.
KennisBank registers one start and one exit coordinator. At startup, Copilot
import precedes the concurrent index phase and notices follow it. At exit, the
sessionEnd event is captured first; immediate import and usage attribution then
run concurrently. Copilot may still display one generic row per lifecycle
event.

Manual MCP shape (`~/.copilot/mcp-config.json`, top-level `mcpServers`,
Claude-Desktop style; `type: "local"` for the stdio server; literal env values,
no `${VAR}` interpolation):

```json
{
  "mcpServers": {
    "kennisbank": {
      "type": "local",
      "command": "py",
      "args": ["-3", "/absolute/path/to/vault/.claude/scripts/kb-mcp.py"],
      "env": {
        "KENNISBANK_VAULT": "/absolute/path/to/vault",
        "KENNISBANK_MCP_COMPACT_OUTPUT": "1",
        "KB_LLM_PROVIDERS": "ollama",
        "KB_LLM_MODEL": "qwen3.5:4b",
        "KB_LLM_ENDPOINT": "http://localhost:11434"
      },
      "tools": ["*"]
    }
  }
}
```

On macOS/Linux the command is `python3` with `args`
`["/absolute/path/to/vault/.claude/scripts/kb-mcp.py"]` (no `-3`).

Run Copilot through the wrapper to pin the vault and local-LLM env:

```bash
python3 <vault>/.claude/scripts/kennisbank-copilot.py            # execs the real copilot
python3 <vault>/.claude/scripts/kennisbank-copilot.py --kb-doctor   # JSON probe, works offline
python3 <vault>/.claude/scripts/kennisbank-copilot.py --no-capture  # do not record this session
```

The wrapper is a trivial exec: it sets `KENNISBANK_VAULT` + the local-LLM env,
runs a fast fail-open validation, then hands off to the real `copilot` preserving
argv and exit code. `--kb-doctor`, `--kb-dry-run`, and `--kb-print-env` work
without a GitHub login. Point `KENNISBANK_COPILOT_BIN` at the binary when it is
not on `PATH`.

### How Copilot activity becomes recall

The start and exit coordinators capture their lifecycle events; dedicated
fail-open hooks capture prompts and tools. `/sessielog` provides explicit
on-demand semantic capture and invokes `kb-session-log.py` once for mechanical
post-save work. At exit, `import-copilot.py --include-active` immediately
normalizes the completed staging stream into
`01-raw/transcripts/copilot-<sid>.jsonl`. Normal startup import retains
idempotent dedupe and active-session skip. `import-copilot.py --include-history`
additionally imports Copilot's own session-state on a best-effort basis.

`build-activity-index.py` then indexes them (reported as `copilot_events`), so
`/watdeedik`, `/timeline`, and the MCP temporal tools `what_did_i_do`,
`timeline`, `weeklog`, and `topic_timeline` surface Copilot activity alongside the
other agents'.

## Hermes

Installed by `--agents hermes`. Hermes is a local agent client that uses a
single injected `SOUL.md` for global instructions and namespace-isolated skills
under its own home directory.

- Global instructions: `$HERMES_HOME/SOUL.md` (or `~/.hermes/SOUL.md`)
- Skills: `$HERMES_HOME/skills/kennisbank/<name>/SKILL.md`
- MCP: `$HERMES_HOME/config.yaml`, server name `kennisbank`
- Config home: `$HERMES_HOME` (`~/.hermes` by default); `HERMES_HOME` overrides it

KennisBank deploys a managed block into `SOUL.md`, copies the repository
skills into a `kennisbank/` namespace so no existing skill directory is
touched, registers the MCP server with the non-interactive
`hermes config set mcp_servers.kennisbank '<json>'`, and installs and enables a
native Hermes plugin at `$HERMES_HOME/plugins/kennisbank` (`plugin.yaml`,
`__init__.py`, `python.txt`). The plugin registers `on_session_start`,
`on_session_end`, `pre_llm_call`, `pre_tool_call` and `post_compaction` and
bridges them to the vault scripts (session start/recovery, prompt retrieval,
web presearch, checkpoint, session end), fail-open and bounded. A legacy
KennisBank `pre_llm_call` shell hook (`kb-recall-hermes.py`) in `config.yaml`
is removed after a backup so retrieval is not injected twice.

When a repository skill's `name` already exists somewhere else in the Hermes
skills tree, setup does not deploy that skill and prints a WARN naming both
paths. The existing skill keeps winning, and a copy left behind by an earlier
install is removed, so a re-run converges instead of leaving a shadowed
duplicate on disk. To switch to the repository version, remove the conflicting
skill and re-run setup. KennisBank skills that collide with nothing are deployed
normally.

The MCP registration must use a Python interpreter that can load `sqlite-vec`/`vec0`.
A bare `python3` that lacks the extension silently degrades `recall` to "no hits".
`setup.sh` selects a capable interpreter automatically; set `KENNISBANK_PYTHON` to
pin one manually.

`setup.sh` registers the MCP server non-interactively (the interactive
`hermes mcp add` prompts for tool selection and can hang unattended):

```bash
hermes config set mcp_servers.kennisbank '{"command":"<capable-python>","args":["/absolute/path/to/vault/.claude/scripts/kb-mcp.py"],"env":{"KENNISBANK_VAULT":"/absolute/path/to/vault","KB_LLM_PROVIDERS":"ollama","KB_LLM_MODEL":"qwen3.5:4b","KB_LLM_ENDPOINT":"http://localhost:11434"},"connect_timeout":60.0,"enabled":true}'
hermes plugins enable --no-allow-tool-override kennisbank
```

Repair is idempotent: re-run `bash setup.sh --agents hermes`. It backs up
`SOUL.md` once before the first edit and never touches text outside the
`<!-- BEGIN LLmWiki-KennisBank -->` / `<!-- END LLmWiki-KennisBank -->` markers.

## OMP (oh-my-pi)

Installed by `--agents omp`. OMP already loads the shared `~/.agents/skills`
set, so KennisBank only adds the MCP server and its instructions under the OMP
agent directory (`~/.omp/agent`, or `PI_CODING_AGENT_DIR` when set):

- MCP: `~/.omp/agent/mcp.json`, key `mcpServers.kennisbank`, written as a
  key-scoped JSON merge. Every other server and key in the file is preserved,
  and an identical entry is left untouched.
- Instructions: `~/.omp/agent/rules/kennisbank.md`, a KennisBank-owned rule with
  `alwaysApply: true`, so its body is in every prompt.
- Skills: `~/.agents/skills/<name>/SKILL.md`, invoked as `/skill:<name>`.

Instructions are a rule rather than `~/.omp/agent/AGENTS.md` on purpose: OMP
keeps one user-level context file, and the native `AGENTS.md` outranks every
other one, so writing it would silently hide the user's `~/.claude/CLAUDE.md` or
`~/.codex/AGENTS.md`. A rule loads beside whichever context file wins.

KennisBank ships a thin OMP extension (`omp/extension.js`) as
`~/.omp/agent/hooks/pre/kennisbank.js`, and the same file is declared under
`omp.extensions` in the marketplace plugin's `package.json`. It maps
`session_start` (start + recovery), `before_agent_start` (prompt retrieval),
`tool_call` (web presearch), `session.compacting` (checkpoint),
`session_before_shutdown`/`session_shutdown` (session end) onto the vault
Python hooks. Every handler is fail-open and bounded, and injects a
marker-guarded instruction block when no always-apply rule is loaded.
`setup.sh` does not target named OMP profiles (`~/.omp/profiles/<name>/agent`).

Repair is idempotent: re-run `bash setup.sh --agents omp`. A changed rule or MCP
file is backed up once to `<file>.kbak` before it is rewritten.

### Importing OMP sessions

KennisBank can use closed OMP sessions as a source for the wiki. No hook does
this; run it by hand or let the nightly pass do it:

```bash
python3 <vault>/.claude/scripts/import-cc-history.py --source-format omp --dry-run
python3 <vault>/.claude/scripts/import-cc-history.py --source-format omp
python3 <vault>/.claude/scripts/wiki-distill.py --pending --with-omp --minutes 60   # OMP sessions and the archive
```

`nightly-dream.py` runs the import by itself when the session store exists. The
store is `~/.omp/agent/sessions`; the import follows `OMP_PROFILE`, `PI_PROFILE`,
`PI_CONFIG_DIR` and `PI_CODING_AGENT_DIR`, and on Linux and macOS
`XDG_DATA_HOME`, so it reads the sessions of one profile per run. Files of
subagents and advisors are not imported.

**Requirement:** `omp` on the PATH, version 18.14.1 or later, for
`omp session lease`. KennisBank uses it to skip the sessions that OMP reports
as held by a running `omp`, or could not probe. When the check fails, nothing is
imported and the command exits with 2; a nightly run then ends as `partial`.
Without `omp` on the PATH a nightly run skips the import and notes that.

| | In the vault? |
|---|---|
| Session id, path of the JSONL, working directory, date | yes, in `01-raw/sessies/raw-sessie-<date>-omp-<id>.md` |
| Number of turns that contain text, number of tool calls, model names, version in the session header | yes, in the same stub |
| Prompts, answers, tool output, thinking | no |
| A copy of the JSONL | no; delete it in OMP and KennisBank has no transcript to go back to |
| Knowledge distilled from the session | yes, as wiki articles in `02-wiki/` that link to the stub |

In the file name `<id>` is the session id in lower case without punctuation; the
full id is in `source_id`.

The path and the working directory are stored as they are, so they can show a
user or project name to anyone you share the vault with.

Distillation reads user and assistant text on the active branch of the session,
and sends it to the configured model: at most 40,000 characters, sampled from
the start, middle and end of a longer session. The text is not redacted.
`wiki-distill.py` reads OMP sessions only with `--with-omp`. `nightly-dream.py`
leaves them to a model on this machine: without `--cloud-omp` the cloud pass skips
them, and so does the local pass when Ollama runs on another host, uses a cloud
model, or when the embedder is not on this machine.

A session that you continue later becomes pending again. A session with less
than 4000 characters of text is marked as done without an article. The memory
sweep does not read OMP sessions, so they produce wiki articles and no memories.

`wiki-distill.py` writes at most 30 articles per run (`--max-articles`); sessions
it did not get to stay pending. The start notice and `/destilleer` leave OMP
sessions out.

## Other MCP Clients

Other compatible local MCP clients can point to the same stdio server. Use the
client's native MCP config format and include
`KENNISBANK_VAULT` in the server environment when the vault is not at the
default path. Manual clients must install the MCP SDK into the same Python
interpreter used by the configured command.

```json
{
  "servers": {
    "kennisbank": {
      "command": "py",
      "args": ["-3", "/absolute/path/to/vault/.claude/scripts/kb-mcp.py"],
      "env": {
        "KENNISBANK_VAULT": "/absolute/path/to/vault"
      }
    }
  }
}
```

The server exposes:

- `recall(query, k, max_tokens)` for wiki/memory retrieval. `max_tokens=0` preserves
  the legacy uncited response; a positive value returns deterministic cited hits
  with vault-relative paths and a dropped-hit report when needed.
- `experience_recall(query, mode, k)` first for explicit prior lessons.
- `source_recall(query, mode, k, source_ref)` only on demand for source
  verification or exact reconstruction; never as an automatic advisory.
- `capture(title, body, memory_type, importance)` for unverified memory capture.
- `shortest_path(source, target, max_hops)` for a read-only BFS path through the local graphify snapshot.
- `what_did_i_do(date_or_period, topic, project, max_events)` for compact date
  or period recall.
- `timeline(period, topic, project, max_events)` for chronological activity.
- `weeklog(period, topic, project, max_events)` for weekly rollups.
- `topic_timeline(topic, period, project, max_events)` for following an
  entity/topic through time.

All temporal tools read `<vault>/.claude/kb-activity.db`. If the index is
missing or stale, run:

```bash
python3 <vault>/.claude/scripts/build-activity-index.py --vault <vault> --full
```

## Hosted Agents

Hosted agents cannot reach a local stdio MCP server without tunnelling. Do not
tunnel a personal vault by default. Use manual export/import or a deliberate
bridge only when the user explicitly accepts that data boundary.
