"""Job queue on the run ledger: the portal enqueues, one worker at a time claims and runs.

Jobs live in the same SQLite file as the runs, so a restart loses nothing. Input is validated here, once, so
every caller (portal, CLI, tests) gets the same limits: https repo URLs only, a full commit SHA, a slot cap and
a budget cap.
"""
import re
import sqlite3
from datetime import UTC, datetime
from typing import Any

MAX_SLOTS = 12
_REPO = re.compile(r"^https://[A-Za-z0-9][A-Za-z0-9._~:/?#@!$&'()*+,;=%-]{2,299}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")


class JobError(ValueError):
    """Rejected input (maps to HTTP 422 in the portal)."""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _rows(con: sqlite3.Connection, sql: str, *args: object) -> list[dict[str, Any]]:
    cur = con.execute(sql, args)
    names = [d[0] for d in cur.description]
    return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


def enqueue(con: sqlite3.Connection, repo: str, commit: str | None, slots: int, max_budget_usd: float,
            budget_cap: float = 5.0, *, created_by: str | None = None) -> int:
    if not _REPO.fullmatch(repo):
        raise JobError("repo must be an https:// git URL")
    if commit is not None and not _SHA.fullmatch(commit):
        raise JobError("commit must be a full 40-character lowercase SHA")
    if not 1 <= slots <= MAX_SLOTS:
        raise JobError(f"slots must be between 1 and {MAX_SLOTS}")
    if not 0 < max_budget_usd <= budget_cap:
        raise JobError(f"max_budget_usd must be above 0 and at most {budget_cap}")
    cur = con.execute(
        "INSERT INTO jobs (repo, commit_sha, slots, max_budget_usd, status, created_at, created_by)"
        " VALUES (?, ?, ?, ?, 'QUEUED', ?, ?)", (repo, commit, slots, max_budget_usd, _now(), created_by))
    con.commit()
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def claim_next(con: sqlite3.Connection) -> dict[str, Any] | None:
    """Atomically move the oldest QUEUED job to RUNNING and return it (None when the queue is empty)."""
    con.execute("BEGIN IMMEDIATE")
    try:
        row = con.execute("SELECT id FROM jobs WHERE status = 'QUEUED' ORDER BY id LIMIT 1").fetchone()
        if row is None:
            con.execute("COMMIT")
            return None
        con.execute("UPDATE jobs SET status = 'RUNNING', started_at = ? WHERE id = ?", (_now(), row[0]))
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    return get_job(con, int(row[0]))


def finish(con: sqlite3.Connection, job_id: int, ok: bool, exit_code: int, run_id: int | None,
           log_tail: str) -> None:
    con.execute(
        "UPDATE jobs SET status = ?, exit_code = ?, run_id = ?, log_tail = ?, finished_at = ? WHERE id = ?",
        ("DONE" if ok else "FAILED", exit_code, run_id, log_tail[-2000:], _now(), job_id))
    con.commit()


def requeue_stale(con: sqlite3.Connection) -> int:
    """Jobs a crashed worker left RUNNING go back to QUEUED; a factory run is idempotent, so a rerun is safe."""
    cur = con.execute("UPDATE jobs SET status = 'QUEUED', started_at = NULL WHERE status = 'RUNNING'")
    con.commit()
    return cur.rowcount


def cancel(con: sqlite3.Connection, job_id: int) -> bool:
    """Cancel a QUEUED job atomically; returns False if it is already running or finished."""
    cur = con.execute(
        "UPDATE jobs SET status = 'CANCELLED', finished_at = ? WHERE id = ? AND status = 'QUEUED'",
        (_now(), job_id),
    )
    con.commit()
    return cur.rowcount > 0


def get_job(con: sqlite3.Connection, job_id: int) -> dict[str, Any] | None:
    rows = _rows(con, "SELECT * FROM jobs WHERE id = ?", job_id)
    return rows[0] if rows else None


def list_jobs(con: sqlite3.Connection, limit: int = 50, *,
              created_by: str | None = None) -> list[dict[str, Any]]:
    if created_by is not None:
        return _rows(con, "SELECT * FROM jobs WHERE created_by = ? ORDER BY id DESC LIMIT ?",
                     created_by, limit)
    return _rows(con, "SELECT * FROM jobs ORDER BY id DESC LIMIT ?", limit)
