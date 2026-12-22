"""scripts/nightly-dream.py: the order of the phases, the local-first rule with a cloud pass for what is left,
the time windows, the lock and the closed stdin. No model, no network: the script runner, the clock and the pending
counters are injected."""
from __future__ import annotations

import datetime as dt
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))


def _load():
    spec = importlib.util.spec_from_file_location("nightly_dream", str(SCRIPTS_DIR / "nightly-dream.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


N = _load()
T0 = dt.datetime(2026, 12, 1, 1, 0, 0)


def args(**kw):
    base = dict(deadline_dt=T0 + dt.timedelta(hours=4), wiki_minutes=90, cloud_minutes=20, local_model=None, cloud_provider="openrouter",
                cloud_model="m/x", cloud_key_env=None, cloud_omp=False, sweep_max=20, max_articles=30, skip=[], notify_cmd=None)
    base.update(kw)
    return SimpleNamespace(**base)


class Fake:
    """A scripted runner: every call is recorded; `effects` lets a call change the pending counters."""
    def __init__(self, sweep_pending=5, distill_pending=4, local_sweep_clears=True, local_wiki_clears=True):
        self.calls = []
        self.sweep_pending, self.distill_pending = sweep_pending, distill_pending
        self.local_sweep_clears, self.local_wiki_clears = local_sweep_clears, local_wiki_clears
        self.now = T0
        self.here = True

    def runner(self, vault, script, a, env, timeout):
        local = env.get("KB_LLM_PROVIDERS") == "ollama"
        self.calls.append((script, tuple(a), dict(env), timeout))
        if script == "memory-sweep.py" and "--maintenance-only" not in a:
            if (local and self.local_sweep_clears) or not local:
                self.sweep_pending = 0
        if script == "wiki-distill.py":
            if (local and self.local_wiki_clears) or not local:
                self.distill_pending = 0
        return 0, "ok"

    def run(self, ns, now=None):
        return N.run_night(Path("."), ns, runner=self.runner, now=lambda: now or self.now,
                           pending_sweep=lambda v: self.sweep_pending, pending_distill=lambda v: self.distill_pending,
                           local_here=lambda: self.here, say=lambda m: None)

    def scripts(self):
        return [c[0] + (" --maintenance-only" if "--maintenance-only" in c[1] else "") for c in self.calls]


class NightTest(unittest.TestCase):
    def setUp(self):
        os.environ["OPENROUTER_API_KEY"] = "test-key"
        self.addCleanup(lambda: os.environ.pop("OPENROUTER_API_KEY", None))
        # The developer's own OMP store must not add a call to these runs.
        store = tempfile.TemporaryDirectory()
        self.addCleanup(store.cleanup)
        self.omp_store = Path(store.name) / "sessions"
        patcher = mock.patch.object(N, "omp_sessions_dir", return_value=self.omp_store)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(N, "omp_available", return_value=True)
        self.has_omp = patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_store_without_omp_is_a_note_and_not_a_failure(self):
        self.omp_store.mkdir()
        self.has_omp.return_value = False
        f = Fake()
        rep = f.run(args())
        self.assertEqual(f.scripts().count("import-cc-history.py"), 1)
        self.assertEqual(rep["status"], "done")
        self.assertTrue(any("omp is not on the PATH" in n for n in rep["notes"]))

    def test_an_omp_store_gets_its_own_import(self):
        self.omp_store.mkdir()
        f = Fake()
        rep = f.run(args())
        self.assertEqual([c[1] for c in f.calls if c[0] == "import-cc-history.py"][1], ("--source-format", "omp"))
        self.assertEqual((rep["phases"]["import_omp"], rep["status"]), ("rc=0", "done"))

    def test_the_cloud_pass_reads_omp_sessions_only_when_asked(self):
        for wanted in (False, True):
            f = Fake(local_wiki_clears=False)
            f.run(args(cloud_omp=wanted))
            local, cloud = [c[1] for c in f.calls if c[0] == "wiki-distill.py"]
            self.assertIn("--with-omp", local)
            self.assertEqual("--with-omp" in cloud, wanted)

    def test_a_model_elsewhere_gets_no_omp_session_unasked(self):
        for here, kw, wanted in ((False, {}, False), (False, {"cloud_omp": True}, True),
                                 (True, {"local_model": "m:120b-cloud"}, False)):
            f = Fake()
            f.here = here
            rep = f.run(args(**kw))
            local = [c[1] for c in f.calls if c[0] == "wiki-distill.py"][0]
            self.assertEqual(("--with-omp" in local, any("left out" in n for n in rep["notes"])), (wanted, not wanted))

    def test_ollama_is_here_reads_the_real_configuration(self):
        for env, here in (({"KB_LLM_ENDPOINT": "http://localhost:11434", "KB_LLM_MODEL": "m"}, True),
                          ({"KB_LLM_ENDPOINT": "http://192.0.2.7:11434", "KB_LLM_MODEL": "m"}, False),
                          ({"KB_LLM_ENDPOINT": "http://localhost:11434", "KB_LLM_MODEL": "m:cloud"}, False)):
            with mock.patch.dict(os.environ, {"KB_EMBED_PROVIDER": "ollama", "KB_EMBED_ENDPOINT": "http://localhost:11434", **env}):
                self.assertEqual(N.ollama_is_here(), here)
                os.environ["KB_EMBED_PROVIDER"] = "voyage"
                self.assertFalse(N.ollama_is_here())

    def test_a_proxy_does_not_get_the_local_requests(self):
        f = Fake()
        f.run(args())
        env = [c[2] for c in f.calls if c[0] == "wiki-distill.py"][0]
        name = "NO_PROXY" if os.name == "nt" else "no_proxy"
        with mock.patch.dict(os.environ, {"http_proxy": "http://192.0.2.1:3128", name: env[name]}):
            self.assertTrue(urllib.request.proxy_bypass("localhost"))
            self.assertTrue(urllib.request.proxy_bypass("127.0.0.1"))

    def test_a_queue_that_could_not_be_listed_makes_the_night_partial(self):
        f = Fake(distill_pending=-1, local_wiki_clears=False)
        self.assertEqual(f.run(args(cloud_provider=None))["status"], "partial")

    def test_a_warning_is_not_counted_as_a_transcript(self):
        done = subprocess.CompletedProcess([], 0, stdout="", stderr="[distill-notify] OMP source is gone")
        with mock.patch.object(N.subprocess, "run", return_value=done):
            self.assertEqual(N.count_pending_distill(Path(".")), 0)

    def test_a_failed_omp_import_makes_the_night_partial(self):
        self.omp_store.mkdir()
        f = Fake()
        inner = f.runner
        f.runner = lambda v, s, a, e, t: (2, "") if a == ["--source-format", "omp"] else inner(v, s, a, e, t)
        self.assertEqual(f.run(args())["status"], "partial")

    def test_order_and_maintenance_once(self):
        f = Fake()
        rep = f.run(args())
        self.assertEqual(f.scripts(), ["import-cc-history.py", "memory-sweep.py", "memory-sweep.py --maintenance-only", "wiki-distill.py"])
        self.assertEqual(rep["status"], "done")

    def test_the_first_pass_is_local_and_skips_maintenance_per_call(self):
        f = Fake()
        f.run(args())
        sweep = [c for c in f.calls if c[0] == "memory-sweep.py" and "--maintenance-only" not in c[1]][0]
        self.assertEqual(sweep[2]["KB_LLM_PROVIDERS"], "ollama")
        self.assertEqual(sweep[2]["KB_SWEEP_SKIP_MAINTENANCE"], "1")

    def test_cloud_pass_only_for_what_the_local_pass_left(self):
        f = Fake(local_sweep_clears=False, local_wiki_clears=False)
        rep = f.run(args())
        sweeps = [c for c in f.calls if c[0] == "memory-sweep.py" and "--maintenance-only" not in c[1]]
        self.assertEqual([c[2]["KB_LLM_PROVIDERS"] for c in sweeps], ["ollama", "openrouter"])
        wikis = [c for c in f.calls if c[0] == "wiki-distill.py"]
        self.assertEqual([c[2]["KB_LLM_PROVIDERS"] for c in wikis], ["ollama", "openrouter"])
        self.assertEqual(wikis[1][2]["KB_LLM_ENDPOINT"], "https://openrouter.ai/api/v1")
        self.assertEqual(rep["status"], "done")

    def test_no_cloud_pass_when_the_local_pass_finished(self):
        f = Fake()
        f.run(args())
        self.assertTrue(all(c[2].get("KB_LLM_PROVIDERS") != "openrouter" for c in f.calls))

    def test_no_cloud_configured_runs_local_to_the_end_of_the_window_and_reports_partial(self):
        f = Fake(local_sweep_clears=False, local_wiki_clears=False)
        rep = f.run(args(cloud_provider=None))
        self.assertTrue(all(c[2].get("KB_LLM_PROVIDERS", "ollama") == "ollama" for c in f.calls))
        self.assertEqual(rep["status"], "partial")
        wiki = [c for c in f.calls if c[0] == "wiki-distill.py"][0]
        minutes = float(wiki[1][wiki[1].index("--minutes") + 1])
        self.assertAlmostEqual(minutes, 4 * 60, delta=1)           # the whole window: no cloud tail reserved

    def test_cloud_tail_is_reserved_when_a_cloud_is_configured(self):
        f = Fake()
        f.run(args())
        wiki = [c for c in f.calls if c[0] == "wiki-distill.py"][0]
        minutes = float(wiki[1][wiki[1].index("--minutes") + 1])
        self.assertAlmostEqual(minutes, 4 * 60 - 20, delta=1)

    def test_a_missing_key_means_no_cloud_pass_and_a_note(self):
        os.environ.pop("OPENROUTER_API_KEY")
        f = Fake(local_sweep_clears=False, local_wiki_clears=False)
        rep = f.run(args())
        self.assertTrue(all(c[2].get("KB_LLM_PROVIDERS") != "openrouter" for c in f.calls))
        self.assertTrue(any("key variable is empty" in n for n in rep["notes"]))

    def test_nothing_pending_starts_no_sweep_and_no_maintenance(self):
        f = Fake(sweep_pending=0, distill_pending=0)
        f.run(args())
        self.assertEqual(f.scripts(), ["import-cc-history.py"])

    def test_nothing_starts_after_the_deadline(self):
        f = Fake()
        f.run(args(), now=T0 + dt.timedelta(hours=5))
        self.assertEqual(f.calls, [])

    def test_skip_phases(self):
        f = Fake()
        f.run(args(skip=["import", "wiki"]))
        self.assertEqual(f.scripts(), ["memory-sweep.py", "memory-sweep.py --maintenance-only"])


class LockAndStdinTest(unittest.TestCase):
    def test_lock_blocks_a_live_pid_and_replaces_a_stale_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "l.lock"
            self.assertTrue(N.take_lock(lock))
            self.assertFalse(N.take_lock(lock))                     # our own pid is alive
            lock.write_text("999999", encoding="utf-8")             # a pid that does not exist
            self.assertTrue(N.take_lock(lock))

    def test_run_script_does_not_hang_on_a_script_that_reads_stdin(self):
        with tempfile.TemporaryDirectory() as tmp:
            v = Path(tmp) / "v"
            (v / ".claude" / "scripts").mkdir(parents=True)
            (v / ".claude" / "scripts" / "distill-notify.py").write_text("import sys\nsys.stdin.read()\nprint('marked')\n", encoding="utf-8")
            driver = Path(tmp) / "driver.py"
            driver.write_text(
                "import sys, subprocess, importlib.util\nsubprocess.CREATE_NO_WINDOW = 0\n"
                "spec = importlib.util.spec_from_file_location('nd', %r)\nm = importlib.util.module_from_spec(spec)\n"
                "sys.path.insert(0, %r)\nspec.loader.exec_module(m)\nfrom pathlib import Path\n"
                "rc, out = m.run_script(Path(%r), 'distill-notify.py', ['--mark', 'x'], {}, 30)\nprint(rc, out.strip())\n"
                % (str(SCRIPTS_DIR / "nightly-dream.py"), str(SCRIPTS_DIR), str(v)), encoding="utf-8")
            p = subprocess.Popen([sys.executable, str(driver)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)   # stdin stays open
            try:
                p.wait(timeout=20)
                self.assertEqual(p.stdout.read().strip(), "0 marked")
            except subprocess.TimeoutExpired:
                p.kill()
                self.fail("run_script hung on an open stdin")


if __name__ == "__main__":
    unittest.main()
