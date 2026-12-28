"""Tests for the marketplace plugin package (TASK-268/270).

Covers manifests, version sync, plugin skills sync, the vault-agnostic
launchers and the Claude plugin hooks manifest. Hermetic: temp HOME/vault only.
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


def _read_json(rel: str) -> dict:
    return json.loads((REPO / rel).read_text(encoding="utf-8"))


class PluginManifestTest(unittest.TestCase):
    def test_manifests_agree_on_name_source_and_version(self):
        marketplace = _read_json(".claude-plugin/marketplace.json")
        plugin = _read_json(".claude-plugin/plugin.json")
        package = _read_json("package.json")
        entry = marketplace["plugins"][0]
        self.assertEqual(entry["name"], "kennisbank")
        self.assertEqual(plugin["name"], "kennisbank")
        self.assertEqual(entry["source"], "./")
        versions = {entry["version"], plugin["version"], package["version"]}
        self.assertEqual(len(versions), 1, f"version drift: {versions}")

    def test_version_matches_latest_changelog_and_sync_script_passes(self):
        proc = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "sync-plugin-version.py"), "--check"],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_omp_extension_declared_and_present(self):
        package = _read_json("package.json")
        exts = package["omp"]["extensions"]
        self.assertIn("./omp/extension.js", exts)
        ext = REPO / "omp" / "extension.js"
        text = ext.read_text(encoding="utf-8")
        for event in (
            "session_start", "before_agent_start", "tool_call",
            "session.compacting", "session_before_shutdown", "session_shutdown",
        ):
            self.assertIn(f'guard("{event}"', text)
        for script in (
            "kb-session-start.py", "kb-session-end-recover.py", "kb-retrieve.py",
            "kb-presearch.py", "kb-checkpoint.py", "kb-session-end.py",
        ):
            self.assertIn(script, text)

    def test_mcp_config_uses_vault_agnostic_launcher(self):
        mcp = _read_json(".mcp.json")
        srv = mcp["mcpServers"]["kennisbank"]
        self.assertEqual(srv["command"], "python")
        self.assertEqual(srv["args"], ["${CLAUDE_PLUGIN_ROOT}/bin/kb-mcp"])
        self.assertTrue((REPO / "bin" / "kb-mcp").is_file())
        self.assertNotIn("Kluis", json.dumps(mcp))
        self.assertNotIn("D:/", json.dumps(mcp))

    def test_plugin_skills_are_in_sync(self):
        proc = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "build-plugin-skills.py"), "--check"],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        plugin = _read_json(".claude-plugin/plugin.json")
        skills_dir = REPO / plugin["skills"].lstrip("./")
        self.assertTrue(skills_dir.is_dir())
        self.assertTrue(any(skills_dir.glob("*/SKILL.md")))

    def test_claude_plugin_hooks_cover_every_kennisbank_hook(self):
        hooks = _read_json("hooks/hooks.json")["hooks"]
        blob = json.dumps(hooks, ensure_ascii=False)
        for script in (
            "kb-session-start.py", "kb-session-end-recover.py", "kb-retrieve.py",
            "kb-presearch.py", "kb-checkpoint.py", "kb-session-end.py",
        ):
            self.assertIn(script, blob, script)
        self.assertIn("${CLAUDE_PLUGIN_ROOT}/bin/kb-hook", blob)
        events = set(hooks)
        for event in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PreCompact", "SessionEnd"):
            self.assertIn(event, events)
        self.assertEqual(hooks["PreToolUse"][0]["matcher"], "WebSearch|WebFetch")


class PluginLauncherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-plugin-"))
        self.vault = self.tmp / "vault"
        (self.vault / ".claude" / "scripts").mkdir(parents=True)
        self.pointer = self.tmp / "vault-pointer"
        self.pointer.write_text(str(self.vault) + "\n", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _env(self) -> dict:
        env = os.environ.copy()
        env.pop("KENNISBANK_VAULT", None)
        env["KENNISBANK_VAULT_POINTER"] = str(self.pointer)
        env["HOME"] = str(self.tmp)
        env["USERPROFILE"] = str(self.tmp)
        return env

    def test_kb_mcp_resolves_vault_from_pointer_and_prints_actionable_error(self):
        proc = subprocess.run(
            [sys.executable, str(REPO / "bin" / "kb-mcp")],
            capture_output=True, text=True, encoding="utf-8", env=self._env(), timeout=30,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("not provisioned", proc.stderr)

    def test_kb_mcp_runs_the_vault_server(self):
        fake = self.vault / ".claude" / "scripts" / "kb-mcp.py"
        fake.write_text("import os, sys\nprint('vault=' + os.environ.get('KENNISBANK_VAULT', ''))\n", encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(REPO / "bin" / "kb-mcp")],
            capture_output=True, text=True, encoding="utf-8", env=self._env(), timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), f"vault={self.vault}")

    def test_kb_hook_runs_script_with_vault_env_and_is_fail_open(self):
        fake = self.vault / ".claude" / "scripts" / "kb-retrieve.py"
        fake.write_text(
            "import json, os, sys\n"
            "data = json.loads(sys.stdin.read() or '{}')\n"
            "print(json.dumps({'hookSpecificOutput': {'additionalContext': os.environ['KENNISBANK_VAULT'] + '|' + data['prompt']}}))\n",
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, str(REPO / "bin" / "kb-hook"), "kb-retrieve.py"],
            input='{"prompt": "hallo"}',
            capture_output=True, text=True, encoding="utf-8", env=self._env(), timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["hookSpecificOutput"]["additionalContext"], f"{self.vault}|hallo")

        missing = subprocess.run(
            [sys.executable, str(REPO / "bin" / "kb-hook"), "does-not-exist.py"],
            input="{}", capture_output=True, text=True, encoding="utf-8", env=self._env(), timeout=30,
        )
        self.assertEqual(missing.returncode, 0)
        self.assertEqual(missing.stdout, "")

    def test_vaultpath_reads_the_pointer_file(self):
        code = (
            "import sys; sys.path.insert(0, r'%s'); "
            "import _vaultpath; print(_vaultpath.vault_root())" % (REPO / "scripts")
        )
        env = self._env()
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                              encoding="utf-8", env=env, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), str(self.vault))


if __name__ == "__main__":
    unittest.main()
