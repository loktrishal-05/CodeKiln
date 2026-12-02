import importlib.util
import json
import sys
import tomllib
from pathlib import Path

import pytest

from codekiln.ingestion.env_bootstrap import render_dockerfile
from codekiln.ingestion.profiler import ProfileError, profile_repo
from codekiln.packaging.adapters import get_adapter, write_adapted_task
from codekiln.packaging.harbor import PackageError

SHA = "0123456789abcdef0123456789abcdef01234567"
_spec = importlib.util.spec_from_file_location(
    "reward_junit",
    Path(__file__).parents[2] / "src/codekiln/templates/harbor/reward_junit.py",
)
assert _spec and _spec.loader
reward_junit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reward_junit)


def test_profile_node_zod_vitest_and_dockerfile(tmp_path: Path) -> None:
    (tmp_path / ".nvmrc").write_text("v22.11.0\n", encoding="utf-8")
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "name": "zod",
                "scripts": {"test": "vitest run"},
                "devDependencies": {"vitest": "^2.1.0"},
            }
        ),
        encoding="utf-8",
    )
    p = profile_repo(tmp_path)
    assert p.stack == "node"
    assert p.node_version == "22"
    assert p.package_manager == "pnpm"
    assert p.test_runner == "vitest"
    assert p.test_command == ("npx", "vitest", "run")
    assert "pnpm install --frozen-lockfile" in p.install_commands

    df = render_dockerfile(p)
    assert "FROM node:22-slim" in df
    assert "USER codekiln" in df
    assert "corepack enable" in df
    assert "RUN pnpm install --frozen-lockfile" in df


def test_profile_invalid_package_json_raises(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ProfileError, match="invalid package.json"):
        profile_repo(tmp_path)


def test_profile_cpp_jsoncpp_ctest_and_dockerfile(tmp_path: Path) -> None:
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.16)\nproject(jsoncpp)\nenable_testing()\nadd_test(NAME json_test COMMAND json_test)\n",
        encoding="utf-8",
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "reader.cpp").write_text("int main() { return 0; }\n", encoding="utf-8")

    p = profile_repo(tmp_path)
    assert p.stack == "cpp"
    assert p.package_manager == "cmake"
    assert p.test_runner == "ctest"
    assert p.test_command == ("ctest", "--test-dir", "build", "--output-on-failure")

    df = render_dockerfile(p)
    assert "FROM debian:trixie-slim" in df
    assert "USER codekiln" in df
    assert "cmake -B build" in df


def test_reward_junit_parses_vitest_and_ctest_xml(tmp_path: Path) -> None:
    xml = """<testsuites>
  <testsuite name="zod.test.ts">
    <testcase classname="zod.test.ts" name="parses strict schema"/>
    <testcase classname="zod.test.ts" name="new feature one"/>
    <testcase classname="zod.test.ts" name="new feature two"><failure message="boom"/></testcase>
    <testcase classname="zod.test.ts" name="skipped case"><skipped/></testcase>
  </testsuite>
</testsuites>"""
    junit = tmp_path / "junit.xml"
    f2p = tmp_path / "f2p.json"
    p2p = tmp_path / "p2p.json"
    junit.write_text(xml, encoding="utf-8")
    f2p.write_text(
        json.dumps(["zod.test.ts::new feature one", "zod.test.ts::new feature two"]),
        encoding="utf-8",
    )
    p2p.write_text(json.dumps(["zod.test.ts::parses strict schema"]), encoding="utf-8")

    reward_junit.main(str(junit), str(f2p), str(p2p), str(tmp_path))
    assert (tmp_path / "reward.txt").read_text(encoding="utf-8") == "0.5"
    results = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert results["zod.test.ts::parses strict schema"] == "passed"
    assert results["zod.test.ts::new feature two"] == "failed"
    assert results["zod.test.ts::skipped case"] == "skipped"

    # Regression in P2P forces reward to 0.0
    p2p.write_text(json.dumps(["zod.test.ts::new feature two"]), encoding="utf-8")
    reward_junit.main(str(junit), str(f2p), str(p2p), str(tmp_path))
    assert (tmp_path / "reward.txt").read_text(encoding="utf-8") == "0.0"

    # Multiple JUnit XML files (e.g. P2P suite + separate CTest feature suite) and missing F2P
    feat_xml = tmp_path / "feature_junit.xml"
    feat_xml.write_text(
        '<testsuite><testcase classname="test_feat" name="test_feat"/></testsuite>',
        encoding="utf-8",
    )
    f2p.write_text(json.dumps(["test_feat::test_feat", "test_missing::missing"]), encoding="utf-8")
    p2p.write_text(json.dumps(["zod.test.ts::parses strict schema"]), encoding="utf-8")
    reward_junit.main(str(junit), str(feat_xml), str(f2p), str(p2p), str(tmp_path))
    assert (tmp_path / "reward.txt").read_text(encoding="utf-8") == "0.5"
    merged = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert merged["test_missing::missing"] == "failed"

    # Bare CTest test IDs (without 'classname::') resolve when CTest emits classname == name
    f2p.write_text(json.dumps(["test_feat"]), encoding="utf-8")
    p2p.write_text(json.dumps(["jsoncpp_test"]), encoding="utf-8")
    ctest_xml = tmp_path / "ctest.xml"
    ctest_xml.write_text(
        '<testsuite><testcase classname="jsoncpp_test" name="jsoncpp_test"/></testsuite>',
        encoding="utf-8",
    )
    reward_junit.main(str(ctest_xml), str(feat_xml), str(f2p), str(p2p), str(tmp_path))
    assert (tmp_path / "reward.txt").read_text(encoding="utf-8") == "1.0"


def test_write_adapted_task_for_zod_and_jsoncpp(tmp_path: Path) -> None:
    zod_dir = write_adapted_task(
        tmp_path / "zod-strict-object",
        stack="zod",
        instruction="# Add strictKeys\nREQ-1: implement `strictKeys`.\n",
        reference_diff="diff --git a/src/index.ts b/src/index.ts\n",
        feature_tests={"strict_keys.test.ts": "test('ok', () => {})\n"},
        f2p=["strict_keys.test.ts::ok"],
        p2p=["object.test.ts::basic"],
        repo_url="https://github.com/colinhacks/zod",
        base_commit=SHA,
        category="validation",
        difficulty="L2",
    )
    assert tomllib.loads((zod_dir / "task.toml").read_text())["metadata"]["license"] == "MIT"
    assert "FROM node:22-slim" in (zod_dir / "environment" / "Dockerfile").read_text()
    assert "npx vitest run" in (zod_dir / "tests" / "test.sh").read_text()
    assert "parse_junit" in (zod_dir / "tests" / "reward.py").read_text()
    if sys.platform != "win32":
        assert (zod_dir / "tests" / "test.sh").stat().st_mode & 0o111

    cpp_dir = write_adapted_task(
        tmp_path / "jsoncpp-comment-mode",
        stack="jsoncpp",
        instruction="# Add strictComments\nREQ-1: implement `strictComments`.\n",
        reference_diff="diff --git a/src/lib_json/json_reader.cpp b/src/lib_json/json_reader.cpp\n",
        feature_tests={"test_strict_comments.cpp": "int main() { return 0; }\n"},
        f2p=["test_strict_comments::ok"],
        p2p=[],
        repo_url="https://github.com/open-source-parsers/jsoncpp",
        base_commit=SHA,
        category="core_logic",
        difficulty="L2",
    )
    assert "FROM debian:trixie-slim" in (cpp_dir / "environment" / "Dockerfile").read_text()
    assert "ctest --test-dir build" in (cpp_dir / "tests" / "test.sh").read_text()
    assert (cpp_dir / "tests" / "feature" / "test_strict_comments.cpp").is_file()

    with pytest.raises(PackageError, match="unsupported Harbor stack adapter"):
        get_adapter("rust")
    with pytest.raises(PackageError, match="invalid feature test filenames"):
        write_adapted_task(
            tmp_path / "bad",
            stack="zod",
            instruction="# x\n",
            reference_diff="diff",
            feature_tests={"bad.py": ""},
            f2p=["bad.py::x"],
            p2p=[],
            repo_url="https://github.com/colinhacks/zod",
            base_commit=SHA,
            category="validation",
            difficulty="L1",
        )

