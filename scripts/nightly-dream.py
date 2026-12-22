#!/usr/bin/env python3
"""nightly-dream.py - one unattended nightly pass over the KennisBank: import, sweep, maintenance, wiki.

  1 import       import-cc-history.py over Claude archives and native OMP sessions (metadata stubs)
  2 sweep        memory-sweep.py, local model first; what it did not finish goes to the cloud pass (when configured)
  3 maintenance  memory-sweep.py --maintenance-only, ONCE per night (dedupe, supersede, cluster)
  4 wiki         wiki-distill.py --pending, local model first, cloud pass for the rest (when configured)

The rule this script keeps: try the local model first, switch to the cloud only for what the local model did
not finish, and stop on time. Each phase has a window that ends at --deadline; with a cloud configured the
last --cloud-minutes of a phase window are reserved for the cloud pass, so a slow local model cannot eat the night.
Without a cloud configured the local pass simply runs to the end of the window and the rest stays pending.

The local pass forces KB_LLM_PROVIDERS=ollama (--local-model sets KB_LLM_MODEL); the cloud pass sets
KB_LLM_PROVIDERS/KB_LLM_MODEL/KB_LLM_ENDPOINT and reads the key from the environment variable named by --cloud-key-env.
No key in that variable: no cloud pass, said in the report.

Safety: one run at a time (pid lock), child processes get a closed stdin (distill-notify.py reads stdin first and
hangs on an open one), a phase is never started after the deadline, and the last result is written to
.claude/nightly-dream-last.json. --notify-cmd runs a command at the end with the summary on stdin (a Discord or
mail script, say).

Usage:
  nightly-dream.py --deadline 05:20 [--wiki-minutes 90] [--cloud-minutes 20] [--cloud-provider openrouter --cloud-model M]
                   [--local-model qwen3.5:9b] [--sweep-max 20] [--notify-cmd "python3 notify.py"] [--skip import sweep wiki]
Exit codes: 0 done, 2 partial (work left pending), 3 another run is active, 1 operational error.
Stdlib only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _vaultpath import vault_root  # noqa: E402
from _omp_session import omp_available, omp_sessions_dir  # noqa: E402

CLOUD_ENDPOINTS = {"openrouter": "https://openrouter.ai/api/v1"}
CLOUD_KEY_ENV = {"openrouter": "OPENROUTER_API_KEY"}


# ---------------------------------------------------------------- process helpers
def run_script(vault: Path, script: str, args: list[str], env_extra: dict, timeout: float, stderr: bool = True):
    """Run a vault script with a CLOSED stdin and a wall-clock cap. (rc, output); rc 124 on timeout."""
    env = {**os.environ, "KENNISBANK_VAULT": str(vault), "PYTHONIOENCODING": "utf-8", **env_extra}
    cmd = [sys.executable, "-I", str(vault / ".claude" / "scripts" / script), *args]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=max(30, timeout),
                           stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.returncode, (r.stdout or "") + ((r.stderr or "") if stderr else "")
    except subprocess.TimeoutExpired as ex:
        out = ex.stdout.decode("utf-8", "replace") if isinstance(ex.stdout, bytes) else (ex.stdout or "")
        return 124, out + "\n[timeout]"


def pid_alive(pid: int) -> bool:
    if os.name == "nt":      # os.kill(pid, 0) would TERMINATE the process on Windows
        r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        return str(pid) in r.stdout
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def take_lock(path: Path) -> bool:
    if path.exists():
        try:
            if pid_alive(int(path.read_text().strip() or 0)):
                return False
        except (ValueError, OSError):
            pass
    path.write_text(str(os.getpid()), encoding="utf-8")
    return True


def count_pending_sweep(vault: Path) -> int:
    import _sweepstate
    return len(_sweepstate.pending(vault))


def count_pending_distill(vault: Path) -> int:
    rc, out = run_script(vault, "distill-notify.py", ["--list-pending", "--with-omp"], {}, 120, stderr=False)
    return len(out.split()) if rc == 0 else -1   # -1: not everything could be listed


def ollama_is_here() -> bool:
    """False when the "local" pass would send text off this machine: Ollama on
    another host, an Ollama cloud model, which the local server passes on, or an
    embedder elsewhere, which gets the titles for the similarity check."""
    import _embeddings
    import _llm
    embedder, _, embed_endpoint, _ = _embeddings._resolve()
    return (embedder in _embeddings.LOCAL_ONLY_PROVIDERS and _embeddings.is_local_endpoint(embed_endpoint)
            and _embeddings.is_local_endpoint(_llm._endpoint("ollama"))
            and not _llm.model_for("ollama").lower().endswith("cloud"))


def without_proxy() -> dict:
    """Env that keeps requests to this machine away from a configured proxy."""
    name = "NO_PROXY" if os.name == "nt" else "no_proxy"
    known = os.environ.get("no_proxy") or os.environ.get("NO_PROXY") or ""
    return {name: ",".join(filter(None, [known, "localhost", "127.0.0.1", "::1"]))}


# ---------------------------------------------------------------- the night
def cloud_env(a) -> dict | None:
    """Env of the cloud pass, or None when no cloud is configured (or its key is missing)."""
    if not a.cloud_provider:
        return None
    key_env = a.cloud_key_env or CLOUD_KEY_ENV.get(a.cloud_provider, "")
    if not key_env or not os.environ.get(key_env):
        return None
    env = {"KB_LLM_PROVIDERS": a.cloud_provider, "KB_LLM_API_KEY_ENV": key_env}
    if a.cloud_model:
        env["KB_LLM_MODEL"] = a.cloud_model
    if a.cloud_provider in CLOUD_ENDPOINTS:
        env["KB_LLM_ENDPOINT"] = CLOUD_ENDPOINTS[a.cloud_provider]
    return env


def run_night(vault: Path, a, runner=run_script, now=dt.datetime.now, pending_sweep=count_pending_sweep,
              pending_distill=count_pending_distill, local_here=ollama_is_here, say=print) -> dict:
    deadline = a.deadline_dt
    cloud = cloud_env(a)
    local_env = {"KB_LLM_PROVIDERS": "ollama", **({"KB_LLM_MODEL": a.local_model} if a.local_model else {})}
    rep = {"started": now().isoformat(timespec="seconds"), "deadline": deadline.isoformat(timespec="seconds"),
           "cloud": bool(cloud), "phases": {}, "notes": [], "import_failed": False}
    if a.cloud_provider and not cloud:
        rep["notes"].append(f"cloud provider {a.cloud_provider} configured but its key variable is empty: no cloud pass")

    def secs(until: dt.datetime) -> float:
        return (until - now()).total_seconds()

    def windows(end: dt.datetime):
        """(local_end, cloud_end) for a phase that must finish by `end`."""
        if not cloud:
            return end, None
        return end - dt.timedelta(minutes=a.cloud_minutes), end

    wiki_start = deadline - dt.timedelta(minutes=a.wiki_minutes)

    # 1 import
    if "import" not in a.skip and secs(deadline) > 0:
        rc, out = runner(vault, "import-cc-history.py", ["--source", str(vault / "01-raw" / "transcripts")], {}, min(900, secs(deadline)))
        rep["phases"]["import"] = f"rc={rc}"
        rep["import_failed"] = rc != 0 and (vault / "01-raw" / "transcripts").is_dir()
        say(f"nightly-dream: import rc={rc}")
        if omp_sessions_dir().exists() and not omp_available():
            rep["notes"].append("OMP sessions found but omp is not on the PATH: OMP import skipped")
        elif omp_sessions_dir().exists() and secs(deadline) > 0:
            rc, out = runner(vault, "import-cc-history.py", ["--source-format", "omp"], {}, min(900, secs(deadline)))
            rep["phases"]["import_omp"] = f"rc={rc}"
            rep["import_failed"] = rep["import_failed"] or rc != 0
            say(f"nightly-dream: OMP import rc={rc}")

    # 2 sweep (local, then cloud for what is left)
    if "sweep" not in a.skip:
        before = pending_sweep(vault)
        swept_any = False
        sweep_env = {"KB_SWEEP_SKIP_MAINTENANCE": "1"}
        l_end, c_end = windows(wiki_start)
        if before and secs(l_end) > 60:
            rc, out = runner(vault, "memory-sweep.py", ["--max", str(a.sweep_max)],
                             {**sweep_env, **local_env, "KB_SWEEP_TIME_BUDGET": str(int(secs(l_end)))}, secs(l_end))
            after = pending_sweep(vault)
            swept_any = after < before
            rep["phases"]["sweep_local"] = f"rc={rc} pending {before}->{after}"
            say(f"nightly-dream: sweep local rc={rc} pending {before}->{after}")
            before = after
        if before and cloud and c_end and secs(c_end) > 60:
            rc, out = runner(vault, "memory-sweep.py", ["--max", str(a.sweep_max)],
                             {**sweep_env, **cloud, "KB_SWEEP_TIME_BUDGET": str(int(secs(c_end)))}, secs(c_end))
            after = pending_sweep(vault)
            swept_any = swept_any or after < before
            rep["phases"]["sweep_cloud"] = f"rc={rc} pending {before}->{after}"
            say(f"nightly-dream: sweep cloud rc={rc} pending {before}->{after}")
        # 3 maintenance, once
        if swept_any and secs(wiki_start) > 60:
            rc, out = runner(vault, "memory-sweep.py", ["--maintenance-only"], local_env, secs(wiki_start))
            used = "local"
            if rc != 0 and cloud and secs(wiki_start) > 60:
                rc, out = runner(vault, "memory-sweep.py", ["--maintenance-only"], cloud, secs(wiki_start))
                used = "cloud"
            rep["phases"]["maintenance"] = f"{used} rc={rc}"
            say(f"nightly-dream: maintenance ({used}) rc={rc}")

    # 4 wiki (local, then cloud for the rest)
    if "wiki" not in a.skip:
        l_end, c_end = windows(deadline)
        local_omp = a.cloud_omp or (local_here() and not (a.local_model or "").lower().endswith("cloud"))
        if not local_omp:
            rep["notes"].append("the local pass would send text off this machine: OMP sessions left out (--cloud-omp includes them)")
        left = pending_distill(vault)
        if left != 0 and secs(l_end) > 60:
            rc, out = runner(vault, "wiki-distill.py", ["--pending", *(["--with-omp"] if local_omp else []), "--minutes", f"{secs(l_end) / 60:.1f}", "--max-articles", str(a.max_articles)],
                             {**local_env, **(without_proxy() if local_omp and not a.cloud_omp else {})}, secs(l_end) + 600)
            rep["phases"]["wiki_local"] = f"rc={rc}: {out.strip().splitlines()[-1][:160] if out.strip() else ''}"
            say(f"nightly-dream: wiki local rc={rc}")
            left = pending_distill(vault)
        if left != 0 and cloud and c_end and secs(c_end) > 60:
            rc, out = runner(vault, "wiki-distill.py", ["--pending", *(["--with-omp"] if a.cloud_omp else []), "--minutes", f"{secs(c_end) / 60:.1f}", "--max-articles", str(a.max_articles)],
                             cloud, secs(c_end) + 600)
            rep["phases"]["wiki_cloud"] = f"rc={rc}: {out.strip().splitlines()[-1][:160] if out.strip() else ''}"
            say(f"nightly-dream: wiki cloud rc={rc}")
            left = pending_distill(vault)
        rep["wiki_pending_left"] = left

    rep["sweep_pending_left"] = pending_sweep(vault) if "sweep" not in a.skip else None
    rep["finished"] = now().isoformat(timespec="seconds")
    rep["status"] = "partial" if rep["import_failed"] or (rep.get("wiki_pending_left") or 0) != 0 or (rep.get("sweep_pending_left") or 0) > 0 else "done"
    return rep


def summary(rep: dict) -> str:
    return (f"nightly-dream {rep['status']}: " + "; ".join(f"{k} {v}" for k, v in rep["phases"].items())
            + f"; sweep pending left {rep.get('sweep_pending_left')}, wiki pending left {rep.get('wiki_pending_left')}"
            + ("; " + "; ".join(rep["notes"]) if rep["notes"] else ""))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--deadline", required=True, help="HH:MM: everything ends by then (tomorrow when already past)")
    ap.add_argument("--wiki-minutes", type=float, default=90, help="minutes of the window reserved for the wiki phase")
    ap.add_argument("--cloud-minutes", type=float, default=20, help="tail of a phase window reserved for the cloud pass")
    ap.add_argument("--local-model", help="KB_LLM_MODEL of the local pass")
    ap.add_argument("--cloud-provider", help="e.g. openrouter; none = local only")
    ap.add_argument("--cloud-model")
    ap.add_argument("--cloud-key-env", help="environment variable holding the cloud key (openrouter: OPENROUTER_API_KEY)")
    ap.add_argument("--cloud-omp", action="store_true",
                    help="let OMP sessions leave this machine (unredacted); default: only a model on this machine reads them")
    ap.add_argument("--sweep-max", type=int, default=20)
    ap.add_argument("--max-articles", type=int, default=30)
    ap.add_argument("--skip", nargs="*", default=[], choices=["import", "sweep", "wiki"])
    ap.add_argument("--notify-cmd", help="command run at the end with the summary on stdin")
    a = ap.parse_args(argv)
    h, m = (int(x) for x in a.deadline.split(":"))
    dl = dt.datetime.now().replace(hour=h, minute=m, second=0, microsecond=0)
    a.deadline_dt = dl if dl > dt.datetime.now() else dl + dt.timedelta(days=1)
    vault = vault_root()
    lock = vault / ".claude" / "nightly-dream.lock"
    if not take_lock(lock):
        print("nightly-dream: another run is active")
        return 3
    try:
        rep = run_night(vault, a)
    finally:
        lock.unlink(missing_ok=True)
    (vault / ".claude" / "nightly-dream-last.json").write_text(json.dumps(rep, indent=1), encoding="utf-8")
    text = summary(rep)
    print(text)
    if a.notify_cmd:
        try:
            subprocess.run(shlex.split(a.notify_cmd, posix=(os.name != "nt")), input=text, text=True, timeout=120)   # no shell
        except Exception as ex:  # noqa: BLE001
            print(f"nightly-dream: notify failed: {ex}")
    return 0 if rep["status"] == "done" else 2


if __name__ == "__main__":
    sys.exit(main())
