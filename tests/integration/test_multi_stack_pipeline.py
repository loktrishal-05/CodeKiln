"""Integration tests across ingestion, profiling, templates, Harbor packaging, reward, and fleet."""
import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from codekiln.db import connect
from codekiln.ingestion.env_bootstrap import render_dockerfile
from codekiln.ingestion.profiler import profile_repo
from codekiln.ingestion.repo_loader import load_repo
from codekiln.packaging.adapters import write_adapted_task
from codekiln.packaging.harbor import write_task
from codekiln.packaging.packager import PackageSpec, promote, verify_manifest
from codekiln.packaging.scrubber import audit_task
from codekiln.pipeline import run_pipeline
from codekiln.validation.cloud_fleet import FleetConfig, build_harbor_command
from codekiln.validation.verifier_sandbox import validate_agent_diff


def _git_commit_all(repo: Path, message: str = "init") -> str:
    cfg = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
    subprocess.run(["git", *cfg, "init", "-q"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", *cfg, "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", *cfg, "commit", "-q", "-m", message], cwd=repo, check=True, capture_output=True
    )
    res = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    )
    return res.stdout.strip()


def _bash_works() -> bool:
    """False on a Windows runner whose `bash` is the WSL stub with no distro installed."""
    try:
        return subprocess.run(["bash", "-c", "true"], capture_output=True, check=False).returncode == 0
    except OSError:
        return False


@pytest.mark.parametrize(
    ("stack_key", "repo_url", "test_file", "f2p_id", "p2p_id", "diff_file"),
    [
        (
            "zod",
            "https://github.com/colinhacks/zod",
            "strict_keys.test.ts",
            "strict_keys.test.ts::rejects unknown keys",
            "object.test.ts::parses valid object",
            "src/types.ts",
        ),
        (
            "jsoncpp",
            "https://github.com/open-source-parsers/jsoncpp",
            "test_strict_comments.cpp",
            "test_strict_comments::rejects trailing comment",
            "jsoncpp_test::parses array",
            "src/lib_json/json_reader.cpp",
        ),
    ],
)
def test_ingest_profile_render_package_and_grade_multi_stack(
    tmp_path: Path,
    stack_key: str,
    repo_url: str,
    test_file: str,
    f2p_id: str,
    p2p_id: str,
    diff_file: str,
) -> None:
    src = tmp_path / f"src-{stack_key}"
    src.mkdir()
    if stack_key == "zod":
        (src / ".nvmrc").write_text("22\n", encoding="utf-8")
        (src / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
        (src / "package.json").write_text(
            json.dumps({"name": "zod", "devDependencies": {"vitest": "^2.1.0"}}),
            encoding="utf-8",
        )
        (src / "src").mkdir()
        (src / "src" / "types.ts").write_text("export const ok = true;\n", encoding="utf-8")
        expected_stack, expected_base = "node", "FROM node:22-slim"
    else:
        (src / "CMakeLists.txt").write_text(
            "cmake_minimum_required(VERSION 3.16)\nproject(jsoncpp)\nenable_testing()\n",
            encoding="utf-8",
        )
        (src / "src" / "lib_json").mkdir(parents=True)
        (src / "src" / "lib_json" / "json_reader.cpp").write_text("int main(){return 0;}\n", encoding="utf-8")
        expected_stack, expected_base = "cpp", "FROM debian:trixie-slim"

    commit = _git_commit_all(src)
    dest = tmp_path / f"ws-{stack_key}"
    pinned = load_repo(str(src), dest)
    assert pinned == commit and len(pinned) == 40

    prof = profile_repo(dest)
    assert prof.stack == expected_stack
    bootstrap_df = render_dockerfile(prof)
    assert expected_base in bootstrap_df and "USER codekiln" in bootstrap_df

    pkg = write_adapted_task(
        tmp_path / f"pkg-{stack_key}",
        stack=stack_key,
        instruction=f"# Add {stack_key} feature\nREQ-1: implement feature.\n",
        reference_diff=f"diff --git a/{diff_file} b/{diff_file}\n--- a/{diff_file}\n+++ b/{diff_file}\n@@ -1 +1 @@\n-old\n+new\n",
        feature_tests={test_file: "// feature test\n"},
        f2p=[f2p_id],
        p2p=[p2p_id],
        repo_url=repo_url,
        base_commit=pinned,
        category="validation",
        difficulty="L2",
    )
    assert tomllib.loads((pkg / "task.toml").read_text())["environment"]["network_mode"] == "no-network"

    for script in (pkg / "tests" / "test.sh", pkg / "solution" / "solve.sh") if _bash_works() else ():
        res = subprocess.run(  # script on stdin: a Windows path means nothing to a WSL/Git bash
            ["bash", "-n"], input=script.read_bytes(), capture_output=True, check=False
        )
        assert res.returncode == 0, res.stderr.decode()

    # Run the real emitted reward.py script on JUnit XML outputs (fail -> 0.0, pass -> 1.0).
    vout = tmp_path / f"vout-{stack_key}"
    vout.mkdir()
    cls, name = f2p_id.split("::", 1)
    pcls, pname = p2p_id.split("::", 1)
    junit = vout / "junit.xml"
    junit.write_text(
        f'<testsuites><testsuite><testcase classname="{pcls}" name="{pname}"/>'
        f'<testcase classname="{cls}" name="{name}"><failure message="missing"/></testcase>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    subprocess.run(
        [
            sys.executable,
            str(pkg / "tests" / "reward.py"),
            str(junit),
            str(pkg / "tests" / "fail_to_pass.json"),
            str(pkg / "tests" / "pass_to_pass.json"),
            str(vout),
        ],
        check=True,
    )
    assert (vout / "reward.txt").read_text(encoding="utf-8") == "0.0"

    junit.write_text(
        f'<testsuites><testsuite><testcase classname="{pcls}" name="{pname}"/>'
        f'<testcase classname="{cls}" name="{name}"/></testsuite></testsuites>',
        encoding="utf-8",
    )
    subprocess.run(
        [
            sys.executable,
            str(pkg / "tests" / "reward.py"),
            str(junit),
            str(pkg / "tests" / "fail_to_pass.json"),
            str(pkg / "tests" / "pass_to_pass.json"),
            str(vout),
        ],
        check=True,
    )
    assert (vout / "reward.txt").read_text(encoding="utf-8") == "1.0"

    clean_diff = (pkg / "solution" / "reference.diff").read_text(encoding="utf-8")
    assert validate_agent_diff(clean_diff) is None
    assert validate_agent_diff(
        "diff --git a/tests/evil.py b/tests/evil.py\n--- a/tests/evil.py\n+++ b/tests/evil.py\n@@ -1 +1 @@\n-a\n+b\n"
    ) is not None

    cmd = build_harbor_command(pkg, tmp_path / "fleet", agent="oracle", config=FleetConfig(backend="modal"))
    assert "--env" in cmd and "modal" in cmd


def test_python_pipeline_scrub_and_promote_integration(tmp_path: Path) -> None:
    src = tmp_path / "pyrepo"
    (src / "src" / "pkg").mkdir(parents=True)
    (src / "tests").mkdir()
    (src / "pyproject.toml").write_text('[project]\nname = "pkg"\nrequires-python = ">=3.12"\n', encoding="utf-8")
    (src / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (src / "src" / "pkg" / "core.py").write_text("def greet(name: str) -> str:\n    return name\n", encoding="utf-8")
    (src / "tests" / "test_core.py").write_text("from pkg.core import greet\ndef test_g(): assert greet('a') == 'a'\n", encoding="utf-8")
    commit = _git_commit_all(src)

    con = connect(":memory:")
    summary = run_pipeline(str(src), slots=1, con=con, workdir=tmp_path / "ws")
    assert summary.base_commit == commit and summary.new == 1
    prof = profile_repo(summary.workspace)
    assert prof.stack == "python" and prof.test_runner == "pytest"
    assert "USER codekiln" in render_dockerfile(prof)

    staged = write_task(
        tmp_path / "staging" / "pkg-greet-upper",
        instruction="# Add upper\nREQ-1: update `greet`.\n",
        reference_diff="diff --git a/src/pkg/core.py b/src/pkg/core.py\n--- a/src/pkg/core.py\n+++ b/src/pkg/core.py\n@@ -1,2 +1,2 @@\n def greet(name: str) -> str:\n-    return name\n+    return name.upper()\n",
        feature_tests={"test_upper.py": "from pkg.core import greet\ndef test_u(): assert greet('a') == 'A'\n"},
        f2p=["tests/test_upper.py::test_u"],
        p2p=["tests/test_core.py::test_g"],
        repo_url="https://github.com/pallets/click",
        base_commit=commit,
        category="core_logic",
        difficulty="L1",
    )
    audit = audit_task(staged)
    assert audit.ok, audit.reasons
    promoted = promote(
        staged,
        tmp_path / "packages" / "pkg-greet-upper",
        PackageSpec("pkg-greet-upper", "codekiln", 0.0, True),
        audit,
    )
    assert verify_manifest(promoted)
    assert (promoted / "security_audit.json").is_file()
    assert (promoted / "generation_receipt.json").is_file()
