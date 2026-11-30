"""Multi-stack Harbor task adapters (issue #53): python (click/pytest), node (zod/vitest), cpp (jsoncpp/ctest)."""
import json
import re
import shutil
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

from codekiln.packaging.harbor import PackageError
from codekiln.templates import render_template

_SHA = re.compile(r"[0-9a-f]{40}")
_REPO = re.compile(r"https://[\w.-]+(/[\w.-]+)+")


@dataclass(frozen=True)
class StackAdapter:
    stack: str
    default_license: str
    dockerfile_template: str
    test_script: str
    reward_script: str
    test_file_pattern: re.Pattern[str]


_PYTHON = StackAdapter(
    stack="python",
    default_license="BSD-3-Clause",
    dockerfile_template="harbor/Dockerfile.j2",
    test_script="test.sh",
    reward_script="reward.py",
    test_file_pattern=re.compile(r"test_[a-z0-9_]+\.py"),
)
_NODE = StackAdapter(
    stack="node",
    default_license="MIT",
    dockerfile_template="harbor/node.Dockerfile.j2",
    test_script="node_test.sh",
    reward_script="reward_junit.py",
    test_file_pattern=re.compile(r"[a-z0-9_.-]+\.(?:test|spec)\.[jt]s"),
)
_CPP = StackAdapter(
    stack="cpp",
    default_license="MIT",
    dockerfile_template="harbor/cpp.Dockerfile.j2",
    test_script="cpp_test.sh",
    reward_script="reward_junit.py",
    test_file_pattern=re.compile(r"(?:test_[a-z0-9_]+|[a-z0-9_]+_test)\.(?:cpp|cc)"),
)

_ADAPTERS: dict[str, StackAdapter] = {
    "python": _PYTHON,
    "click": _PYTHON,
    "node": _NODE,
    "typescript": _NODE,
    "zod": _NODE,
    "cpp": _CPP,
    "c++": _CPP,
    "jsoncpp": _CPP,
}


def get_adapter(stack: str) -> StackAdapter:
    adapter = _ADAPTERS.get(stack.strip().lower())
    if adapter is None:
        raise PackageError(f"unsupported Harbor stack adapter: {stack!r}")
    return adapter


def write_adapted_task(
    dst: Path,
    *,
    stack: str,
    instruction: str,
    reference_diff: str,
    feature_tests: dict[str, str],
    f2p: list[str],
    p2p: list[str],
    repo_url: str,
    base_commit: str,
    category: str,
    difficulty: str,
    license: str | None = None,
    python_version: str = "3.12",
    node_version: str = "22",
    pytest_version: str = "8.4.1",
) -> Path:
    """Emit a Harbor 0.25 task directory for PYTHON, NODE (zod), or CPP (jsoncpp)."""
    adapter = get_adapter(stack)
    if not _SHA.fullmatch(base_commit):
        raise PackageError(f"base_commit must be a full 40-char sha, got {base_commit!r}")
    if not _REPO.fullmatch(repo_url):
        raise PackageError(f"unsupported repo url {repo_url!r}")
    if not re.fullmatch(r"3\.\d+", python_version):
        raise PackageError(f"bad python version {python_version!r}")
    if not re.fullmatch(r"\d+", node_version):
        raise PackageError(f"bad node version {node_version!r}")
    if not feature_tests:
        raise PackageError("a task needs at least one feature test file")
    if bad := [n for n in feature_tests if not adapter.test_file_pattern.fullmatch(n)]:
        raise PackageError(f"invalid feature test filenames for {adapter.stack}: {bad}")
    if not f2p:
        raise PackageError("a task needs at least one fail_to_pass test")
    if overlap := set(f2p) & set(p2p):
        raise PackageError(f"ids in both fail_to_pass and pass_to_pass: {sorted(overlap)}")

    if dst.exists():
        shutil.rmtree(dst)
    for sub in ("environment", "solution", "tests/feature"):
        (dst / sub).mkdir(parents=True)

    ctx = {
        "repo_url": repo_url,
        "base_commit": base_commit,
        "license": license or adapter.default_license,
        "category": category,
        "difficulty": difficulty,
        "python_version": python_version,
        "node_version": node_version,
        "pytest_version": pytest_version,
    }
    (dst / "task.toml").write_text(
        render_template("harbor/task.toml.j2", **ctx), encoding="utf-8", newline="\n"
    )
    (dst / "environment" / "Dockerfile").write_text(
        render_template(adapter.dockerfile_template, **ctx), encoding="utf-8", newline="\n"
    )
    (dst / "instruction.md").write_text(instruction, encoding="utf-8", newline="\n")
    (dst / "solution" / "reference.diff").write_text(
        reference_diff, encoding="utf-8", newline="\n"
    )

    tpl = files("codekiln.templates").joinpath("harbor")
    for src_name, dst_rel in (
        ("solve.sh", Path("solution") / "solve.sh"),
        (adapter.test_script, Path("tests") / "test.sh"),
        (adapter.reward_script, Path("tests") / "reward.py"),
    ):
        p = dst / dst_rel
        p.write_text(tpl.joinpath(src_name).read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
        p.chmod(0o755)

    for name, src in feature_tests.items():
        (dst / "tests" / "feature" / name).write_text(src, encoding="utf-8", newline="\n")
    (dst / "tests" / "fail_to_pass.json").write_text(
        json.dumps(sorted(f2p), indent=1), encoding="utf-8", newline="\n"
    )
    (dst / "tests" / "pass_to_pass.json").write_text(
        json.dumps(sorted(p2p), indent=1), encoding="utf-8", newline="\n"
    )
    return dst

