"""Drive omp/extension.js through a Node harness against a fixture vault.

Runs only when `node` is on PATH (CI runners have it; local tests skip cleanly
otherwise). The extension uses only Node builtins, so Node executes it directly.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")

HARNESS = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

const mod = await import(pathToFileURL(process.env.KB_EXT_PATH).href);
const handlers = new Map();
const pi = { setLabel() {}, on(event, fn) { handlers.set(event, fn); } };
mod.default(pi);

const cwd = process.env.KB_CWD;
const ctx = { cwd, sessionManager: { getSessionId: () => "sess-1" }, agent: { kind: "main" } };
const sub = { cwd, sessionManager: { getSessionId: () => "sess-2" }, agent: { kind: "sub" } };
const out = { registered: [...handlers.keys()].sort() };
await handlers.get("session_start")({ type: "session_start" }, ctx);
out.first = (await handlers.get("before_agent_start")({ prompt: "hoe werkte de kennisbank ook alweer", systemPrompt: [] }, ctx)) ?? null;
out.second = (await handlers.get("before_agent_start")({ prompt: "tweede vraag over kennisbank", systemPrompt: ["<kennisbank-instructions>x</kennisbank-instructions>"] }, ctx)) ?? null;
out.sub = (await handlers.get("before_agent_start")({ prompt: "sub agent taak", systemPrompt: ["<kennisbank-instructions>x</kennisbank-instructions>"] }, sub)) ?? null;
out.tool = (await handlers.get("tool_call")({ toolName: "web_search", input: { query: "kennisbank marketplace omp" } }, ctx)) ?? null;
out.compact = (await handlers.get("session.compacting")({}, ctx)) ?? null;
out.shutdown = await handlers.get("session_before_shutdown")({ reason: "shutdown" }, ctx);
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(NODE, "node not available")
class OmpExtensionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-omp-ext-"))
        self.vault = self.tmp / "vault"
        scripts = self.vault / ".claude" / "scripts"
        scripts.mkdir(parents=True)
        self.log = self.tmp / "end.log"
        self._write_hook(scripts, "kb-session-start.py", "START-CONTEXT")
        self._write_hook(scripts, "kb-session-end-recover.py", "RECOVER-CONTEXT")
        self._write_hook(scripts, "kb-checkpoint.py", "CHECKPOINT-CTX")
        (scripts / "kb-retrieve.py").write_text(
            "import json, sys\n"
            "data = json.loads(sys.stdin.read() or '{}')\n"
            "print(json.dumps({'hookSpecificOutput': {'additionalContext': 'RETRIEVE:' + data.get('prompt', '')[:24]}}))\n",
            encoding="utf-8",
        )
        (scripts / "kb-presearch.py").write_text(
            "import json, sys\n"
            "data = json.loads(sys.stdin.read() or '{}')\n"
            "ctx = 'PRESEARCH:' + str(data.get('tool_name')) + ':' + str((data.get('tool_input') or {}).get('query', ''))\n"
            "print(json.dumps({'hookSpecificOutput': {'additionalContext': ctx}}))\n",
            encoding="utf-8",
        )
        (scripts / "kb-session-end.py").write_text(
            "import json, os, sys\n"
            "data = json.loads(sys.stdin.read() or '{}')\n"
            "with open(os.environ['KB_END_LOG'], 'w', encoding='utf-8') as fh:\n"
            "    json.dump(data, fh)\n",
            encoding="utf-8",
        )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _write_hook(scripts: Path, name: str, marker: str) -> None:
        (scripts / name).write_text(
            "import json, sys\n"
            "sys.stdin.read()\n"
            f"print(json.dumps({{'hookSpecificOutput': {{'additionalContext': {marker!r}}}}}))\n",
            encoding="utf-8",
        )

    def _run(self) -> dict:
        env = os.environ.copy()
        env.update({
            "KENNISBANK_VAULT": str(self.vault),
            "KENNISBANK_PYTHON": sys.executable,
            "KB_EXT_PATH": str(REPO / "omp" / "extension.js"),
            "KB_CWD": str(self.tmp),
            "KB_END_LOG": str(self.log),
        })
        proc = subprocess.run(
            [NODE, "--input-type=module", "-e", HARNESS],
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=60, cwd=str(self.tmp),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_every_hook_event_is_registered_and_wired(self):
        out = self._run()
        for event in ("session_start", "before_agent_start", "tool_call", "session.compacting",
                      "session_before_shutdown", "session_shutdown"):
            self.assertIn(event, out["registered"])
        first = out["first"]
        self.assertIn("START-CONTEXT", first["message"]["content"])
        self.assertIn("RECOVER-CONTEXT", first["message"]["content"])
        self.assertIn("RETRIEVE:hoe werkte de kennisbank", first["message"]["content"])
        self.assertFalse(first["message"]["display"])
        self.assertTrue(first["systemPrompt"][0].startswith("<kennisbank-instructions>"))
        # pending session context is delivered once; marker prevents a second system prompt
        self.assertNotIn("START-CONTEXT", out["second"]["message"]["content"])
        self.assertIn("RETRIEVE:tweede vraag", out["second"]["message"]["content"])
        self.assertNotIn("systemPrompt", out["second"])
        # subagents skip session context and prompt retrieval
        self.assertIsNone(out.get("sub"))
        # web_search maps to Claude WebSearch payload
        self.assertIn("PRESEARCH:WebSearch:kennisbank marketplace omp", out["tool"]["additionalContext"])
        self.assertIn("CHECKPOINT-CTX", out["compact"]["context"][0])
        self.assertTrue(self.log.is_file())
        end = json.loads(self.log.read_text(encoding="utf-8"))
        self.assertEqual(end["hook_event_name"], "SessionEnd")
        self.assertEqual(end["session_id"], "sess-1")

    def test_missing_hooks_fail_open(self):
        shutil.rmtree(self.vault / ".claude" / "scripts")
        out = self._run()
        self.assertIn("registered", out)
        self.assertIsNone(out.get("tool"))
        self.assertIsNone(out.get("compact"))
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
