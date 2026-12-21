"""Een koud embedding-model moet gemeld worden, niet stil weggeslikt.

De hook faalt bewust open: geen model = geen injectie. Maar zwijgen bij een
misser is erger dan geen kennisbank, want de gebruiker gaat er dan van uit dat
de vault meekeek. Deze tests leggen vast dat een misser zichtbaar wordt, dat de
opwarm-actie alsnog start, en dat de melding nooit de prompt kan breken.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _loader import load_script


class ColdNoticeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-cold-"))
        self._saved = os.environ.get("KENNISBANK_VAULT")
        os.environ["KENNISBANK_VAULT"] = str(self.tmp)
        self.mod = load_script("kb-retrieve.py")

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("KENNISBANK_VAULT", None)
        else:
            os.environ["KENNISBANK_VAULT"] = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_melding_is_zichtbaar(self):
        """suppressOutput=False, anders leest alleen het model de melding."""
        import io
        buf, saved = io.StringIO(), sys.stdout
        sys.stdout = buf
        try:
            self.mod._emit_notice("test-melding")
        finally:
            sys.stdout = saved
        payload = json.loads(buf.getvalue())
        self.assertFalse(payload["suppressOutput"])
        self.assertEqual(payload["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn("test-melding", payload["hookSpecificOutput"]["additionalContext"])

    def test_geslaagde_injectie_blijft_onzichtbaar(self):
        """Een treffer hoort de gebruiker NIET te storen; alleen de misser wel."""
        import io
        buf, saved = io.StringIO(), sys.stdout
        sys.stdout = buf
        try:
            self.mod._emit("gewone context")
        finally:
            sys.stdout = saved
        self.assertTrue(json.loads(buf.getvalue())["suppressOutput"])

    def test_lege_melding_schrijft_niets(self):
        import io
        buf, saved = io.StringIO(), sys.stdout
        sys.stdout = buf
        try:
            self.mod._emit_notice("")
        finally:
            sys.stdout = saved
        self.assertEqual(buf.getvalue(), "")

    def test_tekst_noemt_de_timeout_en_de_vervolgstap(self):
        txt = self.mod._cold_notice(already_warming=False, timeout=2.0)
        self.assertIn("2s", txt)
        self.assertIn("30 seconden", txt)
        # Geen valse belofte van een automatische retry.
        self.assertIn("niet zelf opnieuw proberen", txt)

    def test_tekst_verschilt_als_er_al_een_warmup_loopt(self):
        """Anders zou de hook 'wordt nu geladen' beweren terwijl het sentinel-
        venster van warm_async een tweede start juist onderdrukt."""
        lopend = self.mod._cold_notice(already_warming=True, timeout=2.0)
        nieuw = self.mod._cold_notice(already_warming=False, timeout=2.0)
        self.assertNotEqual(lopend, nieuw)
        self.assertIn("loopt al", lopend)

    def test_warm_detectie_faalt_open(self):
        """Een kapotte emb-module mag geen exception naar de hot path lekken."""
        class Kapot:
            def _warm_marker(self):
                raise RuntimeError("stuk")
        self.assertFalse(self.mod._warm_already_running(Kapot()))

    def test_warm_detectie_verwerpt_lege_of_oude_marker(self):
        marker = self.tmp / "marker"
        marker.write_text("", encoding="utf-8")

        class Emb:
            def _warm_marker(_self):
                return marker
        # An empty legacy marker is not proof that a detached worker is alive.
        self.assertFalse(self.mod._warm_already_running(Emb()))
        os.utime(marker, (0, 0))  # ver in het verleden -> buiten het venster
        self.assertFalse(self.mod._warm_already_running(Emb()))


class ColdModelTest(unittest.TestCase):
    """A cold model is loaded by a detached process, not by the hook's request.

    Ollama ties a load to the client that asked for it and aborts the load when
    that client hangs up. A hook that asks with a 2 s budget therefore undoes
    the load it needs, on every prompt that finds the model cold.
    """

    def setUp(self):
        self.mod = load_script("kb-retrieve.py")
        self.now = 0.0
        self.log = []
        test = self

        class Emb:
            resident = [True]
            warming = True   # does a started warm-up stay alive
            started = False

            def is_resident(self, timeout=0.5):
                test.log.append("resident?")
                seq = self.resident
                return seq.pop(0) if len(seq) > 1 else seq[0]

            def warm_async(self, min_interval=60.0):
                test.log.append("warm")
                self.started = True
                test.interval = min_interval

            def warm_in_progress(self, max_age=60.0):
                return self.started and self.warming

            def embed_query(self, prompt, timeout):
                test.log.append(("embed", round(timeout, 3)))
                return [1.0]
        self.emb = Emb()

    def run_embed(self, timeout=2.0):
        def sleep(s):
            self.now += s
        return self.mod._embed_within_budget(
            self.emb, "a prompt", timeout, clock=lambda: self.now, sleep=sleep)

    def test_a_loaded_model_is_asked_at_once_with_the_whole_budget(self):
        self.assertEqual(self.run_embed(), [1.0])
        self.assertEqual(self.log, ["resident?", ("embed", 2.0)])

    def test_residency_unknown_keeps_the_old_path(self):
        self.emb.resident = [None]
        self.assertEqual(self.run_embed(), [1.0])
        self.assertEqual(self.log, ["resident?", ("embed", 2.0)])

    def test_a_cold_model_is_never_asked_by_the_hook_itself(self):
        self.emb.resident = [False]
        self.assertIsNone(self.run_embed())
        self.assertEqual(self.log[:2], ["resident?", "warm"])
        self.assertEqual([x for x in self.log if x[0] == "embed"], [])
        self.assertLessEqual(self.now, 2.0 + 1e-9)

    def test_a_model_that_loads_inside_the_budget_still_answers(self):
        self.emb.resident = [False, False, False, True]
        self.assertEqual(self.run_embed(), [1.0])
        kind, left = self.log[-1]
        self.assertEqual(kind, "embed")
        self.assertAlmostEqual(left, 2.0 - self.now, places=3)
        self.assertGreater(left, 0)

    def test_without_a_running_warm_up_the_hook_asks_itself(self):
        """The warm-up is rate-limited; waiting for nobody would be a sure miss."""
        self.emb.resident = [False]
        self.emb.warming = False
        self.assertEqual(self.run_embed(), [1.0])
        self.assertEqual(self.log[-1], ("embed", 2.0))

    def test_a_model_lost_right_after_a_warm_up_is_loaded_again(self):
        """The default 60 s limit would leave a model that was just evicted
        without anyone loading it."""
        self.emb.resident = [False]
        self.run_embed()
        self.assertEqual(self.interval, self.mod._REWARM_INTERVAL)
        self.assertLess(self.interval, 60)

    def test_a_warm_up_that_gave_up_is_not_waited_for(self):
        """A model that is not installed: the child fails at once."""
        self.emb.resident = [False]
        alive = [False, True, True, False]
        self.emb.warm_in_progress = lambda max_age=60.0: alive.pop(0) if len(alive) > 1 else alive[0]
        self.assertIsNone(self.run_embed())
        self.assertLess(self.now, 0.5)

    def test_an_embedding_module_without_the_check_keeps_the_old_path(self):
        class Old:
            def embed_query(self, prompt, timeout):
                return [2.0]
        self.emb = Old()
        self.assertEqual(self.run_embed(), [2.0])

    def test_the_time_of_the_check_counts(self):
        def slow(timeout=0.5):
            self.now += 0.3
            return True
        self.emb.is_resident = slow
        self.run_embed()
        self.assertEqual(self.log, [("embed", 1.7)])

    def test_an_exhausted_budget_asks_nothing(self):
        def slow(timeout=0.5):
            self.now += 2.0
        self.emb.is_resident = slow
        self.assertIsNone(self.run_embed())
        self.assertEqual(self.log, [])

    def test_a_failing_check_never_breaks_the_prompt(self):
        def broken(timeout=0.5):
            raise RuntimeError("broken")
        self.emb.is_resident = broken
        self.assertEqual(self.run_embed(), [1.0])


if __name__ == "__main__":
    unittest.main()
