from pathlib import Path

import pytest

from codekiln import jobs
from codekiln.db import connect
from codekiln.worker import build_cmd, child_env, process_one, serve

SHA = "cf19179e8e2fd54c601378cec9e0d21bb12b6fb1"
REPO = "https://github.com/pallets/click"


def _con(tmp_path: Path):  # type: ignore[no-untyped-def]
    return connect(str(tmp_path / "l.sqlite"))


def test_enqueue_validates_every_field(tmp_path: Path) -> None:
    con = _con(tmp_path)
    for kwargs, msg in [
        ({"repo": "file:///etc", "commit": None, "slots": 2, "max_budget_usd": 1.0}, "https"),
        ({"repo": "/local/path", "commit": None, "slots": 2, "max_budget_usd": 1.0}, "https"),
        ({"repo": REPO, "commit": "HEAD", "slots": 2, "max_budget_usd": 1.0}, "40-character"),
        ({"repo": REPO, "commit": None, "slots": 0, "max_budget_usd": 1.0}, "slots"),
        ({"repo": REPO, "commit": None, "slots": 99, "max_budget_usd": 1.0}, "slots"),
        ({"repo": REPO, "commit": None, "slots": 2, "max_budget_usd": 0}, "max_budget_usd"),
        ({"repo": REPO, "commit": None, "slots": 2, "max_budget_usd": 50}, "max_budget_usd"),
    ]:
        with pytest.raises(jobs.JobError, match=msg):
            jobs.enqueue(con, **kwargs)  # type: ignore[arg-type]
    assert jobs.list_jobs(con) == []  # nothing invalid was stored


def test_claim_is_oldest_first_and_once(tmp_path: Path) -> None:
    con = _con(tmp_path)
    a = jobs.enqueue(con, REPO, SHA, 2, 1.0)
    b = jobs.enqueue(con, REPO, None, 3, 1.0)
    first = jobs.claim_next(con)
    assert first is not None and first["id"] == a and first["status"] == "RUNNING"
    second = jobs.claim_next(con)
    assert second is not None and second["id"] == b
    assert jobs.claim_next(con) is None


def test_stale_running_jobs_are_requeued(tmp_path: Path) -> None:
    con = _con(tmp_path)
    jid = jobs.enqueue(con, REPO, None, 2, 1.0)
    jobs.claim_next(con)
    assert jobs.requeue_stale(con) == 1
    job = jobs.get_job(con, jid)
    assert job is not None and job["status"] == "QUEUED"


def test_worker_marks_done_and_records_the_run(tmp_path: Path) -> None:
    db = tmp_path / "l.sqlite"
    con = connect(str(db))
    jid = jobs.enqueue(con, REPO, SHA, 2, 1.5)
    seen: dict[str, object] = {}

    def fake(cmd: list[str], env: dict[str, str], timeout: int) -> tuple[int, str]:
        seen["cmd"], seen["env"] = cmd, env
        return 1, "run 7: planned 2 candidates\nrun 7: 1 packaged, 1 rejected\n"  # factory exits 1 on a rejection

    job = process_one(db, fake)
    assert job is not None and job["id"] == jid
    assert (job["status"], job["run_id"], job["exit_code"]) == ("DONE", 7, 1)
    cmd = seen["cmd"]
    assert isinstance(cmd, list) and cmd[cmd.index("--commit") + 1] == SHA and "--max-budget-usd" in cmd
    assert process_one(db, fake) is None


def test_worker_fails_a_crash_or_timeout_and_keeps_the_tail(tmp_path: Path) -> None:
    db = tmp_path / "l.sqlite"
    con = connect(str(db))
    jobs.enqueue(con, REPO, None, 2, 1.0)
    job = process_one(db, lambda c, e, t: (124, "timed out after 60s"))
    assert job is not None and job["status"] == "FAILED" and "timed out" in job["log_tail"]
    jobs.enqueue(con, REPO, None, 2, 1.0)
    job = process_one(db, lambda c, e, t: (2, "Traceback: boom"))  # no `run N:` line: nothing started
    assert job is not None and job["status"] == "FAILED" and job["run_id"] is None


def test_child_never_sees_portal_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEKILN_PORTAL_TOKEN", "super-secret-token-value")
    monkeypatch.setenv("CODEKILN_OIDC_CLIENT_SECRET", "oidc-secret")
    monkeypatch.setenv("CODEKILN_LLM_API_KEY", "model-key")
    env = child_env()
    assert "CODEKILN_PORTAL_TOKEN" not in env and env["CODEKILN_LLM_API_KEY"] == "model-key"
    assert "CODEKILN_OIDC_CLIENT_SECRET" not in env


def test_serve_once_drains_the_queue(tmp_path: Path) -> None:
    db = tmp_path / "l.sqlite"
    con = connect(str(db))
    for _ in range(3):
        jobs.enqueue(con, REPO, None, 1, 1.0)
    assert serve(db, once=True, runner=lambda c, e, t: (0, "run 1: done")) == 3
    assert [j["status"] for j in jobs.list_jobs(con)] == ["DONE"] * 3


def test_build_cmd_omits_commit_when_unpinned(tmp_path: Path) -> None:
    cmd = build_cmd({"repo": REPO, "slots": 2, "max_budget_usd": 1.0, "commit_sha": None}, tmp_path / "l.sqlite")
    assert "--commit" not in cmd and cmd[3:5] == ["factory", REPO]
    assert "--concurrency" in cmd
