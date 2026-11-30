import asyncio
import shutil
from pathlib import Path

import pytest

from codekiln import mcp_server

SAMPLE = Path(__file__).resolve().parents[2] / "samples" / "click-parse-bool"


def test_list_and_integrity_on_shipped_samples() -> None:
    rows = mcp_server.list_packages(str(SAMPLE.parent))
    assert len(rows) == 5 and all(r["manifest_ok"] for r in rows)
    assert mcp_server.check_integrity(str(SAMPLE)) == {"package": "click-parse-bool", "manifest_ok": True}


def test_integrity_detects_tampering(tmp_path: Path) -> None:
    pkg = tmp_path / "pkg"
    shutil.copytree(SAMPLE, pkg)
    (pkg / "instruction.md").write_text("tampered", encoding="utf-8")
    assert mcp_server.check_integrity(str(pkg))["manifest_ok"] is False


def test_rejects_non_package(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not a task package"):
        mcp_server.check_integrity(str(tmp_path))


def test_server_registers_every_tool() -> None:
    pytest.importorskip("mcp")
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("t")
    for tool in (mcp_server.doctor, mcp_server.list_packages, mcp_server.check_integrity,
                 mcp_server.verify_package, mcp_server.plan_tasks):
        server.tool()(tool)
    names = {t.name for t in asyncio.run(server.list_tools())}
    assert names == {"doctor", "list_packages", "check_integrity", "verify_package", "plan_tasks"}


def test_plan_tasks_runs_the_real_planner_on_a_local_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    repo = tmp_path / "target"
    for rel, text in {"pkg/__init__.py": "", "pkg/core.py": "def add(a, b):\n    return a + b\n"}.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8", newline="\n")
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    monkeypatch.setenv("CODEKILN_DB_PATH", str(tmp_path / "k.sqlite"))
    monkeypatch.chdir(tmp_path)  # workspaces/ lands in the temp dir
    out = mcp_server.plan_tasks(str(repo), slots=2)
    assert out["run_id"] == 1 and len(out["base_commit"]) == 40 and out["new"] + out["existing"] >= 1


def test_verify_package_reports_only_what_the_gate_returned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from codekiln.states import State
    from codekiln.validation import verify as verify_mod

    seen: dict[str, object] = {}

    def fake_gate(task: Path, work: Path, *, runs: int, run: object) -> verify_mod.VerifyResult:
        seen["runs"] = runs
        return verify_mod.VerifyResult(task.name, State.STATE_C_ALL_PASS, "", ("t::a",), (), 3)

    monkeypatch.setattr(verify_mod, "verify_package", fake_gate)
    out = mcp_server.verify_package(str(SAMPLE), runs=2, work=str(tmp_path))
    assert out["ok"] is True and out["state"] == State.STATE_C_ALL_PASS.value and seen["runs"] == 2
    with pytest.raises(ValueError, match="not a task package"):
        mcp_server.verify_package(str(tmp_path))
