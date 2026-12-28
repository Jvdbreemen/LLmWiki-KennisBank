"""Tests for the temporary KennisBank pause switch (TASK-273)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"
sys.path.insert(0, str(SCRIPTS))

import _pause  # noqa: E402


class PauseModuleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-pause-"))
        self.saved = {k: os.environ.get(k) for k in ("KENNISBANK_VAULT", "KENNISBANK_PAUSE_FILE", "KENNISBANK_PAUSED")}
        os.environ["KENNISBANK_VAULT"] = str(self.tmp)
        os.environ.pop("KENNISBANK_PAUSE_FILE", None)
        os.environ.pop("KENNISBANK_PAUSED", None)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_add_expire_and_owner_scoping(self):
        now = time.time()
        _pause.add_pause("build", now + 120, ["retrieve"], "firmware build", now=now)
        _pause.add_pause("render", now + 60, ["maintenance"], "", now=now)
        self.assertTrue(_pause.is_paused("retrieve", now=now))
        self.assertTrue(_pause.is_paused("maintenance", now=now))
        self.assertFalse(_pause.is_paused("embed", now=now))
        self.assertIn("firmware build", _pause.describe(now=now))
        self.assertEqual(_pause.clear_pause("build"), 1)
        self.assertFalse(_pause.is_paused("retrieve", now=now))
        self.assertTrue(_pause.is_paused("maintenance", now=now))
        # render expires by itself
        self.assertFalse(_pause.is_paused("maintenance", now=now + 61))
        self.assertFalse(_pause.active_pauses(now=now + 61))

    def test_all_components_and_env_override(self):
        now = time.time()
        _pause.add_pause("manual", now + 60, None, "", now=now)
        for comp in ("retrieve", "maintenance", "embed", "mcp"):
            self.assertTrue(_pause.is_paused(comp, now=now))
        _pause.clear_pause(None)
        self.assertFalse(_pause.is_paused("retrieve", now=now))
        os.environ["KENNISBANK_PAUSED"] = "1"
        self.assertTrue(_pause.is_paused("retrieve", now=now))
        os.environ["KENNISBANK_PAUSED"] = "mcp"
        self.assertTrue(_pause.is_paused("mcp", now=now))
        self.assertFalse(_pause.is_paused("retrieve", now=now))

    def test_broken_pause_file_is_ignored(self):
        path = _pause.pause_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        self.assertFalse(_pause.is_paused("retrieve"))


class PauseCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-pause-cli-"))
        self.env = os.environ.copy()
        self.env["KENNISBANK_VAULT"] = str(self.tmp)
        self.env.pop("KENNISBANK_PAUSED", None)
        self.env.pop("KENNISBANK_PAUSE_FILE", None)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "kb-pause.py"), *args],
            capture_output=True, text=True, encoding="utf-8", env=self.env, timeout=30,
        )

    def test_on_status_off_roundtrip(self):
        on = self._cli("on", "--owner", "build", "--minutes", "30", "--component", "retrieve,embed", "--reason", "firmware build")
        self.assertEqual(on.returncode, 0, on.stderr)
        status = self._cli("status", "--json")
        self.assertEqual(status.returncode, 0, status.stderr)
        pauses = json.loads(status.stdout)["pauses"]
        self.assertEqual(len(pauses), 1)
        self.assertEqual(pauses[0]["owner"], "build")
        self.assertEqual(pauses[0]["components"], ["retrieve", "embed"])
        off = self._cli("off", "--owner", "build")
        self.assertEqual(off.returncode, 0, off.stderr)
        self.assertEqual(json.loads(self._cli("status", "--json").stdout)["pauses"], [])
        self.assertIn("niet gepauzeerd", self._cli("status").stdout)

    def test_until_in_the_past_is_rejected(self):
        proc = self._cli("on", "--until", "2001-01-01T00:00:00")
        self.assertNotEqual(proc.returncode, 0)


class PauseGatesTest(unittest.TestCase):
    """The hook and embedding seams really skip work while paused."""

    def test_retrieve_hook_and_presearch_skip_when_paused(self):
        tmp = Path(tempfile.mkdtemp(prefix="kb-pause-hook-"))
        try:
            env = os.environ.copy()
            env["KENNISBANK_VAULT"] = str(tmp)
            env["KENNISBANK_PAUSED"] = "1"
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "kb-retrieve.py")],
                input=json.dumps({"prompt": "een lange prompt die normaal embedt"}),
                capture_output=True, text=True, encoding="utf-8", env=env, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("gepauzeerd", proc.stdout)
            pre = subprocess.run(
                [sys.executable, str(SCRIPTS / "kb-presearch.py")],
                input=json.dumps({"tool_name": "WebSearch", "tool_input": {"query": "kennisbank"}}),
                capture_output=True, text=True, encoding="utf-8", env=env, timeout=30,
            )
            self.assertEqual(pre.returncode, 0, pre.stderr)
            self.assertEqual(pre.stdout.strip(), "")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_embedding_seam_returns_none_without_network(self):
        saved = os.environ.get("KENNISBANK_PAUSED")
        os.environ["KENNISBANK_PAUSED"] = "embed"
        try:
            import _embeddings
            # No Ollama needed: the pause gate returns before any HTTP call.
            self.assertIsNone(_embeddings.embed("test", timeout=0.1))
            self.assertIsNone(_embeddings.embed_query("test", timeout=0.1))
        finally:
            if saved is None:
                os.environ.pop("KENNISBANK_PAUSED", None)
            else:
                os.environ["KENNISBANK_PAUSED"] = saved

    def test_mcp_recall_reports_pause(self):
        saved = os.environ.get("KENNISBANK_PAUSED")
        os.environ["KENNISBANK_PAUSED"] = "mcp"
        try:
            from tests._loader import load_script
            kb_mcp = load_script("kb-mcp.py")
            self.assertIn("gepauzeerd", kb_mcp.recall_tool("testvraag"))
        finally:
            if saved is None:
                os.environ.pop("KENNISBANK_PAUSED", None)
            else:
                os.environ["KENNISBANK_PAUSED"] = saved


if __name__ == "__main__":
    unittest.main()
