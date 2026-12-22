"""The numpy corpus and the once-per-run maintenance switches of memory-sweep.

Every decision the numpy path takes is compared with the original list path on
the same small vault (KB_CORPUS=0 selects the list path). No model: embed is a
deterministic stub, the judges are stubbed.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import _embeddings as emb  # noqa: E402

DIM = 32
try:
    import numpy  # noqa: F401
    HAVE_NUMPY = True
except Exception:  # numpy is optional for the product; these tests exercise its fast path
    HAVE_NUMPY = False



def _noise(seed_text: str):
    h = hashlib.sha256(seed_text.encode()).digest()
    return [((h[i % 32] / 255.0) - 0.5) for i in range(DIM)]


def _vec(text: str):
    """'topic N mag M' -> unit-ish vector: a per-topic base plus text-specific noise."""
    import re
    t = int(re.search(r"topic (\d+)", text).group(1)) if "topic " in text else 99
    mag = float(re.search(r"mag ([0-9.]+)", text).group(1)) if "mag " in text else 1.0
    base = _noise(f"base{t}")
    n = _noise(text)
    v = [b + mag * x for b, x in zip(base, n)]
    return [x * 3.0 for x in v]  # deliberately not unit length: cosine must normalise


def _load_sweep():
    spec = importlib.util.spec_from_file_location("memory_sweep_corpus", str(SCRIPTS_DIR / "memory-sweep.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class _VaultCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-corpus-"))
        self.vault = self.tmp / "vault"
        (self.vault / "09-memory").mkdir(parents=True)
        (self.vault / "01-raw" / "transcripts").mkdir(parents=True)
        (self.vault / ".claude").mkdir(parents=True)
        self._env = {k: os.environ.get(k) for k in ("KENNISBANK_VAULT", "KB_CORPUS", "KB_SWEEP_SKIP_MAINTENANCE")}
        os.environ["KENNISBANK_VAULT"] = str(self.vault)
        os.environ.pop("KB_CORPUS", None)
        os.environ.pop("KB_SWEEP_SKIP_MAINTENANCE", None)
        self._orig_embed = emb.embed
        self.embed_calls = []
        emb.embed = lambda text, timeout=30.0, kind="": (self.embed_calls.append(text) or _vec(text))
        import _corpus
        _corpus.reset()
        self.corpus_mod = _corpus

    def tearDown(self):
        import shutil
        emb.embed = self._orig_embed
        self.corpus_mod.reset()
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def mem(self, name, body, status="current", valid_from="2026-01-01", valid_until="", volatility="state"):
        p = self.vault / "09-memory" / f"{name}.md"
        vu = f"valid_until: {valid_until}\n" if valid_until else ""
        p.write_text(f"---\ntitle: {name}\ntype: memory\nstatus: {status}\nvolatility: {volatility}\n"
                     f"created: {valid_from}\nvalid_from: {valid_from}\n{vu}---\n\n{body}\n", encoding="utf-8")
        return p

    def populate(self, n=48):
        import random
        rnd = random.Random(5)
        for i in range(n):
            status = rnd.choice(["current"] * 5 + ["unverified"] * 2 + ["superseded", "retracted"])
            vu = "2026-02-01" if status == "superseded" else ""
            self.mem(f"m{i:02d}", f"topic {rnd.randrange(6)} mag {rnd.choice([0.05, 0.2, 0.5, 1.0, 2.0])} n{i}",
                     status=status, valid_from=rnd.choice(["2026-01-01", "2026-01-20", "2026-03-01"]),
                     valid_until=vu, volatility=rnd.choice(["state", "event"]))


@unittest.skipUnless(HAVE_NUMPY, "numpy is not installed: the numpy corpus path is not exercised")
class DecisionEquivalenceTest(_VaultCase):
    def _candidates(self):
        import random
        rnd = random.Random(11)
        out = []
        for i in range(60):
            text = f"topic {rnd.randrange(6)} mag {rnd.choice([0.05, 0.2, 0.5, 1.0])} cand{i}"
            out.append((text, _vec(text), rnd.choice(["2026-01-01", "2026-02-15", "2026-06-01"])))
        return out

    def test_dup_skip_and_reconcile_neighbours_match_the_list_path(self):
        import _maintenance as mnt
        import _reconcile
        self.populate()
        sweep = _load_sweep()
        os.environ["KB_CORPUS"] = "0"
        existing = sweep._dedup_items()
        pool = mnt.current_items(statuses=("current", "unverified"))
        old = []
        for text, vec, vf in self._candidates():
            old.append((sweep._dup_skip(vec, vf, existing),
                        [it["path"] for it in _reconcile.similar_existing(vec, pool)],
                        _reconcile.reconcile(text, vf, vec, pool, judge_fn=lambda a, b: "SUPERSEDE",
                                             new_volatility="state")["supersedes"]))
        os.environ.pop("KB_CORPUS")
        corpus = self.corpus_mod.shared()
        self.assertIsNotNone(corpus)
        view = self.corpus_mod.PoolView(corpus)
        new = []
        for text, vec, vf in self._candidates():
            new.append((sweep._dup_skip(vec, vf, corpus),
                        [it["path"] for it in _reconcile.similar_existing(vec, view)],
                        _reconcile.reconcile(text, vf, vec, view, judge_fn=lambda a, b: "SUPERSEDE",
                                             new_volatility="state")["supersedes"]))
        self.assertEqual([o[0] for o in old], [n[0] for n in new])
        self.assertEqual([o[1] for o in old], [n[1] for n in new])
        self.assertEqual([[i["path"] for i in o[2]] for o in old], [[i["path"] for i in n[2]] for n in new])
        # the stub vaults must actually exercise both outcomes, or the equality proves nothing
        self.assertTrue(any(o[0] for o in old) and not all(o[0] for o in old))
        self.assertTrue(any(o[1] for o in old))

    def test_neighbour_map_matches_the_brute_force_path(self):
        import _maintenance as mnt
        self.populate(60)
        os.environ["KB_CORPUS"] = "0"
        items = mnt.current_items(statuses=("current", "unverified"))
        brute = mnt.neighbour_map(items, 0.75)
        os.environ.pop("KB_CORPUS")
        fast = mnt.neighbour_map(mnt.current_items(statuses=("current", "unverified")), 0.75)
        self.assertEqual(set(brute), set(fast))
        npairs = 0
        for p in brute:
            b = {o: c for o, c in brute[p]}
            f = {o: c for o, c in fast[p]}
            self.assertEqual(set(b), set(f), p)
            for o in b:
                self.assertAlmostEqual(b[o], f[o], delta=1e-5)
            npairs += len(b)
        self.assertGreater(npairs, 10)


@unittest.skipUnless(HAVE_NUMPY, "numpy is not installed: the numpy corpus path is not exercised")
class CorpusBehaviourTest(_VaultCase):
    def test_a_memory_written_in_the_run_is_seen_by_the_next_candidate(self):
        self.populate(10)
        c = self.corpus_mod.shared()
        text = "topic 3 mag 0.05 brand-new"
        vec = _vec(text)
        self.assertFalse(c.dup_skip([-x for x in vec], "2026-01-01"))
        c.add(str(self.vault / "09-memory" / "new.md"), "new", "current", "2026-04-01", "2026-04-01",
              "state", text, vec)
        self.assertTrue(c.dup_skip(vec, "2026-04-01"))
        self.assertIn(str(self.vault / "09-memory" / "new.md"),
                      [it["path"] for it in c.similar(vec, 0.9, 3)])
        c.drop_from_pool(str(self.vault / "09-memory" / "new.md"))
        self.assertNotIn(str(self.vault / "09-memory" / "new.md"),
                         [it["path"] for it in c.similar(vec, 0.9, 3)])
        self.assertTrue(c.dup_skip(vec, "2026-04-01"))  # the dedup view keeps it, as before

    def test_empty_vault_is_not_an_error(self):
        c = self.corpus_mod.shared()
        self.assertIsNotNone(c)
        self.assertFalse(c.dup_skip([1.0, 0.0], "2026-01-01"))
        self.assertEqual(len(self.corpus_mod.PoolView(c)), 0)
        self.assertEqual(c.body_keys(), set())
        self.assertEqual(c.items(), [])

    def test_switch_off_returns_none(self):
        os.environ["KB_CORPUS"] = "0"
        self.assertIsNone(self.corpus_mod.shared())

    def test_sync_sees_a_status_changed_on_disk_and_a_new_file(self):
        p = self.mem("a", "topic 1 mag 0.1 a")
        c = self.corpus_mod.shared()
        self.assertEqual([it["path"] for it in c.items(("current",))], [str(p)])
        import time
        time.sleep(0.02)
        self.mem("a", "topic 1 mag 0.1 a", status="superseded", valid_until="2026-02-02")
        self.mem("b", "topic 2 mag 0.1 b")
        self.assertEqual(c.sync(), 2)
        self.assertEqual([Path(it["path"]).stem for it in c.items(("current",))], ["b"])
        (self.vault / "09-memory" / "b.md").unlink()
        c.sync()
        self.assertEqual(c.items(("current",)), [])

    def test_sidecar_serves_vectors_to_the_next_process_without_embedding(self):
        self.populate(12)
        c1 = self.corpus_mod.shared()
        first = len(self.embed_calls)
        self.assertGreaterEqual(first, 12)
        self.assertTrue((self.vault / ".claude" / self.corpus_mod.SIDECAR).exists())
        self.corpus_mod.reset()
        self.embed_calls.clear()
        c2 = self.corpus_mod.shared()
        self.assertEqual(self.embed_calls, [])
        self.assertEqual(c2.stats["from_sidecar"], c2.n)
        self.assertEqual(c1.path, c2.path)

    def test_edited_memory_does_not_reuse_a_stale_sidecar_vector(self):
        p = self.mem("a", "topic 1 mag 0.1 first")
        self.corpus_mod.shared()
        self.corpus_mod.reset()
        self.mem("a", "topic 2 mag 0.1 second")
        self.embed_calls.clear()
        c = self.corpus_mod.shared()
        self.assertEqual(len(self.embed_calls), 1)


class RunSplitTest(_VaultCase):
    def setUp(self):
        super().setUp()
        import _extract, _judge, _llm
        import _sweepstate as ss
        self._saved = (_extract.extract_candidates, _judge.judge, _llm.generate)
        _llm.generate = lambda *a, **k: "ok"
        _extract.extract_candidates = lambda text, max_n=8: [{"title": "Bug X", "body": "topic 4 mag 0.3 opgelost"}]
        _judge.judge = lambda cand, context="": {"verdict": "current", "reason": "ok"}
        import _groundcheck
        self._verify = _groundcheck.verify_pass
        _groundcheck.verify_pass = lambda *a, **k: 0
        (self.vault / "01-raw" / "transcripts" / "s1.jsonl").write_text(
            json.dumps({"type": "user", "message": {"role": "user", "content": "Bug X opgelost"}}), encoding="utf-8")
        self.sweep = _load_sweep()
        self.passes = []
        import _maintenance as mnt
        self._mnt = mnt
        self._orig_passes = (mnt.exact_duplicate_pass, mnt.supersede_pass, mnt.recheck_pass, mnt.cluster_promote_pass)
        mnt.exact_duplicate_pass = lambda *a, **k: self.passes.append("exact") or 0
        mnt.supersede_pass = lambda *a, **k: self.passes.append("supersede") or 0
        mnt.recheck_pass = lambda *a, **k: self.passes.append("recheck") or 0
        mnt.cluster_promote_pass = lambda *a, **k: self.passes.append("cluster") or 0
        self._ss = ss

    def tearDown(self):
        import _extract, _judge, _llm, _groundcheck
        _extract.extract_candidates, _judge.judge, _llm.generate = self._saved
        _groundcheck.verify_pass = self._verify
        (self._mnt.exact_duplicate_pass, self._mnt.supersede_pass,
         self._mnt.recheck_pass, self._mnt.cluster_promote_pass) = self._orig_passes
        super().tearDown()

    def _hb(self):
        return json.loads((self.vault / ".claude" / "memory-sweep-status.json").read_text(encoding="utf-8"))

    def test_default_run_does_candidates_and_passes(self):
        s = self.sweep.run_sweep()
        self.assertEqual(s["processed"], 1)
        self.assertEqual(s["written"], 1)
        self.assertEqual(self.passes, ["exact", "supersede", "recheck", "cluster"])

    def test_skip_switch_processes_candidates_only_and_finishes_the_heartbeat(self):
        (self.vault / ".claude" / "memory-sweep-status.json").write_text(
            json.dumps({"rot": 7, "rot_hours": 48, "rot_waiting": 5, "rot_undecided": 2}), encoding="utf-8")
        os.environ["KB_SWEEP_SKIP_MAINTENANCE"] = "1"
        s = self.sweep.run_sweep()
        self.assertEqual(s["written"], 1)
        self.assertEqual(self.passes, [])
        hb = self._hb()
        self.assertFalse(hb["running"])            # the dream watchdog reads the end of the call here
        self.assertEqual(hb["processed"], 1)
        self.assertEqual(hb["rot"], 7)             # no corpus scan; previous rot values carried over
        self.assertEqual(self._ss.pending(), [])   # the watermark moved

    def test_maintenance_only_runs_the_passes_and_no_transcripts(self):
        s = self.sweep.run_sweep(maintenance_only=True)
        self.assertEqual(s["processed"], 0)
        self.assertEqual(self.passes, ["exact", "supersede", "recheck", "cluster"])
        self.assertEqual(len(self._ss.pending()), 1)  # transcript untouched, watermark unchanged
        self.assertFalse(self._hb()["running"])
        self.assertEqual(list((self.vault / "09-memory").glob("*.md")), [])

    def test_maintenance_only_does_not_load_the_corpus_for_candidates(self):
        self.sweep._shared_corpus = lambda: self.fail("corpus loaded without transcripts")
        self.sweep.run_sweep(maintenance_only=True)

    def test_maintenance_that_did_not_finish_has_its_own_status(self):
        with mock.patch.object(self.sweep, "_model_reachable", return_value=False):
            self.assertEqual(self.sweep.main(["--maintenance-only"]), 3)
            self.assertEqual(self.sweep.main(["--max", "0"]), 0)   # a hook starts this one
        with mock.patch.object(self.sweep, "_expire_pass", side_effect=ValueError("bad file")):
            self.assertEqual(self.sweep.main(["--maintenance-only"]), 3)

    def test_main_accepts_the_flag(self):
        self.assertEqual(self.sweep.main(["--maintenance-only"]), 0)
        self.assertEqual(self.passes, ["exact", "supersede", "recheck", "cluster"])

    def test_two_transcripts_in_one_process_see_each_others_memories(self):
        import _extract
        (self.vault / "01-raw" / "transcripts" / "s2.jsonl").write_text(
            json.dumps({"type": "user", "message": {"role": "user", "content": "Bug X opgelost"}}), encoding="utf-8")
        s = self.sweep.run_sweep()
        # the same candidate twice: the second is a duplicate of what the first wrote, in memory
        self.assertEqual(s["written"], 1)
        self.assertEqual(s["duplicates"], 1)


if __name__ == "__main__":
    unittest.main()


class JudgeVerdictCacheTest(_VaultCase):
    def _items(self, a_body="topic 1 mag 0.1 alpha", b_body="topic 1 mag 0.1 beta"):
        def it(name, body, vf):
            return {"path": str(self.vault / "09-memory" / f"{name}.md"), "title": name, "status": "current",
                    "created": vf, "valid_from": vf, "volatility": "state", "body": body, "vec": _vec(body)}
        return [it("old", a_body, "2026-01-01"), it("new", b_body, "2026-02-01")]

    def setUp(self):
        super().setUp()
        import _maintenance as mnt
        import _llm
        self.mnt = mnt
        self._gen = _llm.generate
        self.asked = []

        def gen(prompt, system=None, **k):
            self.asked.append(prompt)
            return '{"supersede": false, "reason": "x"}'
        _llm.generate = gen
        self.llm = _llm

    def tearDown(self):
        self.llm.generate = self._gen
        super().tearDown()

    def _run(self, items):
        nm = self.mnt.neighbour_map(items, 0.0)
        return self.mnt.supersede_pass(threshold=0.0, items=items, neighbours=nm)

    def test_a_no_is_remembered_for_the_same_texts(self):
        self._run(self._items())
        self.assertEqual(len(self.asked), 1)
        self._run(self._items())
        self.assertEqual(len(self.asked), 1)
        self.assertTrue((self.vault / ".claude" / self.mnt.VERDICT_FILE).exists())

    def test_an_edited_memory_is_judged_again(self):
        self._run(self._items())
        self._run(self._items(b_body="topic 1 mag 0.1 beta, edited"))
        self.assertEqual(len(self.asked), 2)

    def test_a_new_prompt_version_is_judged_again(self):
        self._run(self._items())
        self.mnt.SUPERSEDE_PROMPT_VERSION += 1
        try:
            self._run(self._items())
        finally:
            self.mnt.SUPERSEDE_PROMPT_VERSION -= 1
        self.assertEqual(len(self.asked), 2)

    def test_a_dead_model_is_not_remembered(self):
        self.llm.generate = lambda *a, **k: None
        self._run(self._items())
        self.llm.generate = lambda p, system=None, **k: self.asked.append(p) or '{"supersede": false}'
        self._run(self._items())
        self.assertEqual(len(self.asked), 1)

    def test_a_yes_is_never_cached_and_still_closes(self):
        self.llm.generate = lambda p, system=None, **k: '{"supersede": true}'
        items = self._items()
        for it in items:
            self.mem(Path(it["path"]).stem, it["body"], valid_from=it["valid_from"])
        self.assertEqual(self._run(items), 1)
        self.assertFalse((self.vault / ".claude" / self.mnt.VERDICT_FILE).exists())

    def test_switch_off_and_injected_judge_are_never_cached(self):
        os.environ["KB_JUDGE_CACHE"] = "0"
        try:
            self._run(self._items()); self._run(self._items())
        finally:
            os.environ.pop("KB_JUDGE_CACHE")
        self.assertEqual(len(self.asked), 2)
        nm = self.mnt.neighbour_map(self._items(), 0.0)
        self.mnt.supersede_pass(threshold=0.0, items=self._items(), neighbours=nm, judge_fn=lambda a, b: False)
        self.assertFalse((self.vault / ".claude" / self.mnt.VERDICT_FILE).exists())
