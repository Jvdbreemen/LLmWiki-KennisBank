"""Tests for the native Hermes KennisBank plugin (hermes/__init__.py).

Drives the real plugin hooks against a fixture vault with fake hook scripts.
Hermetic: temp vault + temp HERMES_HOME only.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _load_plugin():
    spec = importlib.util.spec_from_file_location("kb_hermes_plugin", REPO / "hermes" / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeCtx:
    def __init__(self, cwd: str):
        self.cwd = cwd
        self.hooks = {}

    def session_cwd(self) -> str:
        return self.cwd

    def register_hook(self, name, callback, **kwargs):
        self.hooks[name] = callback


class HermesPluginTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-hermes-plugin-"))
        self.vault = self.tmp / "vault"
        self.scripts = self.vault / ".claude" / "scripts"
        self.scripts.mkdir(parents=True)
        self.log = self.tmp / "calls.log"
        self.saved = {k: os.environ.get(k) for k in ("KENNISBANK_VAULT", "KENNISBANK_PYTHON")}
        os.environ["KENNISBANK_VAULT"] = str(self.vault)
        os.environ["KENNISBANK_PYTHON"] = sys.executable
        self._hook("kb-session-start.py", "START-CONTEXT")
        self._hook("kb-session-end-recover.py", "RECOVER-CONTEXT")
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
            "print(json.dumps({'hookSpecificOutput': {'additionalContext': ctx, 'permissionDecision': 'defer'}}))\n",
            encoding="utf-8",
        )
        for name in ("kb-session-end.py", "kb-checkpoint.py"):
            (self.scripts / name).write_text(
                "import json, os, sys\n"
                "data = json.loads(sys.stdin.read() or '{}')\n"
                f"with open({repr(str(self.log))}, 'a', encoding='utf-8') as fh:\n"
                "    fh.write('" + name + " ' + json.dumps(data) + '\\n')\n",
                encoding="utf-8",
            )
        self.mod = _load_plugin()
        self.ctx = FakeCtx(str(self.tmp))
        self.mod.register(self.ctx)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _hook(name: str, marker: str) -> None:
        pass

    def _hook(self, name: str, marker: str) -> None:
        (self.scripts / name).write_text(
            "import json, sys\n"
            "sys.stdin.read()\n"
            f"print(json.dumps({{'hookSpecificOutput': {{'additionalContext': {marker!r}}}}}))\n",
            encoding="utf-8",
        )

    def test_registers_all_lifecycle_hooks(self):
        for name in ("on_session_start", "on_session_end", "pre_llm_call", "pre_tool_call", "post_compaction"):
            self.assertIn(name, self.ctx.hooks)

    def test_session_start_prompt_retrieval_and_presearch_queue(self):
        self.ctx.hooks["on_session_start"](session_id="s1")
        first = self.ctx.hooks["pre_llm_call"](
            user_message="hoe werkte de kennisbank ook alweer", is_first_turn=True, session_id="s1"
        )
        self.assertIsNotNone(first)
        self.assertIn("START-CONTEXT", first["context"])
        self.assertIn("RECOVER-CONTEXT", first["context"])
        self.assertIn("RETRIEVE:hoe werkte de kennisbank", first["context"])

        self.assertIsNone(
            self.ctx.hooks["pre_tool_call"](
                tool_name="web_search", args={"query": "kennisbank marketplace"}, session_id="s1"
            )
        )
        second = self.ctx.hooks["pre_llm_call"](
            user_message="tweede vraag over kennisbank", is_first_turn=False, session_id="s1"
        )
        self.assertNotIn("START-CONTEXT", second["context"])
        self.assertIn("RETRIEVE:tweede vraag over", second["context"])
        self.assertIn("PRESEARCH:WebSearch:kennisbank marketplace", second["context"])

        self.ctx.hooks["pre_tool_call"](
            tool_name="web_extract", args={"url": "https://example.org/doc"}, session_id="s1"
        )
        third = self.ctx.hooks["pre_llm_call"](
            user_message="derde vraag over kennisbank", is_first_turn=False, session_id="s1"
        )
        self.assertIn("PRESEARCH:WebFetch:https://example.org/doc", third["context"])

    def test_session_end_and_compaction_run_scripts(self):
        self.ctx.hooks["on_session_start"](session_id="s2")
        self.ctx.hooks["post_compaction"](session_id="s2")
        self.ctx.hooks["on_session_end"](session_id="s2")
        text = self.log.read_text(encoding="utf-8")
        self.assertIn("kb-checkpoint.py", text)
        self.assertIn("kb-session-end.py", text)
        self.assertIn('"session_id": "s2"', text)

    def test_missing_scripts_fail_open(self):
        shutil.rmtree(self.scripts)
        self.assertIsNone(self.ctx.hooks["on_session_start"](session_id="s3"))
        result = self.ctx.hooks["pre_llm_call"](
            user_message="een vraag over kennisbank zonder scripts", is_first_turn=True, session_id="s3"
        )
        self.assertIsNone(result)
        self.assertIsNone(
            self.ctx.hooks["pre_tool_call"](tool_name="web_search", args={"query": "x"}, session_id="s3")
        )
        self.assertIsNone(self.ctx.hooks["on_session_end"](session_id="s3"))


if __name__ == "__main__":
    unittest.main()
