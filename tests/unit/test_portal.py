from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from codekiln.cli import app
from codekiln.db import connect
from codekiln.portal import create_app
from codekiln.users import create_user, revoke_user

TOKEN = "t" * 24
H = {"Authorization": f"Bearer {TOKEN}"}
REPO = "https://github.com/pallets/click"


def _client(tmp_path: Path) -> TestClient:
    db = tmp_path / "l.sqlite"
    con = connect(str(db))
    con.execute("INSERT INTO repositories (url, base_commit) VALUES (?, ?)", (REPO, "c" * 40))
    con.execute("INSERT INTO factory_runs (repo_id, mode, slots) VALUES (1, 'dual', 2)")
    con.execute("INSERT INTO task_candidates (run_id, idempotency_key, category, difficulty, status) VALUES (1, 'k', 'x', 'L2', 'PACKAGED')")
    con.commit()
    con.close()
    return TestClient(create_app(db, TOKEN, tmp_path / "none.csv"))


def test_only_healthz_is_open(tmp_path: Path) -> None:
    c = _client(tmp_path)
    assert c.get("/healthz").json() == {"status": "ok"}
    for path in ("/api/runs", "/api/runs/1", "/api/jobs", "/api/jobs/1"):
        assert c.get(path).status_code == 401
    assert c.post("/api/jobs", json={"repo": REPO}).status_code == 401
    assert c.get("/api/runs", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_runs_and_unknown_run(tmp_path: Path) -> None:
    c = _client(tmp_path)
    runs = c.get("/api/runs", headers=H).json()
    assert runs[0]["run_id"] == 1 and runs[0]["packaged"] == 1
    assert c.get("/api/runs/1", headers=H).json()["repo"] == REPO
    assert c.get("/api/runs/99", headers=H).status_code == 404


def test_enqueue_validates_and_lists(tmp_path: Path) -> None:
    c = _client(tmp_path)
    ok = c.post("/api/jobs", headers=H, json={"repo": REPO, "slots": 3, "max_budget_usd": 2.0})
    assert ok.status_code == 201 and ok.json()["job_id"] == 1
    assert c.post("/api/jobs", headers=H, json={"repo": "file:///etc/passwd"}).status_code == 422
    assert c.post("/api/jobs", headers=H, json={"repo": REPO, "max_budget_usd": 500}).status_code == 422
    assert c.post("/api/jobs", headers=H, json={"repo": REPO, "commit": "main"}).status_code == 422
    assert [j["status"] for j in c.get("/api/jobs", headers=H).json()] == ["QUEUED"]
    assert c.get("/api/jobs/1", headers=H).json()["repo"] == REPO
    assert c.get("/api/jobs/9", headers=H).status_code == 404


def test_login_cookie_unlocks_the_page_and_escapes_output(tmp_path: Path) -> None:
    c = _client(tmp_path)
    assert c.get("/").status_code == 401 and "Sign in" in c.get("/").text
    assert "Sign in with SSO" not in c.get("/").text
    assert c.post("/login", json={"token": "nope"}).status_code == 401
    assert c.post("/login", json={"token": TOKEN}).status_code == 200
    # an https URL can still carry markup characters; the page must show them as text
    c.post("/api/jobs", json={"repo": "https://example.com/a<script>x</script>"}, headers=H)
    page = c.get("/")
    assert page.status_code == 200 and "<script>x</script>" not in page.text and "Queue a run" in page.text


def test_short_token_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="at least"):
        create_app(tmp_path / "l.sqlite", "short")


def test_cli_portal_requires_a_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODEKILN_PORTAL_TOKEN", raising=False)
    res = CliRunner().invoke(app, ["portal", "--db", str(tmp_path / "l.sqlite")])
    assert res.exit_code == 2 and "CODEKILN_PORTAL_TOKEN" in res.output


def test_user_job_scope_in_api_and_page(tmp_path: Path) -> None:
    c = _client(tmp_path)
    with closing(connect(str(tmp_path / "l.sqlite"))) as con:
        alice = create_user(con, "alice", "user")
        bob = create_user(con, "bob", "user")
        admin = create_user(con, "operator", "admin")
    headers = {name: {"Authorization": f"Bearer {token}"} for name, token in (
        ("alice", alice), ("bob", bob), ("operator", admin), ("shared", TOKEN))}
    ids = {}
    for name, header in headers.items():
        assert c.get("/api/runs", headers=header).status_code == 200
        assert c.get("/api/runs/1", headers=header).status_code == 200
        job = c.post("/api/jobs", headers=header, json={"repo": f"{REPO}-{name}"})
        assert job.status_code == 201
        ids[name] = job.json()["job_id"]
        assert c.get(f"/api/jobs/{ids[name]}", headers=header).json()["created_by"] == name
    with closing(connect(str(tmp_path / "l.sqlite"))) as con:
        assert dict(con.execute("SELECT created_by, id FROM jobs")) == ids

    assert [j["id"] for j in c.get("/api/jobs", headers=headers["alice"]).json()] == [ids["alice"]]
    denied = c.get(f"/api/jobs/{ids['bob']}", headers=headers["alice"])
    assert denied.status_code == 404 and denied.json() == {"detail": f"job {ids['bob']} not found"}
    for name in ("operator", "shared"):
        assert {j["id"] for j in c.get("/api/jobs", headers=headers[name]).json()} == set(ids.values())
        assert c.get(f"/api/jobs/{ids['bob']}", headers=headers[name]).status_code == 200

    assert c.post("/login", json={"token": alice}).status_code == 200
    page = c.get("/")
    assert page.status_code == 200 and f"{REPO}-alice" in page.text
    assert all(f"{REPO}-{name}" not in page.text for name in ("bob", "operator", "shared"))


def test_login_cookie_is_a_session_id_not_the_token(tmp_path: Path) -> None:
    c = _client(tmp_path)
    assert c.post("/login", json={"token": TOKEN}).status_code == 200
    cookie = c.cookies.get("codekiln_token")
    assert cookie and TOKEN not in cookie and c.get("/api/jobs").status_code == 200


def test_revocation_invalidates_bearer_and_existing_cookie(tmp_path: Path) -> None:
    c = _client(tmp_path)
    with closing(connect(str(tmp_path / "l.sqlite"))) as con:
        token = create_user(con, "alice", "user")
        headers = {"Authorization": f"Bearer {token}"}
        assert c.get("/api/jobs", headers=headers).status_code == 200
        assert c.post("/login", json={"token": token}).status_code == 200
        assert c.get("/api/jobs").status_code == 200
        assert revoke_user(con, "alice")
    assert c.get("/api/jobs", headers=headers).status_code == 401
    assert c.get("/api/jobs").status_code == 401
    assert c.get("/").status_code == 401
    assert c.post("/login", json={"token": token}).status_code == 401


def test_login_validation_does_not_echo_token(tmp_path: Path) -> None:
    c = _client(tmp_path)
    response = c.post("/login", json={"token": [TOKEN]})
    assert response.status_code == 422 and TOKEN not in response.text


def test_cancel_queued_job_enforces_ownership_and_state(tmp_path: Path) -> None:
    c = _client(tmp_path)
    with closing(connect(str(tmp_path / "l.sqlite"))) as con:
        alice = create_user(con, "alice", "user")
        bob = create_user(con, "bob", "user")
    ah = {"Authorization": f"Bearer {alice}"}
    bh = {"Authorization": f"Bearer {bob}"}
    jid = c.post("/api/jobs", headers=ah, json={"repo": REPO}).json()["job_id"]
    assert c.post(f"/api/jobs/{jid}/cancel", headers=bh).status_code == 404
    cancelled = c.post(f"/api/jobs/{jid}/cancel", headers=ah)
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "CANCELLED"
    assert c.post(f"/api/jobs/{jid}/cancel", headers=ah).status_code == 409


def test_portal_security_headers_csrf_body_limit_and_rate_limit(tmp_path: Path) -> None:
    c = _client(tmp_path)
    home = c.get("/")
    csp = home.headers["content-security-policy"]
    assert "default-src 'self'" in csp and "'unsafe-inline'" not in csp
    assert home.headers["x-content-type-options"] == "nosniff"
    assert home.headers["x-frame-options"] == "DENY"
    assert home.headers["referrer-policy"] == "no-referrer"

    css = c.get("/app.css")
    js = c.get("/app.js")
    assert css.status_code == 200 and "skip-link" in css.text
    assert js.status_code == 200 and "AbortSignal.timeout" in js.text

    # Cross-site and malformed Origin headers are refused with 403 (never 500)
    assert c.post("/api/jobs", headers={**H, "Origin": "https://evil.example"}, json={"repo": REPO}).status_code == 403
    assert c.post("/api/jobs", headers={**H, "Origin": "://malformed"}, json={"repo": REPO}).status_code == 403

    # Oversized body is rejected with 413
    big = "x" * 20_000
    assert c.post("/login", json={"token": big}).status_code == 413

    # Login brute-force hits 429 with Retry-After
    statuses = [c.post("/login", json={"token": "wrong-token"}).status_code for _ in range(16)]
    assert statuses[-1] == 429
