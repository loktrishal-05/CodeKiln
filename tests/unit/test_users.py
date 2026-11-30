import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest
from typer.testing import CliRunner

from codekiln.cli import app
from codekiln.db import connect
from codekiln.users import User, UserError, authenticate, create_user, list_users, revoke_user


def test_credentials_are_hashed_and_revocable(tmp_path: Path) -> None:
    db = tmp_path / "ledger.sqlite"
    with closing(connect(str(db))) as con:
        token = create_user(con, "alice", "user")
        digest = sha256(token.encode()).hexdigest()
        assert con.execute("SELECT token_sha256 FROM portal_users").fetchone() == (digest,)
        assert list_users(con)[0][:2] == ("alice", "user")
        assert digest not in str(list_users(con))
        assert authenticate(con, token) == User("alice", "user")
        assert authenticate(con, "wrong") is None
        assert revoke_user(con, "alice") is True
        assert revoke_user(con, "alice") is False
        assert authenticate(con, token) is None
        assert list_users(con)[0][3] is not None
    assert token.encode() not in db.read_bytes()


@pytest.mark.parametrize("name, role", [
    ("", "user"), ("a" * 41, "user"), ("alice\n", "user"), ("alice bob", "user"),
    ("shared", "user"), ("alice", "owner"),
])
def test_invalid_user_input(name: str, role: str) -> None:
    with closing(connect(":memory:")) as con, pytest.raises(UserError):
        create_user(con, name, role)


def test_duplicate_name_stays_reserved_after_revocation() -> None:
    with closing(connect(":memory:")) as con:
        token = create_user(con, "a-Z_0.1", "user")
        with pytest.raises(UserError, match="already exists"):
            create_user(con, "a-Z_0.1", "admin")
        assert authenticate(con, token) == User("a-Z_0.1", "user")
        assert revoke_user(con, "a-Z_0.1")
        with pytest.raises(UserError, match="already exists"):
            create_user(con, "a-Z_0.1", "admin")


def test_connect_migrates_old_jobs_once(tmp_path: Path) -> None:
    db = str(tmp_path / "old.sqlite")
    with closing(sqlite3.connect(db)) as con:
        con.executescript("""
        CREATE TABLE jobs (
          id INTEGER PRIMARY KEY, repo TEXT NOT NULL, commit_sha TEXT, slots INTEGER NOT NULL,
          max_budget_usd REAL NOT NULL, status TEXT NOT NULL, run_id INTEGER, exit_code INTEGER,
          log_tail TEXT, created_at TEXT, started_at TEXT, finished_at TEXT);
        INSERT INTO jobs (repo, slots, max_budget_usd, status) VALUES ('legacy', 1, 1, 'QUEUED');
        """)
    for _ in range(2):
        with closing(connect(db)) as con:
            assert con.execute("SELECT repo, created_by FROM jobs").fetchall() == [("legacy", None)]
            assert [c[1] for c in con.execute("PRAGMA table_info(jobs)")].count("created_by") == 1


def test_cli_user_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = str(tmp_path / "ledger.sqlite")
    monkeypatch.setenv("CODEKILN_DB_PATH", db)
    runner = CliRunner()
    added = runner.invoke(app, ["portal-user", "add", "alice", "--role", "admin"])
    assert added.exit_code == 0
    token = added.stdout.strip()
    assert token and added.output.count(token) == 1 and "cannot be shown again" in added.output
    with closing(connect(db)) as con:
        assert authenticate(con, token) == User("alice", "admin")

    listed = runner.invoke(app, ["portal-user", "list", "--db", db])
    assert listed.exit_code == 0 and "alice\tadmin" in listed.output and "active" in listed.output
    assert token not in listed.output and sha256(token.encode()).hexdigest() not in listed.output
    for args in (["add", "alice"], ["add", "bad name"], ["add", "bob", "--role", "owner"]):
        result = runner.invoke(app, ["portal-user", *args, "--db", db])
        assert result.exit_code == 2 and token not in result.output

    revoked = runner.invoke(app, ["portal-user", "revoke", "alice", "--db", db])
    assert revoked.exit_code == 0 and token not in revoked.output
    assert "revoked" in runner.invoke(app, ["portal-user", "list"]).output
    with closing(connect(db)) as con:
        assert authenticate(con, token) is None
