// Native OMP (oh-my-pi) extension for KennisBank.
//
// OMP runs TypeScript/JavaScript extensions, never Claude's command hooks.
// This adapter maps OMP events onto the existing Python hooks so every
// KennisBank lifecycle hook runs under OMP too:
//
//   session_start         -> kb-session-start.py + kb-session-end-recover.py
//                            (context buffered, delivered on first prompt)
//   before_agent_start    -> kb-retrieve.py (prompt retrieval)
//   tool_call (web_*)     -> kb-presearch.py (PreToolUse WebSearch/WebFetch)
//   session.compacting    -> kb-checkpoint.py (PreCompact)
//   session_before_shutdown / session_shutdown -> kb-session-end.py (SessionEnd)
//
// Every handler is fail-open: OMP treats a throwing tool_call handler as a
// block, so a fault yields no context and never a block. Each hook is bounded
// by a timeout smaller than OMP's handler cap (30 s default, 2 s for
// session_shutdown). The Python scripts remain the single implementation.
//
// Shipped two ways: declared under "omp.extensions" in package.json for
// marketplace installs, and copied to ~/.omp/agent/hooks/pre/kennisbank.js by
// setup.sh --agents omp.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawn, spawnSync } from "node:child_process";

const LOADED = Symbol.for("kennisbank.omp.extension.loaded");
const CONTEXT_MESSAGE_TYPE = "kennisbank-context";
const SYSTEM_MARKER = "<kennisbank-instructions>";
const MAX_CONTEXT_CHARS = 12000;
const MAX_INPUT_CHARS = 8000;
const MAX_OUTPUT_CHARS = 65536;

// Bounds mirror scripts/_hooks_manifest.py, capped below OMP's handler timeouts.
const HOOK_TIMEOUTS = {
  "kb-session-start.py": 25000,
  "kb-session-end-recover.py": 10000,
  "kb-retrieve.py": 8000,
  "kb-presearch.py": 8000,
  "kb-checkpoint.py": 8000,
  "kb-session-end.py": 25000,
};

// OMP tool names -> Claude hook tool_name (kb-presearch.py matches the latter).
const WEB_TOOLS = {
  web_search: "WebSearch",
  search: "WebSearch",
  fetch: "WebFetch",
  web_fetch: "WebFetch",
};

const EMPTY = Object.freeze({ context: "", denied: false, reason: "" });

function bounded(value, limit) {
  return typeof value === "string" ? value.slice(0, limit) : "";
}

function vaultRoot() {
  const env = (process.env.KENNISBANK_VAULT || "").trim();
  if (env) return env;
  try {
    const pointer =
      process.env.KENNISBANK_VAULT_POINTER ||
      path.join(process.env.XDG_CONFIG_HOME || path.join(os.homedir(), ".config"), "kennisbank", "vault");
    const first = fs
      .readFileSync(pointer, "utf8")
      .split(/\r?\n/)
      .map((line) => line.trim())
      .find(Boolean);
    if (first) return first;
  } catch {
    // No pointer; fall through to the product default.
  }
  return path.join(os.homedir(), "KennisBank");
}

let pythonCache;
function resolvePython() {
  if (pythonCache !== undefined) return pythonCache;
  const override = (process.env.KENNISBANK_PYTHON || "").trim();
  if (override) {
    pythonCache = override.split(/\s+/);
    return pythonCache;
  }
  const candidates = [["python3"], ["python"]];
  if (process.platform === "win32") candidates.push(["py", "-3"]);
  for (const candidate of candidates) {
    try {
      const probe = spawnSync(
        candidate[0],
        [...candidate.slice(1), "-c", "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)"],
        { stdio: "ignore", timeout: 5000 },
      );
      if (!probe.error && probe.status === 0) {
        pythonCache = candidate;
        return pythonCache;
      }
    } catch {
      // Not runnable here; try the next candidate.
    }
  }
  pythonCache = [];
  return pythonCache;
}

function hookScript(name) {
  return path.join(vaultRoot(), ".claude", "scripts", name);
}

function parseHookOutput(raw) {
  for (const line of raw.slice(0, MAX_OUTPUT_CHARS).split(/\r?\n/).filter(Boolean)) {
    try {
      const value = JSON.parse(line);
      const specific =
        value.hookSpecificOutput && typeof value.hookSpecificOutput === "object" ? value.hookSpecificOutput : {};
      const context = bounded(specific.additionalContext ?? value.additionalContext ?? "", MAX_CONTEXT_CHARS);
      const denied = specific.permissionDecision === "deny";
      const reason = bounded(specific.permissionDecisionReason || context, MAX_CONTEXT_CHARS);
      if (context || denied) return { context, denied, reason };
    } catch {
      // Ignore malformed output; the hooks are fail-open.
    }
  }
  return EMPTY;
}

// Run one KennisBank Python hook with a bounded time. Always resolves.
function runHook(scriptName, payload, timeoutMs, extraArgs = []) {
  const python = resolvePython();
  if (!python.length) return Promise.resolve(EMPTY);
  const script = hookScript(scriptName);
  if (!fs.existsSync(script)) return Promise.resolve(EMPTY);
  return new Promise((resolve) => {
    let output = "";
    let settled = false;
    let child;
    const finish = (result) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve(result);
    };
    let timer;
    try {
      child = spawn(python[0], [...python.slice(1), script, ...extraArgs], {
        env: { ...process.env, KENNISBANK_VAULT: vaultRoot() },
        stdio: ["pipe", "pipe", "ignore"],
      });
    } catch {
      resolve(EMPTY);
      return;
    }
    timer = setTimeout(() => {
      try {
        child.kill();
      } catch {
        // already gone
      }
      finish(EMPTY);
    }, timeoutMs);
    child.stdout.on("data", (chunk) => {
      if (output.length < MAX_OUTPUT_CHARS) output += chunk.toString();
    });
    child.on("error", () => finish(EMPTY));
    child.on("close", () => finish(parseHookOutput(output)));
    try {
      child.stdin.end(JSON.stringify(payload));
    } catch {
      // stdin already closed; close handler settles
    }
  });
}

// Fire a hook detached so a slow coordinator can outlive a 2 s shutdown cap.
function spawnDetached(scriptName, payload, extraArgs = []) {
  const python = resolvePython();
  if (!python.length) return;
  const script = hookScript(scriptName);
  if (!fs.existsSync(script)) return;
  try {
    const child = spawn(python[0], [...python.slice(1), script, ...extraArgs], {
      env: { ...process.env, KENNISBANK_VAULT: vaultRoot() },
      stdio: ["pipe", "ignore", "ignore"],
      detached: true,
    });
    child.on("error", () => {});
    try {
      child.stdin.end(JSON.stringify(payload));
    } catch {
      // ignore
    }
    child.unref();
  } catch {
    // fail open
  }
}

function instructions(vault) {
  return `${SYSTEM_MARKER}
KennisBank is active in this OMP session (vault: ${vault}).
Use the kennisbank MCP tools (recall, source_recall, experience_recall,
what_did_i_do, timeline, weeklog, topic_timeline) before external search when a
task may depend on prior local knowledge. KennisBank workflows are skills:
invoke them as /skill:<name>, for example /skill:sessiestart and
/skill:sessielog. Hooks are advisory and fail-open.
</${SYSTEM_MARKER}>`;
}

function wrap(context) {
  return `<kennisbank-context>\n${context}\n</kennisbank-context>`;
}

export default function kennisbankOmpExtension(pi) {
  if (globalThis[LOADED]) return;
  globalThis[LOADED] = true;
  if (!pi || typeof pi.on !== "function") return;

  pi.setLabel?.("KennisBank");

  const isSubagent = (ctx) => Boolean(ctx && ctx.agent && ctx.agent.kind === "sub");
  const sessionId = (ctx) => {
    try {
      return ctx?.sessionManager?.getSessionId?.() || undefined;
    } catch {
      return undefined;
    }
  };

  let pendingSessionStart = "";
  let sessionEnded = false;

  const guard = (event, handler) => {
    pi.on(event, async (payload, ctx) => {
      try {
        return await handler(payload || {}, ctx || {});
      } catch {
        return undefined;
      }
    });
  };

  guard("session_start", async (_event, ctx) => {
    if (isSubagent(ctx)) return undefined;
    sessionEnded = false;
    const cwd = ctx.cwd || process.cwd();
    const sid = sessionId(ctx);
    const base = { hook_event_name: "SessionStart", session_id: sid, cwd, source: "startup" };
    const [recover, start] = await Promise.all([
      runHook("kb-session-end-recover.py", base, HOOK_TIMEOUTS["kb-session-end-recover.py"], [
        "--client",
        "claude",
        "--emit-context",
      ]),
      runHook("kb-session-start.py", base, HOOK_TIMEOUTS["kb-session-start.py"], ["--client", "claude"]),
    ]);
    pendingSessionStart = [recover.context, start.context].filter(Boolean).join("\n\n");
    return undefined;
  });

  guard("before_agent_start", async (event, ctx) => {
    const output = {};
    const parts = [];
    const systemPrompt = Array.isArray(event.systemPrompt) ? event.systemPrompt : [];
    if (!systemPrompt.some((item) => typeof item === "string" && item.includes(SYSTEM_MARKER))) {
      output.systemPrompt = [...systemPrompt, instructions(vaultRoot())];
    }
    if (!isSubagent(ctx)) {
      if (pendingSessionStart) {
        parts.push(pendingSessionStart);
        pendingSessionStart = "";
      }
      const prompt = bounded(event.prompt, MAX_INPUT_CHARS);
      if (prompt.trim()) {
        const result = await runHook(
          "kb-retrieve.py",
          {
            hook_event_name: "UserPromptSubmit",
            session_id: sessionId(ctx),
            cwd: ctx.cwd || process.cwd(),
            prompt,
          },
          HOOK_TIMEOUTS["kb-retrieve.py"],
        );
        if (result.context) parts.push(result.context);
      }
    }
    const context = parts.join("\n\n").slice(0, MAX_CONTEXT_CHARS);
    if (context) {
      output.message = {
        customType: CONTEXT_MESSAGE_TYPE,
        content: wrap(context),
        display: false,
        attribution: "agent",
      };
    }
    return Object.keys(output).length ? output : undefined;
  });

  guard("tool_call", async (event, ctx) => {
    const tool = String(event.toolName || "").toLowerCase();
    const claudeTool = WEB_TOOLS[tool];
    if (!claudeTool) return undefined;
    const input = event.input && typeof event.input === "object" ? event.input : {};
    const toolInput =
      claudeTool === "WebSearch"
        ? { query: bounded(input.query ?? input.q ?? "", MAX_INPUT_CHARS) }
        : {
            url: bounded(input.url ?? input.uri ?? "", MAX_INPUT_CHARS),
            prompt: bounded(input.prompt ?? "", MAX_INPUT_CHARS),
          };
    const result = await runHook(
      "kb-presearch.py",
      {
        hook_event_name: "PreToolUse",
        session_id: sessionId(ctx),
        cwd: ctx.cwd || process.cwd(),
        tool_name: claudeTool,
        tool_input: toolInput,
      },
      HOOK_TIMEOUTS["kb-presearch.py"],
    );
    if (result.denied) {
      return { block: true, reason: result.reason || "KennisBank blocked this tool call." };
    }
    return result.context ? { additionalContext: wrap(result.context) } : undefined;
  });

  guard("session.compacting", async (_event, ctx) => {
    if (isSubagent(ctx)) return undefined;
    const result = await runHook(
      "kb-checkpoint.py",
      { hook_event_name: "PreCompact", session_id: sessionId(ctx), cwd: ctx.cwd || process.cwd() },
      HOOK_TIMEOUTS["kb-checkpoint.py"],
    );
    return result.context ? { context: [wrap(result.context)] } : undefined;
  });

  const endPayload = (ctx, reason) => ({
    hook_event_name: "SessionEnd",
    session_id: sessionId(ctx),
    cwd: ctx.cwd || process.cwd(),
    reason: reason || "exit",
  });

  // session_before_shutdown keeps OMP's default 30 s handler budget, so the
  // normal exit path runs kb-session-end.py within 25 s. session_shutdown has a
  // hard 2 s cap and is only the detached fallback when the former did not run.
  guard("session_before_shutdown", async (event, ctx) => {
    if (sessionEnded || isSubagent(ctx)) return undefined;
    sessionEnded = true;
    await runHook(
      "kb-session-end.py",
      endPayload(ctx, event.reason),
      HOOK_TIMEOUTS["kb-session-end.py"],
      ["--client", "claude"],
    );
    return undefined;
  });

  guard("session_shutdown", async (event, ctx) => {
    if (sessionEnded || isSubagent(ctx)) return undefined;
    sessionEnded = true;
    spawnDetached("kb-session-end.py", endPayload(ctx, event.reason), ["--client", "claude"]);
    return undefined;
  });
}
