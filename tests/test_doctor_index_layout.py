"""doctor.sh says which layout the vector table has, and when it is damaged.

The migration to layout 2 (vectors per layer) runs inside the index job, and
that job's output goes nowhere. Without a doctor line a migration that keeps
failing leaves the old layout forever, unseen, and so do vectors that older
code wrote into a layout 2 index without their layer.

Runs the real block of scripts/doctor.sh, cut out between its two section
markers, with stub report functions: the whole doctor takes about 18 s and
starts 54 Python processes, which is not what is under test here. Skips where
bash or a python3 for bash is unavailable.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import _kbindex  # noqa: E402
from _proc import run_bounded  # noqa: E402
from tests import _legacy_index as legacy  # noqa: E402
from tests.test_copilot_doctor import BASH, _posix  # noqa: E402

DIM = 4
START = "# 11c-quinquies."
END = "# 11d."
STUBS = """
report_pass() { printf 'pass|%s|%s\\n' "$1" "$2"; }
report_warn() { printf 'warn|%s|%s\\n' "$1" "$2"; }
report_info() { printf 'info|%s|%s\\n' "$1" "$2"; }
report_fail() { printf 'fail|%s|%s\\n' "$1" "$2"; }
"""


def _block() -> str:
    text = (SCRIPTS_DIR / "doctor.sh").read_text(encoding="utf-8")
    start = text.index(START)
    return text[start:text.index(END, start)]


def _python3_loads_vec0() -> bool:
    if BASH is None:
        return False
    probe = run_bounded(
        [BASH, "-c", "python3 -c 'import importlib.util as u, sys; "
                     "sys.exit(0 if u.find_spec(\"sqlite_vec\") else 1)'"], timeout=60)
    return probe.returncode == 0


@unittest.skipIf(BASH is None, "bash not available")
class DoctorIndexLayoutTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.vec0 = _python3_loads_vec0()

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-doctor-layout-"))
        self.vault = self.tmp / "Kluis"
        scripts = self.vault / ".claude" / "scripts"
        scripts.mkdir(parents=True)
        for name in ("_kbindex.py", "_vaultpath.py"):
            shutil.copy2(SCRIPTS_DIR / name, scripts / name)
        self.db = self.vault / ".claude" / "kb-index.db"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _index(self, layout: int):
        conn = _kbindex.connect(self.db)
        upsert = legacy.make_index(conn, layout, DIM, "ollama:test")
        for n in range(3):
            upsert(conn, path=f"02-wiki/w{n}.md", layer="wiki", status="current",
                   body=f"wiki {n}", vector=[1.0, float(n), 0.5, 0.25], file_hash=f"w{n}")
        for n in range(4):
            upsert(conn, path=f"09-memory/m{n}.md", layer="memory", status="current",
                   body=f"memory {n}", vector=[0.5, 1.0, float(n), 0.25], file_hash=f"m{n}")
        return conn

    def _doctor(self) -> list:
        script = self.tmp / "block.sh"
        script.write_text(
            f'VAULT="{_posix(self.vault)}"\nSCRIPTS_DIR="$VAULT/.claude/scripts"\n'
            + STUBS + _block(), encoding="utf-8", newline="\n")
        env = dict(os.environ)
        env.pop("KENNISBANK_VAULT", None)
        done = run_bounded([BASH, _posix(script)], timeout=120, env=env)
        self.assertEqual(done.returncode, 0, done.output)
        return [line for line in done.output.splitlines() if "|" in line]

    def test_the_block_is_where_the_test_looks_for_it(self):
        block = _block()
        self.assertIn("kb-index layout", block)
        self.assertIn("misfiled_vectors", block)

    def test_no_index_says_nothing(self):
        self.assertEqual(self._doctor(), [])

    def test_a_per_layer_index_passes(self):
        self._index(2).close()
        lines = self._doctor()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("pass|kb-index layout|2 "), lines)

    def test_an_old_index_is_a_warning_that_names_the_remedy(self):
        self._index(1).close()
        lines = self._doctor()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("warn|kb-index layout|1 "), lines)
        self.assertIn("build-kb-index.py", lines[0])

    def test_vectors_outside_their_layer_are_a_warning(self):
        if not self.vec0:
            self.skipTest("the python3 that bash finds has no sqlite-vec")
        conn = self._index(2)
        try:
            for n in range(2):
                legacy.legacy_upsert(
                    conn, path=f"02-wiki/old{n}.md", layer="wiki", status="current",
                    body="written by older code", vector=[1.0, 0.1 * n, 0.0, 0.0],
                    file_hash=f"o{n}")
            self.assertEqual(len(_kbindex.misfiled_vectors(conn)), 2)
        finally:
            conn.close()
        lines = self._doctor()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("warn|kb-index layout|2 vector(en) "), lines)
        self.assertIn("build-kb-index.py", lines[0])
        conn = _kbindex.connect(self.db)
        try:
            self.assertEqual(_kbindex.repair_vec_layers(conn), 2)
        finally:
            conn.close()
        self.assertTrue(self._doctor()[0].startswith("pass|kb-index layout|2 "))

    def test_a_kbindex_from_before_the_layouts_is_information_not_a_crash(self):
        self._index(2).close()
        deployed = self.vault / ".claude" / "scripts" / "_kbindex.py"
        deployed.write_text("# an older _kbindex: no vec_layout\n", encoding="utf-8")
        lines = self._doctor()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("info|kb-index layout|"), lines)


if __name__ == "__main__":
    unittest.main()
