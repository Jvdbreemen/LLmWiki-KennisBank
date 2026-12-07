# tests/test_archive_transcript.py
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _loader import load_script

mod = load_script("archive-transcript.py")


def _make_transcript(dir_: Path, name: str, n_records: int) -> Path:
    p = dir_ / name
    lines = []
    for i in range(n_records):
        lines.append(json.dumps({
            "type": "user", "sessionId": "ABCDEF1234567890",
            "cwd": "/home/u/myproject",
            "timestamp": "2026-06-24T10:00:00Z",
            "message": {"role": "user", "content": f"turn {i} with enough text to pass the size floor"},
        }))
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-arch-"))
        self.vault = self.tmp / "vault"
        self.src_dir = self.tmp / "src"
        self.src_dir.mkdir(parents=True)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_dest_path_shape(self):
        src = _make_transcript(self.src_dir, "session.jsonl", 5)
        hook = {"transcript_path": str(src), "session_id": "ABCDEF1234567890",
                "cwd": "/home/u/myproject"}
        dst = mod.dest_path(self.vault, hook, src)
        self.assertEqual(dst.parent, self.vault / "01-raw" / "transcripts")
        self.assertTrue(dst.name.endswith("-myproject-abcdef12.jsonl"), dst.name)

    def test_archive_copies_file(self):
        src = _make_transcript(self.src_dir, "session.jsonl", 5)
        hook = {"transcript_path": str(src), "session_id": "ABCDEF1234567890",
                "cwd": "/home/u/myproject"}
        res = mod.archive(hook, self.vault)
        self.assertEqual(res["status"], "archived")
        self.assertTrue(Path(res["dest"]).is_file())

    def test_archive_idempotent_same_session(self):
        src = _make_transcript(self.src_dir, "session.jsonl", 5)
        hook = {"transcript_path": str(src), "session_id": "ABCDEF1234567890",
                "cwd": "/home/u/myproject"}
        mod.archive(hook, self.vault)
        res2 = mod.archive(hook, self.vault)
        self.assertEqual(res2["status"], "skipped-uptodate")
        files = list((self.vault / "01-raw" / "transcripts").glob("*.jsonl"))
        self.assertEqual(len(files), 1)

    def test_archive_overwrites_when_source_grew(self):
        # Dekt de 'transcript groeit'-tak en de session-gekeyde dedup: een
        # gegroeide bron overschrijft DEZELFDE archieffile (1 bestand), ook al
        # zou de datum-prefix bij een dagovergang anders zijn.
        src = _make_transcript(self.src_dir, "session.jsonl", 5)
        hook = {"transcript_path": str(src), "session_id": "ABCDEF1234567890",
                "cwd": "/home/u/myproject"}
        mod.archive(hook, self.vault)
        _make_transcript(self.src_dir, "session.jsonl", 60)  # bron groeit
        res2 = mod.archive(hook, self.vault)
        self.assertEqual(res2["status"], "archived")
        files = list((self.vault / "01-raw" / "transcripts").glob("*.jsonl"))
        self.assertEqual(len(files), 1)

    def test_archive_skips_empty(self):
        src = self.src_dir / "tiny.jsonl"
        src.write_text("{}\n", encoding="utf-8")
        hook = {"transcript_path": str(src), "session_id": "X", "cwd": "/x"}
        res = mod.archive(hook, self.vault)
        self.assertEqual(res["status"], "skipped-empty")

    def test_archive_missing_source_is_error_not_raise(self):
        hook = {"transcript_path": str(self.src_dir / "nope.jsonl"),
                "session_id": "X", "cwd": "/x"}
        res = mod.archive(hook, self.vault)
        self.assertEqual(res["status"], "error")

    def test_main_exit_zero_on_garbage_stdin(self):
        import io
        old = sys.stdin
        sys.stdin = io.StringIO("not json at all")
        try:
            self.assertEqual(mod.main(), 0)
        finally:
            sys.stdin = old

    def _hook_stdin(self, src):
        return json.dumps({"transcript_path": str(src),
                           "session_id": "ABCDEF1234567890",
                           "cwd": "/home/u/myproject"})

    def _run_main(self, stdin_text):
        import io, os
        old_in, old_env = sys.stdin, os.environ.get("KENNISBANK_VAULT")
        os.environ["KENNISBANK_VAULT"] = str(self.vault)
        sys.stdin = io.StringIO(stdin_text)
        try:
            return mod.main()
        finally:
            sys.stdin = old_in
            if old_env is None:
                os.environ.pop("KENNISBANK_VAULT", None)
            else:
                os.environ["KENNISBANK_VAULT"] = old_env

    def test_main_skips_when_auto_archive_off(self):
        # Geen settings-bestand -> auto_archive default False -> niets archiveren.
        src = _make_transcript(self.src_dir, "session.jsonl", 5)
        rc = self._run_main(self._hook_stdin(src))
        self.assertEqual(rc, 0)
        tdir = self.vault / "01-raw" / "transcripts"
        self.assertEqual(list(tdir.glob("*.jsonl")) if tdir.exists() else [], [])

    def test_main_archives_when_auto_archive_on(self):
        (self.vault).mkdir(parents=True, exist_ok=True)
        (self.vault / "kennisbank-settings.json").write_text(
            '{"auto_archive": true}', encoding="utf-8")
        src = _make_transcript(self.src_dir, "session.jsonl", 5)
        rc = self._run_main(self._hook_stdin(src))
        self.assertEqual(rc, 0)
        files = list((self.vault / "01-raw" / "transcripts").glob("*.jsonl"))
        self.assertEqual(len(files), 1)


def _records(path: Path, recs: list) -> Path:
    path.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")
    return path


def _user(text, entrypoint):
    return {"type": "user", "entrypoint": entrypoint,
            "message": {"role": "user", "content": text}}


def _tool_result():
    return {"type": "user", "entrypoint": "sdk-cli",
            "message": {"role": "user", "content": [{"type": "tool_result", "content": "x"}]}}


class AgentInvocationTest(unittest.TestCase):
    """Regression 2026-11-20: a session-owner record ahead of queue-operation made
    the first-line filter blind; 885 one-shot SDK calls were archived."""

    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-agent-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_one_shot_sdk_call_behind_session_owner_is_skipped(self):
        p = _records(self.tmp / "judge.jsonl", [
            {"type": "session-owner", "sessionId": "s"},
            {"type": "queue-operation", "operation": "enqueue", "content": "You are evaluating"},
            _user("You are evaluating whether a staged git diff ...", "sdk-cli"),
            {"type": "assistant", "message": {"role": "assistant", "content": "{}"}},
            _tool_result(),
        ])
        self.assertTrue(mod._is_agent_invocation(p))

    def test_interactive_session_starting_with_a_queued_prompt_is_kept(self):
        p = _records(self.tmp / "real.jsonl", [
            {"type": "queue-operation", "operation": "enqueue", "content": "And it's not you!"},
            _user("And it's not you!", "cli"),
            _user("second prompt", "cli"),
        ])
        self.assertFalse(mod._is_agent_invocation(p))

    def test_multi_turn_sdk_session_is_kept(self):
        p = _records(self.tmp / "sdk-work.jsonl", [
            _user("first", "sdk-cli"), _tool_result(), _user("second", "sdk-cli")])
        self.assertFalse(mod._is_agent_invocation(p))

    def test_importer_uses_the_same_classifier(self):
        # PR #186 review: the importer kept the old first-line rule and still
        # skipped real sessions that start with a queued prompt.
        imp = load_script("import-cc-history.py")
        p = _records(self.tmp / "real.jsonl", [
            {"type": "queue-operation", "operation": "enqueue", "content": "hoi"},
            _user("hoi", "cli"), _user("tweede", "cli")])
        self.assertFalse(imp._is_agent_invocation(p))
        judge = _records(self.tmp / "judge.jsonl", [
            {"type": "session-owner"}, _user("You are evaluating", "sdk-cli")])
        self.assertTrue(imp._is_agent_invocation(judge))

    def test_damaged_later_user_record_keeps_the_session(self):
        # PR #186 review round 3: a truncated second prompt must not make a
        # multi-turn SDK session look like a one-shot call.
        p = self.tmp / "damaged.jsonl"
        p.write_text(json.dumps(_user("eerste", "sdk-cli")) + "\n"
                     + '{"type": "user", "entrypoint": "sdk-cli", "message": {"role": "us\n',
                     encoding="utf-8")
        self.assertFalse(mod._is_agent_invocation(p))

    def test_truncated_user_type_keeps_the_session(self):
        p = self.tmp / "truncated-type.jsonl"
        p.write_text(json.dumps(_user("first", "sdk-cli")) + '\n{"type": "us',
                     encoding="utf-8")
        self.assertFalse(mod._is_agent_invocation(p))

    def test_no_user_record_or_garbage_fails_open(self):
        p = self.tmp / "garbage.jsonl"
        p.write_text("not json\n{\"type\": \"summary\"}\n", encoding="utf-8")
        self.assertFalse(mod._is_agent_invocation(p))
        self.assertFalse(mod._is_agent_invocation(self.tmp / "missing.jsonl"))


if __name__ == "__main__":
    unittest.main()
