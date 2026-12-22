"""OMP (oh-my-pi) sessions as a source: read in place, import as metadata, distil a closed version.

No OMP install, no model, no network: the session store is a temp dir and the lease check is patched."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from _loader import load_script

import _omp_session as omp
import _session_stub as stub
import _sweepstate
import _transcript

imp = load_script("import-cc-history.py")
notify = load_script("distill-notify.py")
wiki = load_script("wiki-distill.py")

SID = "01a1-Feed-0000"
SECRET = "the abandoned branch"


def msg(eid, parent, role, content):
    return {"type": "message", "id": eid, "parentId": parent, "timestamp": "2026-10-21T09:00:00Z",
            "message": {"role": role, "content": content, "model": "m1"}}


def records(sid=SID):
    return [
        {"type": "title", "title": "a title slot before the header"},
        {"type": "session", "id": sid, "version": 3, "cwd": "/home/u/proj", "timestamp": "2026-10-21T09:00:00Z"},
        msg("a", None, "user", "How does the archive hook work?"),
        msg("b", "a", "assistant", [{"type": "text", "text": SECRET}]),
        msg("c", "a", "assistant", [{"type": "text", "text": "It copies the file."}, {"type": "toolCall", "name": "x"}]),
        msg("d", "c", "user", [{"type": "text", "text": "Thanks."}]),
    ]


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kb-omp-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.vault = self.tmp / "vault"
        self.stubs = self.vault / "01-raw" / "sessies"
        self.store = self.tmp / "sessions"
        self.session = self.store / "proj" / "s.jsonl"
        self.session.parent.mkdir(parents=True)
        self.write(records())

    def write(self, recs, path=None):
        (path or self.session).write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")

    def run_import(self, live=frozenset(), *extra):
        argv = ["import-cc-history.py", "--source-format", "omp", "--source", str(self.store),
                "--vault", str(self.vault), *extra]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(imp, "live_session_ids", return_value=None if live is None else set(live)):
            return imp.main()

    def found(self):
        return sorted(self.stubs.glob("*.md")) if self.stubs.exists() else []

    def pending(self, live=frozenset()):
        with mock.patch.object(omp, "live_session_ids", return_value=None if live is None else set(live)) as self.lease, \
                mock.patch.object(omp, "omp_available", return_value=True):
            return notify.pending_omp(self.vault)


class ReaderTest(Base):
    def test_only_the_active_branch_is_read(self):
        self.assertEqual([t for _, t in _transcript.iter_turns(self.session)],
                         ["How does the archive hook work?", "It copies the file.", "Thanks."])
        for text in (_transcript.strip_to_text(self.session), _sweepstate.transcript_text(self.session)):
            self.assertIn("It copies the file.", text)
            self.assertNotIn(SECRET, text)

    def test_a_parent_cycle_ends(self):
        self.write([records()[1], msg("a", "b", "user", "x"), msg("b", "a", "user", "y")])
        self.assertEqual(omp.active_entry_ids(self.session)[1], {"a", "b"})

    def said(self):
        return [t for _, t in _transcript.iter_turns(self.session)]

    def test_an_entry_beside_the_branch_names_the_leaf(self):
        side = msg("z", "b", "assistant", "beside")
        self.write(records() + [{**side, "activeLeafId": "d"}])
        self.assertEqual(self.said()[-1], "Thanks.")
        self.write(records() + [{**side, "activeLeafId": "missing"}])
        self.assertEqual(self.said()[-1], "Thanks.")
        self.write(records() + [{**side, "activeLeafId": None}])
        self.assertEqual(self.said(), [])

    def test_the_first_file_format_is_one_chain(self):
        old = [{k: v for k, v in m.items() if k not in ("id", "parentId")} for m in records()[2:]]
        self.write([{"type": "session", "id": SID}] + old)
        self.assertEqual(len(self.said()), 4)

    def test_the_xdg_store_is_used_on_linux_only_when_it_exists(self):
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("OMP_", "PI_"))}
        clean["XDG_DATA_HOME"] = str(self.tmp)
        with mock.patch.dict(os.environ, clean, clear=True), mock.patch.object(omp.sys, "platform", "linux"), \
                mock.patch.object(omp.Path, "home", return_value=self.tmp / "home"):
            self.assertEqual(omp.omp_sessions_dir(), self.tmp / "home" / ".omp" / "agent" / "sessions")
            (self.tmp / "omp").mkdir()
            self.assertEqual(omp.omp_sessions_dir(), self.tmp / "omp" / "sessions")
            os.environ["PI_CONFIG_DIR"] = "elsewhere"
            self.assertEqual(omp.omp_sessions_dir(), self.tmp / "omp" / "sessions")
            os.environ["PI_CODING_AGENT_DIR"] = str(self.tmp / "agent")
            self.assertEqual(omp.omp_sessions_dir(), self.tmp / "agent" / "sessions")
            del os.environ["PI_CODING_AGENT_DIR"]
            with mock.patch.object(omp.sys, "platform", "win32"):
                self.assertEqual(omp.omp_sessions_dir(), self.tmp / "home" / "elsewhere" / "agent" / "sessions")

    def test_a_read_error_is_not_the_end_of_the_session(self):
        real = Path.open

        class Broken:
            def __init__(self, stream): self.stream = stream
            def __enter__(self): return self
            def __exit__(self, *a): self.stream.close()
            def __iter__(self):
                for number, line in enumerate(self.stream):
                    if number == 4:
                        raise OSError("read error")
                    yield line
        with mock.patch.object(Path, "open", lambda p, *a, **k: Broken(real(p, *a, **k))):
            with self.assertRaises(OSError):
                self.said()
            with self.assertRaises(OSError):
                omp.active_entry_ids(self.session)

    def test_a_broken_line_is_skipped(self):
        with self.session.open("a", encoding="utf-8") as f:
            f.write("{broken\n")
        self.assertEqual(len(list(_transcript.iter_turns(self.session))), 3)

    def test_a_claude_transcript_is_not_an_omp_session(self):
        self.write([{"type": "user", "message": {"role": "user", "content": "hello"}}])
        self.assertFalse(omp.is_omp_session(self.session))
        self.assertEqual(list(_transcript.iter_turns(self.session)), [("user", "hello")])

    def test_store_location_follows_the_environment(self):
        clean = {k: v for k, v in os.environ.items() if k not in ("OMP_PROFILE", "PI_PROFILE", "PI_CODING_AGENT_DIR", "XDG_DATA_HOME")}
        clean["PI_CONFIG_DIR"] = "/conf"   # under the home directory all the same
        with mock.patch.dict(os.environ, clean, clear=True), mock.patch.object(omp.Path, "home", return_value=self.tmp):
            self.assertEqual(omp.omp_sessions_dir(), self.tmp / "conf" / "agent" / "sessions")
            os.environ["OMP_PROFILE"] = "work"
            self.assertEqual(omp.omp_sessions_dir(), self.tmp / "conf" / "profiles" / "work" / "agent" / "sessions")


class LeaseTest(unittest.TestCase):
    def check(self, returncode=0, stdout="", which="omp"):
        with mock.patch.object(omp.shutil, "which", return_value=which), \
                mock.patch.object(omp.subprocess, "run",
                                  return_value=SimpleNamespace(returncode=returncode, stdout=stdout)):
            return omp.live_session_ids(["a", "b"])

    def test_held_ids_are_returned(self):
        self.assertEqual(self.check(stdout='{"held": ["b"]}'), {"b"})

    def test_every_id_is_asked_in_batches(self):
        asked = []

        def run(cmd, **kw):
            self.assertEqual(cmd[1:5], ["session", "lease", "--json", "--"])
            asked.append(cmd[5:])
            return SimpleNamespace(returncode=0, stdout=json.dumps({"held": [cmd[-1]], "unknown": []}))
        ids = [f"s{i}" for i in range(100)]
        with mock.patch.object(omp.shutil, "which", return_value="omp"), mock.patch.object(omp.subprocess, "run", run):
            self.assertEqual(omp.live_session_ids(ids), {"s79", "s99"})
        self.assertEqual(sum(asked, []), ids)

    def test_a_timeout_is_a_failed_check(self):
        with mock.patch.object(omp.shutil, "which", return_value="omp"), \
                mock.patch.object(omp.subprocess, "run", side_effect=omp.subprocess.TimeoutExpired("omp", 20)):
            self.assertIsNone(omp.live_session_ids(["a"]))

    def test_an_id_that_could_not_be_probed_counts_as_in_use(self):
        self.assertEqual(self.check(stdout='{"held": [], "unknown": ["a"]}'), {"a"})

    def test_a_failed_check_is_none_and_never_an_empty_set(self):
        self.assertIsNone(self.check(which=None))
        self.assertIsNone(self.check(returncode=1))
        self.assertIsNone(self.check(stdout="not json"))
        self.assertIsNone(self.check(stdout='{"held": "b"}'))


class ImportTest(Base):
    def test_the_stub_holds_metadata_and_no_conversation(self):
        self.assertEqual(self.run_import(), 0)
        path, = self.found()
        self.assertEqual(path.name, "raw-sessie-2026-10-21-omp-01a1feed0000.md")
        text = path.read_text(encoding="utf-8")
        meta = stub.read_frontmatter(path)
        self.assertEqual((meta["source_format"], meta["source_id"]), ("omp", SID))
        self.assertEqual(Path(meta["source_path"]), self.session.resolve())
        self.assertEqual((meta["turns_user"], meta["turns_assistant"]), (2, 1))
        for said in ("archive hook", "copies the file", SECRET):
            self.assertNotIn(said, text)

    def test_the_stub_name_matches_the_glob_the_readers_use(self):
        self.run_import()
        self.assertEqual(sorted(self.stubs.glob(stub.OMP_STUB_GLOB)), self.found())
        self.assertEqual(stub.find_omp_stub(self.vault, SID), self.found()[0])

    def test_a_session_opened_during_the_import_waits(self):
        argv = ["x", "--source-format", "omp", "--source", str(self.store), "--vault", str(self.vault)]
        for second, code in (({SID}, 0), (None, 2)):
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(imp, "live_session_ids", side_effect=[set(), second]):
                self.assertEqual(imp.main(), code)
            self.assertEqual(self.found(), [])

    def test_a_continued_session_keeps_its_stub_and_the_text_in_it(self):
        self.run_import()
        path, = self.found()
        path.write_text(path.read_text(encoding="utf-8") + "my own note\n", encoding="utf-8")
        later = msg("n", None, "user", "A new root.")
        self.write(records() + [{**later, "timestamp": "2026-11-05T09:00:00Z"}])
        self.run_import()
        self.assertEqual(self.found(), [path])
        self.assertIn("my own note", path.read_text(encoding="utf-8"))
        self.assertEqual(stub.read_frontmatter(path)["turns_user"], 1)

    def test_a_write_that_is_cut_off_leaves_the_old_stub(self):
        self.run_import()
        path, = self.found()
        before = path.read_bytes()
        self.write(records() + [msg("n", "d", "user", "More.")])
        other = path.with_suffix(".tmp")   # of an import that runs beside this one
        other.write_text("x", encoding="utf-8")
        with mock.patch.object(imp.os, "replace", side_effect=OSError("cut off")):
            self.run_import()
        self.assertEqual(sorted(p.name for p in self.stubs.glob("*.tmp")), [other.name])
        self.assertEqual((self.found(), path.read_bytes()), ([path], before))

    def test_an_unchanged_session_is_not_read_again(self):
        self.run_import()
        with mock.patch.object(imp, "parse_omp_session") as parse:
            self.run_import()
        parse.assert_not_called()
        self.assertEqual(len(self.found()), 1)

    def test_a_second_import_adds_nothing(self):
        self.run_import()
        self.run_import()
        self.assertEqual(len(self.found()), 1)

    def test_subagent_and_advisor_files_are_not_sessions(self):
        nested = self.session.parent / "s"
        nested.mkdir()
        self.write(records("sub-1"), nested / "agent.jsonl")
        self.write(records("adv-1"), nested / "__advisor.jsonl")
        self.run_import()
        self.assertEqual(len(self.found()), 1)

    def test_a_file_that_changes_while_it_is_read_waits(self):
        real = imp.parse_omp_session

        def grow(path):
            meta = real(path)
            self.write(records() + [msg("e", "d", "assistant", "More.")])
            return meta
        with mock.patch.object(imp, "parse_omp_session", grow):
            self.run_import()
        self.assertEqual(self.found(), [])

    def test_of_two_files_with_one_id_the_newest_counts(self):
        other = self.store / "other" / "s.jsonl"
        other.parent.mkdir()
        self.write(records()[:3], other)
        os.utime(other, (1, 1))
        self.run_import()
        self.assertEqual(Path(stub.read_frontmatter(self.found()[0])["source_path"]), self.session.resolve())

    def test_a_moved_session_stays_pending(self):
        self.run_import()
        new = self.store / "other" / "s.jsonl"
        new.parent.mkdir()
        self.session.rename(new)
        self.assertEqual(self.pending(), [])
        self.run_import()
        self.assertEqual(len(self.found()), 1)
        self.assertEqual(len(self.pending()), 1)

    def test_a_live_session_waits(self):
        self.assertEqual(self.run_import(live={SID}), 0)
        self.assertEqual(self.found(), [])

    def test_a_failed_lease_check_writes_nothing_and_fails(self):
        self.assertEqual(self.run_import(live=None), 2)
        self.assertEqual(self.found(), [])

    def test_dry_run_writes_nothing(self):
        self.assertEqual(self.run_import(frozenset(), "--dry-run"), 0)
        self.assertFalse(self.vault.exists())


class PendingTest(Base):
    def setUp(self):
        super().setUp()
        self.run_import()

    def test_a_version_is_pending_until_marked_and_again_after_a_change(self):
        key, = self.pending()
        self.assertTrue(omp.version_matches(self.session, key))
        notify.mark(self.vault, [key])
        self.assertEqual(self.pending(), [])
        self.write(records() + [msg("e", "d", "assistant", "More.")])
        self.assertNotIn(key, self.pending())
        self.assertEqual(len(self.pending()), 1)

    def test_a_live_session_is_not_pending(self):
        self.assertEqual(self.pending(live={SID}), [])

    def test_a_failed_lease_check_offers_nothing_and_marks_nothing(self):
        with self.assertRaises(notify.LeaseCheckFailed):
            self.pending(live=None)
        self.assertEqual(len(self.pending()), 1)

    def test_the_archive_queue_and_the_notice_leave_omp_out(self):
        self.assertEqual(notify.pending(self.vault), [])

    def test_a_failed_check_still_lists_the_archive(self):
        tdir = self.vault / "01-raw" / "transcripts"
        tdir.mkdir(parents=True)
        (tdir / "2026-01-01-p-aaaa1111.jsonl").write_text("{}\n", encoding="utf-8")
        for there, code in ((True, 3), (False, 0)):
            out = io.StringIO()
            with mock.patch.object(omp, "live_session_ids", return_value=None), \
                    mock.patch.object(omp, "omp_available", return_value=there), \
                    mock.patch.object(notify, "vault_root", return_value=self.vault), \
                    mock.patch.object(sys, "argv", ["x", "--list-pending", "--with-omp"]), \
                    mock.patch.object(sys, "stdin", io.StringIO()), contextlib.redirect_stdout(out):
                self.assertEqual(notify.main(), code)
            self.assertEqual(out.getvalue().split(), ["2026-01-01-p-aaaa1111"])

    def test_the_joint_queue_is_ordered_by_day(self):
        tdir = self.vault / "01-raw" / "transcripts"
        tdir.mkdir(parents=True)
        for day in ("2026-01-01", "2026-12-01"):
            (tdir / f"{day}-p-aaaa1111.jsonl").write_text("{}\n", encoding="utf-8")
        os.utime(self.session, (1782000000, 1782000000))   # June 2026
        with mock.patch.object(omp, "live_session_ids", return_value=set()), \
                mock.patch.object(omp, "omp_available", return_value=True):
            queue = notify.pending_with_omp(self.vault)
        self.assertEqual([q[:4] for q in queue], ["2026", "omp:", "2026"])

    def test_a_distilled_history_starts_no_lease_check(self):
        notify.mark(self.vault, self.pending())
        self.pending()
        self.lease.assert_not_called()

    def test_stubs_of_other_clients_are_not_opened(self):
        for i in range(5):
            (self.stubs / f"raw-sessie-2026-10-21-topic-{i}.md").write_text("---\nsource: x\n---\n", encoding="utf-8")
        with mock.patch.object(stub, "read_frontmatter", wraps=stub.read_frontmatter) as read:
            self.pending()
        self.assertEqual(read.call_count, 1)


class DistilTest(Base):
    def setUp(self):
        super().setUp()
        self.run_import()
        self.key, = self.pending()

    def text(self, *live):
        runner = lambda vault, script, src, timeout: (0, _transcript.strip_to_text(src))
        with mock.patch.object(omp, "live_session_ids", side_effect=list(live)), \
                mock.patch.object(wiki, "run_py", side_effect=runner):
            return wiki.strip_text(self.vault, self.key)

    def test_a_closed_version_is_read(self):
        self.assertIn("It copies the file.", self.text(set(), set()))
        self.assertEqual(wiki.find_stub(self.vault, self.key), self.found()[0].stem)

    def test_live_reopened_or_unknown_is_not_read(self):
        self.assertIsNone(self.text({SID}))
        self.assertIsNone(self.text(None))
        self.assertIsNone(self.text(set(), {SID}))

    def test_naming_a_session_is_not_enough_to_send_it(self):
        with mock.patch.object(wiki, "distill") as distill, contextlib.redirect_stderr(io.StringIO()), \
                contextlib.redirect_stdout(io.StringIO()):
            distill.return_value = {"new": 0, "updated": 0, "marked": [], "reverted": []}
            with self.assertRaises(SystemExit):
                wiki.main(["--stems", self.key])
            distill.assert_not_called()
            self.assertEqual(wiki.main(["--stems", self.key, "--with-omp"]), 0)

    def test_an_unchecked_omp_queue_is_not_a_success(self):
        nothing = {"new": 0, "updated": 0, "marked": [], "reverted": []}
        with mock.patch.object(wiki, "distill", return_value=nothing) as distill, \
                mock.patch.object(wiki, "run_py", return_value=(3, "2026-01-01-p-aaaa1111\n")), \
                contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(wiki.main(["--pending", "--with-omp"]), 3)
        self.assertEqual(distill.call_args[0][1], ["2026-01-01-p-aaaa1111"])

    def test_a_changed_file_stays_pending(self):
        self.write(records()[:3])
        self.assertIsNone(self.text(set(), set()))
        with mock.patch.object(omp, "live_session_ids", return_value=set()):
            res = wiki.process_stem(self.vault, self.key, "2026-10-21", None, lambda m: None, None, None)
        self.assertFalse(res["ok"])

    def test_the_summary_is_not_written_into_the_stub(self):
        path, = self.found()
        before = path.read_bytes()
        wiki.enrich_stub(self.vault, {"prov": path.stem, "summary": "what was said", "new": ["x"], "updated": []})
        self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
