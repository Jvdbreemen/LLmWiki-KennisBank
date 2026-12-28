"""Checkpoint-primitief (TASK-79): stub bij PreCompact, melding vóór de gate.

De drie manieren waarop dit stil kon breken:
1. De PreCompact-stub schrijft terwijl de toggle uit staat (opt-in geschonden),
   of schrijft niet terwijl hij aan staat.
2. De melding hangt achter de 300s-freshness-gate en valt precies bij
   source=compact weg.
3. --register accepteert een pad buiten 01-raw/checkpoints/.
"""
from __future__ import annotations

import json
import os
import sys
import unittest
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from tests._loader import load_script  # noqa: E402


class CheckpointBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self._tmp.name)
        (self.vault / ".claude").mkdir()
        (self.vault / "01-raw" / "checkpoints").mkdir(parents=True)
        self._saved_env = os.environ.get("KENNISBANK_VAULT")
        os.environ["KENNISBANK_VAULT"] = str(self.vault)
        self.mod = load_script("kb-checkpoint.py")

    def tearDown(self):
        if self._saved_env is None:
            os.environ.pop("KENNISBANK_VAULT", None)
        else:
            os.environ["KENNISBANK_VAULT"] = self._saved_env
        self._tmp.cleanup()

    def _set_toggle(self, value: bool) -> None:
        (self.vault / "kennisbank-settings.json").write_text(
            json.dumps({"checkpoints": value}), encoding="utf-8")


class PreCompactStubTest(CheckpointBase):
    PAYLOAD = {"trigger": "auto", "session_id": "s1",
               "transcript_path": "/tmp/t.jsonl", "cwd": "/repo"}

    def test_toggle_off_writes_nothing(self):
        self._set_toggle(False)
        self.assertFalse(self.mod.record_precompact(self.vault, self.PAYLOAD))
        self.assertEqual(self.mod.pending(self.vault), [])

    def test_toggle_missing_defaults_to_off(self):
        self.assertFalse(self.mod.record_precompact(self.vault, self.PAYLOAD))
        self.assertEqual(self.mod.pending(self.vault), [])

    def test_toggle_on_writes_stub(self):
        self._set_toggle(True)
        self.assertTrue(self.mod.record_precompact(self.vault, self.PAYLOAD))
        items = self.mod.pending(self.vault)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["type"], "auto")
        self.assertEqual(items[0]["transcript_path"], "/tmp/t.jsonl")

    def test_pending_is_bounded(self):
        self._set_toggle(True)
        for _ in range(self.mod.MAX_PENDING + 5):
            self.mod.record_precompact(self.vault, self.PAYLOAD)
        self.assertEqual(len(self.mod.pending(self.vault)), self.mod.MAX_PENDING)


class RegisterAndDoneTest(CheckpointBase):
    def test_register_inside_checkpoint_dir(self):
        md = self.vault / "01-raw" / "checkpoints" / "checkpoint-x.md"
        md.write_text("## Actieve taak\n", encoding="utf-8")
        self.assertIsNone(self.mod.register_manual(self.vault, str(md)))
        items = self.mod.pending(self.vault)
        self.assertEqual(items[0]["type"], "manual")

    def test_register_outside_checkpoint_dir_refused(self):
        md = self.vault / "elders.md"
        md.write_text("x", encoding="utf-8")
        err = self.mod.register_manual(self.vault, str(md))
        self.assertIsNotNone(err)
        self.assertEqual(self.mod.pending(self.vault), [])

    def test_register_works_regardless_of_toggle(self):
        # Handmatig registreren mag NIET achter de toggle zitten.
        self._set_toggle(False)
        md = self.vault / "01-raw" / "checkpoints" / "c.md"
        md.write_text("x", encoding="utf-8")
        self.assertIsNone(self.mod.register_manual(self.vault, str(md)))
        self.assertEqual(len(self.mod.pending(self.vault)), 1)

    def test_done_clears_pending_idempotent(self):
        md = self.vault / "01-raw" / "checkpoints" / "c.md"
        md.write_text("x", encoding="utf-8")
        self.mod.register_manual(self.vault, str(md))
        self.assertEqual(self.mod.mark_done(self.vault), 1)
        self.assertEqual(self.mod.mark_done(self.vault), 0)
        self.assertEqual(self.mod.pending(self.vault), [])


class NotifyTest(CheckpointBase):
    def test_silent_when_nothing_pending(self):
        self.assertEqual(self.mod.notify_text(self.vault, "startup"), "")

    def test_compact_source_gets_urgent_lead(self):
        md = self.vault / "01-raw" / "checkpoints" / "c.md"
        md.write_text("x", encoding="utf-8")
        self.mod.register_manual(self.vault, str(md))
        text = self.mod.notify_text(self.vault, "compact")
        self.assertIn("compaction", text.lower())
        self.assertIn("/checkpoint load", text)

    def test_startup_source_reports_count(self):
        md = self.vault / "01-raw" / "checkpoints" / "c.md"
        md.write_text("x", encoding="utf-8")
        self.mod.register_manual(self.vault, str(md))
        text = self.mod.notify_text(self.vault, "startup")
        self.assertIn("1 open checkpoint", text)


class StdinHandlingTest(CheckpointBase):
    """TASK-254: only the PreCompact hook mode may read stdin.

    An agent shell tool can hand the script a stdin pipe that never closes.
    A subcommand that reads it blocks forever before doing its work.
    """

    SCRIPT = SCRIPTS / "kb-checkpoint.py"

    def _run_with_open_stdin(self, *args: str) -> int:
        import subprocess
        proc = subprocess.Popen(
            [sys.executable, str(self.SCRIPT), *args],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=os.environ.copy())
        try:
            return proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            self.fail(f"kb-checkpoint.py {' '.join(args)} blocked on an open stdin pipe")
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()

    def test_subcommands_do_not_read_stdin(self):
        md = self.vault / "01-raw" / "checkpoints" / "c.md"
        md.write_text("x", encoding="utf-8")
        for args in (("--register", str(md)), ("--list",),
                     ("--notify", "--source", "startup"), ("--done",)):
            with self.subTest(args=args):
                self.assertEqual(self._run_with_open_stdin(*args), 0)
        self.assertEqual(self.mod.pending(self.vault), [],
                         "--done must have closed the registered checkpoint")

    def test_unknown_argument_neither_blocks_nor_writes_a_stub(self):
        # A typo or a flag added later must not fall through into hook mode.
        self._set_toggle(True)
        self.assertEqual(self._run_with_open_stdin("--unknown"), 0)
        self.assertEqual(self.mod.pending(self.vault), [])

    def test_hook_mode_still_reads_payload(self):
        import subprocess
        self._set_toggle(True)
        payload = json.dumps({"trigger": "auto", "transcript_path": "/tmp/t.jsonl"})
        subprocess.run([sys.executable, str(self.SCRIPT)], input=payload.encode(),
                       env=os.environ.copy(), timeout=10, check=True)
        items = self.mod.pending(self.vault)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["transcript_path"], "/tmp/t.jsonl")


class CoordinatorWiringTest(unittest.TestCase):
    """De melding moet vóór de freshness-gate zitten en source moet geparsed worden."""

    def test_notify_runs_even_when_state_is_fresh(self):
        m = load_script("kb-session-start.py")
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            runtime = vault / ".claude"
            (runtime / "scripts").mkdir(parents=True)
            (runtime / m.STATE_NAME).write_text(
                json.dumps({"completed_at": 10_000.0,
                            "clients": {"claude": 10_000.0}}), encoding="utf-8")

            seen = []

            def runner(job, scripts, payload):
                seen.append((job.script, job.args))
                return m.Result(script=job.script)

            payload = json.dumps({"source": "compact"}).encode()
            m.coordinate("claude", vault, payload, runner=runner, now=10_060.0)
            self.assertEqual(
                seen, [("kb-checkpoint.py", ("--notify", "--source", "compact"))],
                "verse state mag alles overslaan BEHALVE de checkpoint-melding")

    def test_manifest_has_precompact_hook_with_timeout(self):
        import _hooks_manifest as man
        events = {(e, s) for e, s, _ in man.hooks()}
        self.assertIn(("PreCompact", "kb-checkpoint.py"), events)
        self.assertEqual(man.timeout("kb-checkpoint.py"), 15)


if __name__ == "__main__":
    unittest.main()


class SessionScopedDoneTest(CheckpointBase):
    """TASK-256: --done must not close another session's pending checkpoint."""

    def _stub(self, session_id: str, transcript: str):
        self._set_toggle(True)
        self.assertTrue(self.mod.record_precompact(self.vault, {
            "trigger": "auto", "session_id": session_id,
            "transcript_path": transcript}))

    def test_done_closes_only_current_session(self):
        self._stub("s1", "/tmp/one.jsonl")
        self._stub("s2", "/tmp/two.jsonl")
        self.assertEqual(self.mod.mark_done(self.vault, session_id="s1"), 1)
        left = self.mod.pending(self.vault)
        self.assertEqual([e.get("session_id") for e in left], ["s2"])

    def test_done_matches_transcript_path(self):
        self._stub("s1", "/tmp/one.jsonl")
        self._stub("s2", "/tmp/two.jsonl")
        self.assertEqual(
            self.mod.mark_done(self.vault, transcript_path="/tmp/one.jsonl"), 1)
        self.assertEqual(
            [e.get("session_id") for e in self.mod.pending(self.vault)], ["s2"])

    def test_all_keeps_old_behaviour(self):
        self._stub("s1", "/tmp/one.jsonl")
        self._stub("s2", "/tmp/two.jsonl")
        self.assertEqual(self.mod.mark_done(self.vault, all=True), 2)
        self.assertEqual(self.mod.pending(self.vault), [])

    def test_stub_without_identity_is_not_created(self):
        self._set_toggle(True)
        self.assertFalse(self.mod.record_precompact(self.vault, {"trigger": "auto"}))
        self.assertEqual(self.mod.pending(self.vault), [])

    def test_legacy_identicom_less_pending_is_closed_by_default(self):
        state = self.vault / ".claude" / self.mod.STATE_NAME
        state.write_text(json.dumps({"pending": [
            {"type": "auto", "created_at": 1.0, "trigger": "auto"},
            {"type": "auto", "created_at": 2.0, "session_id": "other",
             "transcript_path": "/tmp/other.jsonl"}]}), encoding="utf-8")
        self.assertEqual(self.mod.mark_done(self.vault, session_id="s1"), 1)
        left = self.mod.pending(self.vault)
        self.assertEqual([e.get("session_id") for e in left], ["other"])

    def test_manual_registration_carries_env_session_identity(self):
        old = os.environ.get("PI_SESSION_ID")
        os.environ["PI_SESSION_ID"] = "s9"
        try:
            md = self.vault / "01-raw" / "checkpoints" / "c.md"
            md.write_text("x", encoding="utf-8")
            self.assertIsNone(self.mod.register_manual(self.vault, str(md)))
            self.assertEqual(self.mod.pending(self.vault)[0].get("session_id"), "s9")
            self.assertEqual(self.mod.mark_done(self.vault), 1)
        finally:
            if old is None:
                os.environ.pop("PI_SESSION_ID", None)
            else:
                os.environ["PI_SESSION_ID"] = old

    def test_cli_done_accepts_session_and_all(self):
        import subprocess
        self._stub("s1", "/tmp/one.jsonl")
        self._stub("s2", "/tmp/two.jsonl")
        script = SCRIPTS / "kb-checkpoint.py"
        env = os.environ.copy()
        env.pop("PI_SESSION_ID", None)
        r = subprocess.run([sys.executable, str(script), "--done", "--session", "s1"],
                           capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([e.get("session_id") for e in self.mod.pending(self.vault)],
                         ["s2"])
        r = subprocess.run([sys.executable, str(script), "--done", "--all"],
                           capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mod.pending(self.vault), [])
