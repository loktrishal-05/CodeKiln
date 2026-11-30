import json
import subprocess
from pathlib import Path

from codekiln.evaluation.host_solver import (
    Grade,
    LLMSolver,
    SolveError,
    solve_package,
    source_files,
)
from codekiln.synthesis.llm_router import ModelConfig


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src" / "util.py").write_text("def existing() -> int:\n    return 1\n", encoding="utf-8", newline="\n")  # LF: edits refuse CRLF files
    (root / "tests" / "test_util.py").write_text("def test_x(): pass\n", encoding="utf-8")
    for cmd in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"]):
        subprocess.run(["git", *cmd], cwd=root, check=True, capture_output=True)
    return root


def _post(replies: list[str], seen: list[str]):  # type: ignore[no-untyped-def]
    it = iter(replies)

    def post(url: str, headers: dict[str, str], payload: dict[str, object]) -> dict[str, object]:
        seen.append(json.dumps(payload["messages"]))
        return {"choices": [{"message": {"content": next(it)}}]}

    return post


CFG = ModelConfig(base_url="http://x", api_key="k", model="m")
EDITS = json.dumps({"edits": [{"op": "append", "path": "src/util.py", "code": "def added() -> int:\n    return 2\n"}]})


def test_solver_never_shows_tests_and_builds_a_real_diff(tmp_path: Path) -> None:
    root, seen = _repo(tmp_path), []
    assert source_files(root) == ["src/util.py"]
    solver = LLMSolver(CFG, root, _post(['{"files": ["src/util.py"]}', EDITS], seen))
    diff = solver.solve("add `added()`")
    assert "+def added()" in diff and "diff --git a/src/util.py" in diff
    # The file listing never offers tests to read. (The pack names the repo's EXISTING tests, public at the
    # base commit; the hidden feature tests never reach the solver: solve() receives only instruction.md.)
    assert "tests/test_util.py" not in "".join(seen)


def test_bad_edits_get_one_repair_then_no_patch(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    solver = LLMSolver(CFG, root, _post(['{"files": ["src/util.py"]}', "not json", "still not json"], []))
    try:
        solver.solve("x")
    except SolveError as e:
        assert "no applicable edits" in str(e)
    else:
        raise AssertionError("expected SolveError")


def test_rate_comes_from_the_verifier_reward_only(tmp_path: Path) -> None:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "instruction.md").write_text("do it", encoding="utf-8")
    calls = iter([1.0, 0.5, 1.0])

    class Stub:
        n = 0

        def solve(self, instruction: str) -> str:
            Stub.n += 1
            if Stub.n == 4:
                raise SolveError("no edits")
            return "diff"

    res = solve_package(pkg, "m", Stub(), lambda d, w: Grade(next(calls)), tmp_path, attempts=4)
    assert [a.outcome for a in res.attempts] == ["passed", "failed", "passed", "no_patch"]
    d = res.to_dict()
    assert d["passed"] == 2 and d["solve_rate"] == 0.5 and d["mean_reward"] == 0.625


def test_blocked_and_crashed_grades_are_not_passes(tmp_path: Path) -> None:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "instruction.md").write_text("do it", encoding="utf-8")

    class Stub:
        def solve(self, instruction: str) -> str:
            return "diff"

    grades = iter([Grade(0.0, allowed=False), RuntimeError("docker down")])

    def grade(d: str, w: Path) -> Grade:
        g = next(grades)
        if isinstance(g, Exception):
            raise g
        return g

    res = solve_package(pkg, "m", Stub(), grade, tmp_path, attempts=2)
    assert [a.outcome for a in res.attempts] == ["blocked", "crashed"] and res.passed == 0
