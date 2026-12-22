#!/usr/bin/env python3
"""Run the memory sweep back to back until the transcript backlog is empty.

One sweep run stops on its own budget and leaves the rest pending. That is
deliberate, because the sweep shares a GPU with the embedding model that serves
the recall hot path. It also means a backlog only disappears by repeating the
run: nightly-dream.py does one pass per night, this goes on until nothing is
left. Maintenance runs once, after the last sweep.

Stopping: create ``<vault>/.claude/.sweep-stop``. The chain stops AFTER the run
that is busy at that moment. A running sweep is never interrupted, because the
watermark is append-only: a half-processed transcript would be marked swept and
the rest of it lost for good.

Logs one line per run to ``<vault>/.claude/sweep-chain.log``.

Stdlib only. Usage: python3 sweep-chain.py
"""
from __future__ import annotations

import argparse
import os
import re
import statistics
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

#: Sibling modules come from this script's own directory, not from a
#: vault-relative path. Installed the two are the same directory; in a checkout
#: they are not, and a vault-relative import would then load the INSTALLED copy
#: of _sweepstate while running the checkout's chain.
SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from _vaultpath import vault_root  # noqa: E402

#: Well above any backlog seen so far, so the count is never the reason the
#: chain stops. Running out of work or the stop flag are the intended exits.
MAX_RUNS = 40

#: Transcripts offered to one sweep run. The time budget below usually ends a run
#: first; whatever is left is offered to the next one.
MAX_PER_RUN = 40

#: Seconds one run may spend before it stops starting transcripts, unless the
#: caller set KB_SWEEP_TIME_BUDGET. Well below _sweepstate.LEASE_MAX_SEC: a run
#: that outlives its lease stops refreshing it, and a second sweep can start
#: beside it.
RUN_BUDGET_SEC = 3600

#: Exit status when the chain stops by itself while transcripts or maintenance wait.
INCOMPLETE = 3

#: A run that processed nothing while it DID hold the lock points at something
#: structural: the model is gone, capture is off, or one transcript throws the
#: same exception every time. A run that never got the lock does not count here;
#: that case is handled separately as a missed turn.
#:
#: Five rather than three: a run can only reach zero if the transcript itself
#: fails, because the time budget cuts BETWEEN transcripts and the first check
#: falls on elapsed zero, so every run starts its first transcript regardless.
#: The margin is free and stopping too early costs a whole night of nothing.
MAX_EMPTY_RUNS = 5

#: Do not start a new sweep below this. Two sweep wrappers were killed for
#: memory on the development machine at 0.7 GB free, with commit at 65.0 of
#: 67.4 GB. The maintenance pass also loads a corpus snapshot of thousands of
#: files every run. Waiting is the right answer here: the work does not run off.
MIN_FREE_GB = 1.5
MEMORY_WAIT_SEC = 300
MEMORY_MAX_WAIT_SEC = 7200

#: Free memory on a loaded machine is a snapshot, not a state: measured swings
#: of 2.5 to 4.4 GB within four seconds with no sweep running. A gate on a
#: single reading is a coin flip rather than a gate, and the first version of
#: this script blocked at a false 1.7 GB where the median of three read 6.6 GB.
MEMORY_SAMPLES = 3
MEMORY_SAMPLE_GAP_SEC = 1.0

#: How long to wait out a sweep started elsewhere, typically by the
#: session-start hook.
LOCK_MAX_WAIT_SEC = 7200

#: What memory-sweep.py prints when it could not take the lock. Kept as a
#: constant because it couples two scripts across a subprocess boundary:
#: scripts/memory-sweep.py writes this line and tests/test_sweep_chain.py pins
#: that the two still agree, so translating one side fails visibly instead of
#: turning every missed turn into a silent zero-progress run.
SKIP_MARKER = "memory-sweep: overgeslagen, er draait al een sweep"


def stop_flag() -> Path:
    return vault_root() / ".claude" / ".sweep-stop"


def log_path() -> Path:
    return vault_root() / ".claude" / "sweep-chain.log"


def log(line: str) -> None:
    stamp = datetime.now().strftime("%H:%M:%S")
    try:
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{stamp} {line}\n")
    except OSError:
        pass
    print(f"{stamp} {line}", flush=True)


def _sweepstate():
    import _sweepstate
    return _sweepstate


def pending() -> int:
    return len(_sweepstate().pending())


def lock_busy() -> bool:
    ss = _sweepstate()
    lock = ss.lock_path()
    return lock.exists() and not ss.is_free(lock)


def _one_memory_sample() -> "float | None":
    """Free physical memory in GB, or None when it cannot be measured."""
    if os.name != "nt":
        return None
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "(Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory"],
            capture_output=True, text=True, timeout=60)
        return int(out.stdout.strip()) / (1024 * 1024)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def free_gb() -> "float | None":
    """Median of MEMORY_SAMPLES readings, so one outlier cannot decide.

    None means carry on: a chain that stalls because it cannot measure memory
    is worse than one that takes the risk it already took before this gate
    existed.
    """
    samples = []
    for i in range(MEMORY_SAMPLES):
        sample = _one_memory_sample()
        if sample is None:
            return None
        samples.append(sample)
        if i + 1 < MEMORY_SAMPLES:
            time.sleep(MEMORY_SAMPLE_GAP_SEC)
    return statistics.median(samples)


def low_memory() -> bool:
    free = free_gb()
    return free is not None and free < MIN_FREE_GB


def wait_until_false(condition, reason: str, max_sec: float,
                     step: float = 30) -> bool:
    """Wait until condition() is false. False when time ran out or stopped."""
    begin = time.time()
    reported = False
    while condition():
        if stop_flag().exists():
            log(f"stop flag seen while waiting for {reason}")
            return False
        if time.time() - begin > max_sec:
            log(f"waited too long for {reason} ({max_sec}s); chain stops")
            return False
        if not reported:
            log(f"waiting for {reason}")
            reported = True
        time.sleep(step)
    return True


def _memory_sweep(*args: str, **env: str) -> "tuple[int, str]":
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "memory-sweep.py"), *args],
        stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",  # stderr: live progress
        env={**os.environ, "PYTHONIOENCODING": "utf-8", **env})
    lines = (proc.stdout or "").strip().splitlines()
    return proc.returncode, lines[-1] if lines else "no output"


def run_budget() -> int:
    """KB_SWEEP_TIME_BUDGET, kept to at most half the lease so the last transcript
    still fits in it. Without a usable value (0 means no limit there): an hour."""
    try:
        wanted = int(os.environ.get("KB_SWEEP_TIME_BUDGET", ""))
    except ValueError:
        wanted = 0
    return min(wanted, _sweepstate().LEASE_MAX_SEC // 2) if wanted > 0 else RUN_BUDGET_SEC


def run_sweep() -> "tuple[int, str]":
    """Run one sweep without maintenance. Returns its status and last line."""
    return _memory_sweep(
        "--max", str(MAX_PER_RUN), KB_SWEEP_SKIP_MAINTENANCE="1",
        KB_SWEEP_TIME_BUDGET=str(run_budget()))


def run_maintenance() -> "tuple[int, str]":
    """Dedupe, supersede and cluster once, for everything the chain added."""
    return _memory_sweep("--maintenance-only", KB_SWEEP_SKIP_MAINTENANCE="0")


def processed(last: str, fallback: int) -> int:
    """What the sweep says it did. The queue length is no measure for it: sessions
    that end meanwhile make the queue longer."""
    found = re.search(r"memory-sweep: (\d+) transcripts", last)
    return int(found.group(1)) if found else max(fallback, 0)


def unfinished() -> int:
    """Status for a chain that stops with work left: 0 when it was asked to."""
    return 0 if stop_flag().exists() else INCOMPLETE


def main() -> int:
    """Drain the backlog, then run maintenance once if anything was processed."""
    progress = {"processed": 0}
    status = drain(progress)
    if progress["processed"] == 0:
        return status
    if (stop_flag().exists()
            or not wait_until_false(lock_busy, "the running sweep", max_sec=LOCK_MAX_WAIT_SEC)
            or not wait_until_false(low_memory, f"memory (>{MIN_FREE_GB} GB free)",
                                    max_sec=MEMORY_MAX_WAIT_SEC, step=MEMORY_WAIT_SEC)
            or stop_flag().exists()):   # raised during the last check
        log("maintenance deferred to the next regular sweep")
        return status or unfinished()
    rc, last = run_maintenance()
    if SKIP_MARKER in last:
        log("maintenance deferred: another sweep held the lock")
        return status or unfinished()
    log(f"maintenance ended with status {rc} | {last}")
    return status or rc


def drain(progress: dict) -> int:
    vault = vault_root()
    if not vault.exists():
        print(f"vault not found: {vault}", file=sys.stderr)
        return 2
    free = free_gb()
    log(f"chain starts, {pending()} transcripts pending"
        f"{f', {free:.1f} GB free' if free is not None else ''}")

    # Wait out a running sweep rather than standing next to it.
    if not wait_until_false(lock_busy, "the running sweep",
                            max_sec=LOCK_MAX_WAIT_SEC):
        return unfinished()

    empty = 0
    for run in range(1, MAX_RUNS + 1):
        if stop_flag().exists():
            log(f"stop flag seen; chain stops after {run - 1} runs")
            return 0
        before = pending()
        if before == 0:
            log("nothing pending; done")
            return 0
        if not wait_until_false(low_memory, f"memory (>{MIN_FREE_GB} GB free)",
                                max_sec=MEMORY_MAX_WAIT_SEC,
                                step=MEMORY_WAIT_SEC):
            return unfinished()
        if stop_flag().exists():
            log(f"stop flag seen; chain stops after {run - 1} runs")
            return 0

        begin = time.time()
        status, last = run_sweep()
        duration = round(time.time() - begin)

        # Another sweep beat us to it; the session-start hook launches one too.
        # That is a missed turn, not a failed run: wait and try again without
        # counting it toward the give-up threshold.
        if SKIP_MARKER in last:
            log(f"run {run}: another sweep held the lock; waiting")
            if not wait_until_false(lock_busy, "the other sweep",
                                    max_sec=LOCK_MAX_WAIT_SEC):
                return unfinished()
            continue

        after = pending()
        done = processed(last, before - after)
        progress["processed"] += done
        free = free_gb()
        log(f"run {run}: {done} processed in {duration}s, {after} still pending"
            f"{f', {free:.1f} GB free' if free is not None else ''} | {last}")

        if status != 0:
            log(f"run {run} ended with status {status}; chain stops")
            return status
        empty = empty + 1 if done == 0 else 0
        if empty >= MAX_EMPTY_RUNS:
            log(f"{empty} runs in a row without progress; chain stops")
            return 1
    left = pending()
    log(f"MAX_RUNS ({MAX_RUNS}) reached, {left} still pending")
    return INCOMPLETE if left else 0


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__.split("\n")[0]).parse_args()
    raise SystemExit(main())
