import json
import re
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from codekiln.cli import app
from codekiln.synthesis.from_commit import draft_spec
from codekiln.synthesis.models import SynthesisError

LIB = "def existing() -> int:\n    return 1\n"
TESTS = "from lib import existing\n\n\ndef test_existing():\n    assert existing() == 1\n"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *args],
        cwd=root, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _put(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "r"
    root.mkdir()
    _git(root, "init", "-q")
    _put(root, "lib.py", LIB)
    _put(root, "tests/test_lib.py", TESTS)
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    return root


def _feature(root: Path) -> str:
    _put(root, "lib.py", LIB + "\n\ndef shout(s: str) -> str:\n    return s.upper() + '!'\n")
    _put(root, "tests/test_lib.py", TESTS + '\n\ndef test_shout():\n    """shout upper-cases and adds a bang"""\n'
         "    from lib import shout\n\n    assert shout('a') == 'A!'\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "Add shout helper", "-m", "Upper-cases text and appends a bang.")
    return _git(root, "rev-parse", "HEAD")


def test_drafts_spec_from_a_real_commit(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = draft_spec(root, _feature(root))
    assert spec.task == "add-shout-helper"
    assert spec.f2p == ("tests/test_lib.py::test_shout",)  # the old test is not fail-to-pass
    assert "+def shout" in spec.reference_diff and "tests/" not in spec.reference_diff
    assert "REQ-1: shout upper-cases and adds a bang" in spec.instruction
    assert "Upper-cases text and appends a bang." in spec.instruction
    assert spec.difficulty == "L1"


def test_commit_without_new_tests_or_with_deletions_is_refused(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _put(root, "lib.py", LIB + "\n\ndef more() -> int:\n    return 2\n")
    _git(root, "commit", "-qam", "no tests")
    with pytest.raises(SynthesisError, match="source changes and test changes"):
        draft_spec(root, "HEAD")
    (root / "lib.py").unlink()
    _git(root, "commit", "-qam", "delete")
    with pytest.raises(SynthesisError, match="additive"):
        draft_spec(root, "HEAD")


def test_root_commit_and_nested_tests_are_refused(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    with pytest.raises(SynthesisError, match="root commit"):
        draft_spec(root, "HEAD")
    _put(root, "lib.py", LIB + "\n\ndef x() -> int:\n    return 3\n")
    _put(root, "tests/unit/test_x.py", "def test_x():\n    assert True\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "nested")
    with pytest.raises(SynthesisError, match="top level"):
        draft_spec(root, "HEAD")


def test_cli_stages_a_package_ready_for_verify(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    sha = _feature(root)
    res = CliRunner().invoke(app, ["from-commit", str(root), sha, "--out", str(tmp_path / "stage"),
                                   "--repo-url", "https://example.com/r.git"])
    assert res.exit_code == 0, res.output
    task = tmp_path / "stage" / "add-shout-helper"
    assert (task / "instruction.md").is_file() and (task / "task.toml").is_file()
    assert json.loads((task / "tests" / "fail_to_pass.json").read_text(encoding="utf-8")) == [
        "tests/test_lib.py::test_shout"]
    base = _git(root, "rev-parse", f"{sha}^1")
    assert base in (task / "task.toml").read_text(encoding="utf-8")


def test_cli_stages_local_repo_without_remote_origin(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    sha = _feature(root)
    res = CliRunner().invoke(app, ["from-commit", str(root), sha, "--out", str(tmp_path / "stage")])
    assert res.exit_code == 0, res.output
    task = tmp_path / "stage" / "add-shout-helper"
    assert (task / "environment" / "base" / "lib.py").is_file()
    assert not (task / "environment" / "base" / ".git").exists()
    assert "COPY base/ ." in (task / "environment" / "Dockerfile").read_text(encoding="utf-8")
    assert "local://r" in (task / "task.toml").read_text(encoding="utf-8")


def test_watch_stages_new_commits_once_and_skips_non_features(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    out = tmp_path / "stage"
    cli = lambda: CliRunner().invoke(app, ["watch", str(root), "--out", str(out)])
    first = cli()  # no cursor yet: only the tip (the base commit, not a feature) is looked at
    assert first.exit_code == 0 and "skipped" in first.output and not (out / "add-shout-helper").exists()
    _feature(root)
    _put(root, "README.md", "docs only\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "Docs")
    res = cli()
    assert res.exit_code == 0 and "staged add-shout-helper" in res.output and "Docs" not in res.output
    assert "2 new commit(s), 1 staged" in res.output
    again = cli()  # cursor advanced: nothing to do
    assert "0 new commit(s), 0 staged" in again.output


def test_polish_keeps_gated_rewrite_and_falls_back_on_a_bad_one(tmp_path: Path) -> None:
    from codekiln.synthesis.polish import polish_instruction

    spec = draft_spec(root := _repo(tmp_path), _feature(root))
    good = "```markdown\n# Add shout\n\nAdd `shout` to lib.\n\n- REQ-1: shout upper-cases and adds a bang\n```"
    out, kept = polish_instruction(spec, lambda m: good)
    assert kept is None and out.instruction.startswith("# Add shout") and out.f2p == spec.f2p
    out, kept = polish_instruction(spec, lambda m: "Just make it shout.")  # drops REQ-1
    assert out is spec and kept and "REQ-1" in kept


def test_polish_refuses_a_remote_model_host_without_allow_egress(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    sha = _feature(root)
    monkeypatch.setenv("CODEKILN_LLM_API_KEY", "k")
    monkeypatch.setenv("CODEKILN_LLM_BASE_URL", "https://llm.example.com/v1")
    monkeypatch.setenv("CODEKILN_LLM_MODEL", "m")
    res = CliRunner().invoke(app, ["from-commit", str(root), sha, "--out", str(tmp_path / "s"), "--polish"])
    assert res.exit_code == 2 and re.search(r"llm\.example\.com", res.output)
