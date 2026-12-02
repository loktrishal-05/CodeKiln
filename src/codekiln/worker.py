"""Queue worker: runs one `codekiln factory` per job, as a child process, one job at a time.

The child is the normal CLI, so a job behaves exactly like the same command typed by hand (same gates, same
budget breaker, same resume). Portal credentials are removed from the child's environment.
"""
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from codekiln import jobs
from codekiln.config import Settings
from codekiln.db import connect

Runner = Callable[[list[str], dict[str, str], int], tuple[int, str]]
_RUN_ID = re.compile(r"^run (\d+):", re.MULTILINE)
_BOOT = "from codekiln.cli import app; app()"


def build_cmd(job: dict[str, Any], db: Path) -> list[str]:
    concurrency = max(1, Settings().sandbox_concurrency)
    cmd = [sys.executable, "-c", _BOOT, "factory", job["repo"], "--slots", str(job["slots"]),
           "--max-budget-usd", str(job["max_budget_usd"]), "--db", str(db),
           "--concurrency", str(concurrency)]
    if job.get("commit_sha"):
        cmd += ["--commit", job["commit_sha"]]
    return cmd


def child_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items()
            if k not in {"CODEKILN_PORTAL_TOKEN", "CODEKILN_OIDC_CLIENT_SECRET"}}


def run_subprocess(cmd: list[str], env: dict[str, str], timeout_s: int) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout_s}s"
    except OSError as e:
        return 127, f"could not start: {e}"
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def process_one(db: Path, runner: Runner = run_subprocess, timeout_s: int = 14400) -> dict[str, Any] | None:
    """Claim and run the oldest queued job. Returns the finished job row, or None when the queue is empty."""
    con = connect(str(db))
    try:
        job = jobs.claim_next(con)
        if job is None:
            return None
        code, out = runner(build_cmd(job, db), child_env(), timeout_s)
        m = _RUN_ID.search(out)
        # `factory` exits 1 when any candidate was rejected (normal); a job is DONE when it packaged something
        # or finished cleanly, FAILED on a crash, timeout or refusal to start.
        ok = code in (0, 1) and m is not None
        jobs.finish(con, int(job["id"]), ok, code, int(m.group(1)) if m else None, out)
        return jobs.get_job(con, int(job["id"]))
    finally:
        con.close()


def serve(db: Path, poll_s: float = 5.0, once: bool = False, timeout_s: int = 14400,
          runner: Runner = run_subprocess) -> int:
    """Run jobs until interrupted (or, with ONCE, until the queue is empty). Returns the number processed."""
    con = connect(str(db))
    try:
        jobs.requeue_stale(con)
    finally:
        con.close()
    done = 0
    while True:
        if process_one(db, runner, timeout_s) is None:
            if once:
                return done
            time.sleep(poll_s)
        else:
            done += 1
