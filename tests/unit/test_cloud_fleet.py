import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from codekiln.cli import app
from codekiln.validation.cloud_fleet import (
    FleetConfig,
    FleetError,
    build_harbor_command,
    parse_backend,
    run_fleet,
)


def _make_task(root: Path, name: str) -> Path:
    d = root / name
    d.mkdir(parents=True)
    (d / "task.toml").write_text('schema_version = "1.4"\n', encoding="utf-8")
    return d


def _write_result(out: Path, task_dir: Path, reward: float | None) -> None:
    job = out / "2026-11-30__00-00-00" / task_dir.name
    job.mkdir(parents=True, exist_ok=True)
    payload = {
        "task_id": {"path": str(task_dir)},
        "verifier_result": {"rewards": {"reward": reward}} if reward is not None else {},
    }
    (job / "result.json").write_text(json.dumps(payload), encoding="utf-8")


def test_parse_backend_and_command_flags(tmp_path: Path) -> None:
    assert parse_backend("Modal") == "modal"
    assert parse_backend("daytona") == "daytona"
    assert parse_backend("docker") == "docker"
    with pytest.raises(FleetError, match="unsupported sandbox backend"):
        parse_backend("lambda")

    task = _make_task(tmp_path, "task-a")
    cmd_docker = build_harbor_command(task, tmp_path / "o1", agent="oracle", config=FleetConfig())
    assert "--env" not in cmd_docker
    assert "-n" in cmd_docker and "8" in cmd_docker

    cmd_modal = build_harbor_command(
        task, tmp_path / "o2", agent="nop", config=FleetConfig(backend="modal", concurrency=16)
    )
    assert cmd_modal[-2:] == ["--env", "modal"]
    assert "16" in cmd_modal


def test_run_fleet_retries_crashed_trials(tmp_path: Path) -> None:
    ds = tmp_path / "dataset"
    t1 = _make_task(ds, "task-1")
    t2 = _make_task(ds, "task-2")
    calls: list[list[str]] = []

    def fake_runner(cmd: list[str], _timeout: int | None) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        out = Path(cmd[cmd.index("-o") + 1])
        task_path = Path(cmd[cmd.index("-p") + 1])
        if "pass-1" in out.parts and task_path.name == "task-2":
            _write_result(out, task_path, None)  # simulated transient crash
        else:
            _write_result(out, task_path, 1.0)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    res = run_fleet(
        [ds],
        tmp_path / "fleet_out",
        agent="oracle",
        config=FleetConfig(backend="daytona", concurrency=4, retry_crashes=True),
        runner=fake_runner,
    )
    assert res.backend == "daytona"
    assert res.attempts == 2
    assert res.rewards == {"task-1": 1.0, "task-2": 1.0}
    assert res.crashed == ()
    assert len(calls) == 3  # 2 in pass-1 + 1 retry for task-2
    assert all(c[-2:] == ["--env", "daytona"] for c in calls)
    assert t1.exists() and t2.exists()


def test_fleet_run_cli_writes_receipt_and_exits_nonzero_on_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t1 = _make_task(tmp_path, "task-ok")
    t2 = _make_task(tmp_path, "task-crash")
    receipt = tmp_path / "fleet_receipt.json"

    def fake_runner(cmd: list[str], _timeout: int | None) -> subprocess.CompletedProcess[str]:
        out = Path(cmd[cmd.index("-o") + 1])
        task_path = Path(cmd[cmd.index("-p") + 1])
        reward = 1.0 if task_path.name == "task-ok" else None
        _write_result(out, task_path, reward)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("codekiln.validation.cloud_fleet._run_subprocess", fake_runner)
    bad = CliRunner().invoke(
        app,
        [
            "fleet-run",
            str(t1),
            str(t2),
            "--backend",
            "modal",
            "--out",
            str(tmp_path / "f1"),
            "--receipt",
            str(receipt),
        ],
    )
    assert bad.exit_code == 1
    data = json.loads(receipt.read_text(encoding="utf-8"))
    assert data["backend"] == "modal" and data["crashed"] == ["task-crash"]

    ok = CliRunner().invoke(
        app,
        [
            "fleet-run",
            str(t1),
            "--backend",
            "modal",
            "--out",
            str(tmp_path / "f2"),
            "--receipt",
            str(receipt),
        ],
    )
    assert ok.exit_code == 0, ok.output
    assert json.loads(receipt.read_text(encoding="utf-8"))["rewards"] == {"task-ok": 1.0}

