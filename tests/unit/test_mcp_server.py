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
