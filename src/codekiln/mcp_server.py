"""MCP server: lets an editor agent (Claude Code, Cursor, VS Code) drive CodeKiln.

Agents propose, code decides: every tool returns what the manifest check, the planner or a Harbor
run reported. No tool lets the calling model assert that a package passed.
"""
import tomllib
from pathlib import Path
from typing import Any

from codekiln.config import Settings
from codekiln.doctor import run_checks
from codekiln.packaging.packager import verify_manifest


def _package(path: str) -> Path:
    p = Path(path).resolve()
    if not (p / "task.toml").is_file():
        raise ValueError(f"{path} is not a task package (no task.toml)")
    return p


def doctor() -> list[dict[str, Any]]:
    """Is this machine ready? Each check with its exact fix."""
    return [
        {"check": c.name, "ok": c.ok, "required": c.required, "detail": c.detail}
        for c in run_checks(Settings().llm_api_key)
    ]


def list_packages(root: str = "samples") -> list[dict[str, Any]]:
    """Task packages under ROOT with category, difficulty, base commit and manifest integrity."""
    out = []
    for toml in sorted(Path(root).glob("*/task.toml")):
        meta = tomllib.loads(toml.read_text(encoding="utf-8")).get("metadata", {})
        out.append({
            "package": toml.parent.name,
            "category": meta.get("category"),
            "difficulty": meta.get("difficulty"),
            "base_commit": meta.get("base_commit"),
            "manifest_ok": verify_manifest(toml.parent),
        })
    return out


def check_integrity(package: str) -> dict[str, Any]:
    """Byte-for-byte check of PACKAGE against its SHA-256 manifest (no Docker needed)."""
    p = _package(package)
    return {"package": p.name, "manifest_ok": verify_manifest(p)}


def verify_package(package: str, runs: int = 1, work: str = "runs/mcp-verify") -> dict[str, Any]:
    """Run the 3-state Harbor gate on PACKAGE (nop must score 0.0, oracle 1.0). Needs Docker and Harbor."""
    from codekiln.validation import harbor_runner
    from codekiln.validation.verify import verify_package as gate

    p = _package(package)
    result = gate(p, Path(work), runs=runs, run=lambda t, o, a: harbor_runner.run(t, o, a, 4))
    return {"package": p.name, "ok": result.ok, "state": result.state.value, "reason": result.reason,
            "p2p_tests": len(result.p2p), "quarantined": list(result.quarantined), "trials": result.trials}


def plan_tasks(repo: str, commit: str | None = None, slots: int = 6) -> dict[str, Any]:
    """Plan feature-task candidates for REPO (git URL or directory). No model, no Docker; writes the ledger."""
    from codekiln.db import connect
    from codekiln.pipeline import run_pipeline

    s = run_pipeline(repo, slots, connect(Settings().db_path), Path("workspaces"), commit=commit)
    return {"run_id": s.run_id, "base_commit": s.base_commit, "new": s.new, "existing": s.existing}


def serve() -> None:
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("codekiln")
    for tool in (doctor, list_packages, check_integrity, verify_package, plan_tasks):
        server.tool()(tool)
    server.run()
