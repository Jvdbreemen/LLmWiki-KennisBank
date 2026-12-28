"""Tests for the generated OpenCode lifecycle plugin and config handling.

Hermetic: temp HOME/vault, and a Bun harness (skipped when bun is absent).
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
BUN = shutil.which("bun")

HARNESS = r"""
import { pathToFileURL } from "node:url";
const mod = await import(pathToFileURL(process.env.KB_PLUGIN_PATH).href);
const hooks = await mod.default({ directory: process.env.KB_CWD });
const out = { keys: Object.keys(hooks).sort() };
const envOut = { env: {} };
await hooks["shell.env"]({}, envOut);
out.vaultEnv = envOut.env.KENNISBANK_VAULT;
await hooks["chat.message"]({ sessionID: "s1" }, { parts: [{ type: "text", text: "hoe werkte de kennisbank ook alweer" }] });
const sys1 = { system: [] };
await hooks["experimental.chat.system.transform"]({ sessionID: "s1" }, sys1);
out.sys1 = sys1.system;
await hooks["tool.execute.before"]({ tool: "websearch", sessionID: "s1" }, { args: { query: "kennisbank omp" } });
const sys2 = { system: [] };
await hooks["experimental.chat.system.transform"]({ sessionID: "s1" }, sys2);
out.sys2 = sys2.system;
const compact = { context: [] };
await hooks["experimental.session.compacting"]({ sessionID: "s1" }, compact);
out.compact = compact.context;
await hooks.event({ event: { type: "session.deleted", properties: { sessionID: "s1" } } });
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(BUN, "bun not available")
class OpenCodePluginTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-opencode-"))
        self.home = self.tmp / "home"
        self.vault = self.tmp / "vault"
        self.scripts = self.vault / ".claude" / "scripts"
        self.scripts.mkdir(parents=True)
        self.config_dir = self.home / ".config" / "opencode"
        self.config_dir.mkdir(parents=True)
        self.log = self.tmp / "end.log"
        self.saved = {k: os.environ.get(k) for k in (
            "HOME", "USERPROFILE", "OPENCODE_CONFIG_DIR", "KENNISBANK_VAULT", "KENNISBANK_PYTHON", "KENNISBANK_PAUSED")}
        os.environ["HOME"] = str(self.home)
        os.environ["USERPROFILE"] = str(self.home)
        os.environ["OPENCODE_CONFIG_DIR"] = str(self.config_dir)
        os.environ["KENNISBANK_VAULT"] = str(self.vault)
        os.environ["KENNISBANK_PYTHON"] = sys.executable
        os.environ.pop("KENNISBANK_PAUSED", None)
        for name, marker in (("kb-session-start.py", "START-CONTEXT"), ("kb-session-end-recover.py", "RECOVER-CONTEXT")):
            (self.scripts / name).write_text(
                "import json, sys\nsys.stdin.read()\n"
                f"print(json.dumps({{'hookSpecificOutput': {{'additionalContext': {marker!r}}}}}))\n",
                encoding="utf-8",
            )
        (self.scripts / "kb-retrieve.py").write_text(
            "import json, sys\n"
            "data = json.loads(sys.stdin.read() or '{}')\n"
            "print(json.dumps({'hookSpecificOutput': {'additionalContext': 'RETRIEVE:' + data.get('prompt', '')[:24]}}))\n",
            encoding="utf-8",
        )
        (self.scripts / "kb-presearch.py").write_text(
            "import json, sys\n"
            "data = json.loads(sys.stdin.read() or '{}')\n"
            "ti = data.get('tool_input') or {}\n"
            "ctx = 'PRESEARCH:' + str(data.get('tool_name')) + ':' + str(ti.get('query') or ti.get('url'))\n"
            "print(json.dumps({'hookSpecificOutput': {'additionalContext': ctx}}))\n",
            encoding="utf-8",
        )
        (self.scripts / "kb-checkpoint.py").write_text(
            "import json, sys\nsys.stdin.read()\n"
            "print(json.dumps({'hookSpecificOutput': {'additionalContext': 'CHECKPOINT-CTX'}}))\n",
            encoding="utf-8",
        )
        (self.scripts / "kb-session-end.py").write_text(
            "import json, os, sys\n"
            "data = json.loads(sys.stdin.read() or '{}')\n"
            "open(os.environ['KB_END_LOG'], 'w', encoding='utf-8').write(json.dumps(data))\n",
            encoding="utf-8",
        )
        spec = importlib.util.spec_from_file_location("install_agent_envs", REPO / "scripts" / "install-agent-envs.py")
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)
        self.m._MCP_SELECTION = None

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.m._MCP_SELECTION = None

    def _plugin_path(self) -> Path:
        self.m.install_opencode(REPO, self.vault)
        return self.config_dir / "plugins" / "kennisbank.js"

    def test_existing_jsonc_config_is_updated_in_place(self):
        jsonc = self.config_dir / "opencode.jsonc"
        jsonc.write_text(
            '// user config\n{\n  // keep my comment\n  "plugin": ["oh-my-openagent@latest"],\n  "mcp": {}\n}\n',
            encoding="utf-8",
        )
        self.m.install_opencode(REPO, self.vault)
        self.assertFalse((self.config_dir / "opencode.json").exists(), "must not create a second config next to jsonc")
        data = json.loads(jsonc.read_text(encoding="utf-8"))
        self.assertIn("kennisbank", data["mcp"])
        self.assertEqual(data["mcp"]["kennisbank"]["type"], "local")
        self.assertEqual(data["plugin"], ["oh-my-openagent@latest"])

    def test_hook_llm_config_precedence(self):
        # Run the generated plugin and real Python resolver in its child process.
        # The probe only reports configuration; no model or network call is made.
        (self.scripts / "kb-retrieve.py").write_text(
            "import json, sys\n"
            f"sys.path.insert(0, {str(REPO / 'scripts')!r})\n"
            "import _llm\n"
            "sys.stdin.read()\n"
            "providers = _llm.providers()\n"
            "result = {'providers': providers, 'model': _llm.model_for(providers[0]), "
            "'endpoint': _llm._endpoint(providers[0])}\n"
            "print(json.dumps({'hookSpecificOutput': "
            "{'additionalContext': 'LLM-PROBE:' + json.dumps(result)}}))\n",
            encoding="utf-8",
        )
        plugin = self._plugin_path()
        config = self.vault / ".claude" / "kennisbank-llm.json"
        config_data = {
            "providers": ["ollama", "claude-cli"],
            "models": {"ollama": "custom-local:4b"},
            "endpoint": "http://ollama.example.invalid:12345",
        }
        base_env = os.environ.copy()
        for key in ("KB_LLM_PROVIDERS", "KB_LLM_MODEL", "KB_LLM_ENDPOINT"):
            base_env.pop(key, None)
        base_env.update({
            "KB_PLUGIN_PATH": str(plugin),
            "KB_CWD": str(self.tmp),
            "KB_END_LOG": str(self.log),
        })
        cases = (
            ("vault", config_data, {}, {
                "providers": ["ollama", "claude-cli"],
                "model": "custom-local:4b",
                "endpoint": "http://ollama.example.invalid:12345",
            }),
            ("explicit environment", config_data, {
                "KB_LLM_PROVIDERS": "ollama",
                "KB_LLM_MODEL": "override:4b",
                "KB_LLM_ENDPOINT": "http://override.example.invalid:11434",
            }, {
                "providers": ["ollama"],
                "model": "override:4b",
                "endpoint": "http://override.example.invalid:11434",
            }),
            ("endpoint only", config_data, {
                "KB_LLM_ENDPOINT": "http://override.example.invalid:11434",
            }, {
                "providers": ["ollama", "claude-cli"],
                "model": "custom-local:4b",
                "endpoint": "http://override.example.invalid:11434",
            }),
            ("empty vault", None, {}, {
                "providers": ["ollama"],
                "model": self.m.KB_LLM_MODEL_DEFAULT,
                "endpoint": "http://localhost:11434",
            }),
        )
        for name, cfg, overrides, expected in cases:
            with self.subTest(name=name):
                if cfg is None:
                    config.unlink(missing_ok=True)
                else:
                    config.write_text(json.dumps(cfg), encoding="utf-8")
                proc = subprocess.run(
                    [BUN, "-e", HARNESS], capture_output=True, text=True,
                    encoding="utf-8", env={**base_env, **overrides},
                    timeout=60, cwd=str(self.tmp),
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                output = json.loads(proc.stdout.strip().splitlines()[-1])
                lines = "\n".join(output["sys1"]).splitlines()
                probes = [line.removeprefix("LLM-PROBE:") for line in lines
                          if line.startswith("LLM-PROBE:")]
                self.assertEqual(len(probes), 1, lines)
                self.assertEqual(json.loads(probes[0]), expected)

    def test_generated_plugin_hooks_cover_the_lifecycle(self):
        plugin = self._plugin_path()
        env = os.environ.copy()
        env.update({
            "KB_PLUGIN_PATH": str(plugin),
            "KB_CWD": str(self.tmp),
            "KB_END_LOG": str(self.log),
        })
        proc = subprocess.run(
            [BUN, "-e", HARNESS], capture_output=True, text=True, encoding="utf-8",
            env=env, timeout=60, cwd=str(self.tmp),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        for name in ("chat.message", "tool.execute.before", "experimental.chat.system.transform",
                     "experimental.session.compacting", "event", "shell.env"):
            self.assertIn(name, out["keys"])
        self.assertEqual(out["vaultEnv"].replace("\\", "/"), str(self.vault).replace("\\", "/"))
        joined1 = "\n".join(out["sys1"])
        self.assertIn("START-CONTEXT", joined1)
        self.assertIn("RECOVER-CONTEXT", joined1)
        self.assertIn("RETRIEVE:hoe werkte de kennisbank", joined1)
        self.assertIn("<kennisbank-instructions>", joined1)
        self.assertIn("PRESEARCH:WebSearch:kennisbank omp", "\n".join(out["sys2"]))
        self.assertIn("CHECKPOINT-CTX", "\n".join(out["compact"]))
        self.assertTrue(self.log.is_file(), "session.deleted must run kb-session-end.py")
        self.assertEqual(json.loads(self.log.read_text(encoding="utf-8"))["hook_event_name"], "SessionEnd")


if __name__ == "__main__":
    unittest.main()
