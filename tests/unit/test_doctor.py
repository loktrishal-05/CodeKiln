from typer.testing import CliRunner

from codekiln.cli import app
from codekiln.doctor import run_checks


def _run_all_ok(cmd: list[str]) -> str | None:
    return "0.25.3" if cmd[0] == "harbor" else "ok"


def test_all_ok_and_optional_key_does_not_fail() -> None:
    checks = run_checks("", run=_run_all_ok, py=(3, 12))
    assert all(c.ok for c in checks if c.required)
    assert [c for c in checks if not c.ok] == [c for c in checks if c.name.startswith("LLM")]


def test_missing_tools_give_exact_fix() -> None:
    checks = {c.name: c for c in run_checks("k", run=lambda _c: None, py=(3, 10))}
    assert not checks["Python 3.12+"].ok and "uv python install 3.12" in checks["Python 3.12+"].detail
    assert "start Docker" in checks["Docker running"].detail
    assert "uv tool install" in checks["Harbor 0.25"].detail


def test_wrong_harbor_version_rejected() -> None:
    checks = {c.name: c for c in run_checks("k", run=lambda c: "0.30.0" if c[0] == "harbor" else "ok", py=(3, 12))}
    assert not checks["Harbor 0.25"].ok and "0.30.0" in checks["Harbor 0.25"].detail


def test_cli_exit_code_follows_required_checks(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import codekiln.doctor as d

    monkeypatch.setattr(d, "_run", lambda _c: None)
    monkeypatch.setattr(d, "run_checks", lambda key, run=d._run, py=(3, 12): run_checks(key, lambda _c: None, py))
    assert CliRunner().invoke(app, ["doctor"]).exit_code == 1
