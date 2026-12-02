"""Turn one real feature commit into a draft FeatureSpec (the first step of the PR-to-benchmark loop).

The commit's parent is the base. The non-test changes become the reference diff; the test files it adds or
extends become the feature tests; the test functions it adds become the fail-to-pass set. Nothing here claims
the task is valid: whether those tests fail on the base and pass with the diff is decided by the Harbor gate
(`codekiln verify`), never by this draft. The instruction is built from the commit message and test names, so
a person or the spec-revision loop should read it before the task is used.

This is for repositories whose history you own (private or your own product): a feature already merged
upstream in a public project is exactly what the contamination firewall rejects.
"""
import ast
import os
import re
import subprocess
from pathlib import Path

from codekiln.synthesis.models import FeatureSpec, SynthesisError, from_dict, validate
from codekiln.synthesis.rtm import defined_nodes, require_ok

_TESTISH = re.compile(r"(^|/)tests?/|(^|/)test_[^/]*\.py$")
_TEST_FILE = re.compile(r"^tests/(test_[A-Za-z0-9_]+\.py)$")
_SLUG_BAD = re.compile(r"[^a-z0-9]+")
_NO_HOOKS = ["-c", "core.hooksPath=" + os.devnull,
             "-c", "core.quotepath=off", "-c", "core.autocrlf=false"]


def _git(repo: Path, *args: str, check: bool = True) -> str:
    r = subprocess.run(
        ["git", *_NO_HOOKS, *args], cwd=repo, capture_output=True, text=True, encoding="utf-8", check=False
    )
    if r.returncode and check:
        raise SynthesisError(f"git {args[0]} failed: {r.stderr.strip()}")
    return r.stdout if not r.returncode else ""


def _slug(subject: str, sha: str) -> str:
    s = _SLUG_BAD.sub("-", subject.lower()).strip("-")[:40].strip("-")
    return s or f"commit-{sha[:7]}"


def _level(added_lines: int) -> str:
    return "L1" if added_lines < 30 else "L2" if added_lines < 120 else "L3"


def _statements(source: str, name: str) -> dict[str, str]:
    """Test node (without the file prefix) -> one line saying what it checks (docstring, else its name)."""
    out: dict[str, str] = {}
    for top in ast.parse(source).body:
        scopes = [(top.name + "::", top.body)] if isinstance(top, ast.ClassDef) else [("", [top])]
        for prefix, body in scopes:
            for fn in body:
                if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) and fn.name.startswith("test"):
                    doc = (ast.get_docstring(fn) or "").strip().splitlines()
                    out[f"tests/{name}::{prefix}{fn.name}"] = (
                        doc[0] if doc else fn.name.removeprefix("test_").replace("_", " ").strip()
                    )
    return out


def draft_spec(repo: Path, commit: str) -> FeatureSpec:
    """A validated FeatureSpec drafted from COMMIT in REPO, or SynthesisError saying what does not fit."""
    sha = _git(repo, "rev-parse", "--verify", f"{commit}^{{commit}}").strip()
    parents = _git(repo, "rev-list", "--parents", "-n", "1", sha).split()[1:]
    if not parents:
        raise SynthesisError("the root commit has no parent to use as the base")
    base = parents[0]  # a merge commit: its first parent, so the whole PR is the change

    changed = [line.split("\t") for line in
               _git(repo, "diff", "--name-status", "--no-renames", base, sha).splitlines()]
    if deleted := [p[1] for p in changed if p[0] == "D"]:
        raise SynthesisError(f"a feature task is additive but this commit deletes {deleted}")
    paths = [p[1] for p in changed]
    tests = [p for p in paths if _TESTISH.search(p)]
    if odd := [p for p in tests if not _TEST_FILE.match(p)]:
        raise SynthesisError(f"test files must be tests/test_*.py at the top level; found {odd}")
    source = [p for p in paths if p not in tests]
    if not source or not tests:
        raise SynthesisError("the commit needs both source changes and test changes to become a task")

    ref = _git(repo, "diff", "--no-color", "--no-ext-diff", "--no-renames", base, sha, "--", *source)
    feature_tests: dict[str, str] = {}
    statements: dict[str, str] = {}
    old_nodes: set[str] = set()
    for p in tests:
        name = p.removeprefix("tests/")
        text = _git(repo, "show", f"{sha}:{p}")
        before = _git(repo, "show", f"{base}:{p}", check=False)
        feature_tests[name] = text
        statements |= _statements(text, name)
        if before:
            old_nodes |= defined_nodes({name: before})
    f2p = tuple(sorted(n for n in defined_nodes(feature_tests) if n not in old_nodes))
    if not f2p:
        raise SynthesisError("the commit adds no test functions, so there is nothing to fail before the change")

    subject = _git(repo, "log", "-1", "--format=%s", sha).strip()
    body = _git(repo, "log", "-1", "--format=%b", sha).strip()
    reqs = [{"id": f"REQ-{i}", "statement": statements.get(n, n), "tests": [n]} for i, n in enumerate(f2p, 1)]
    instruction = (f"# {subject}\n\n" + (body + "\n\n" if body else "") + "## Requirements\n"
                   + "".join(f"- {r['id']}: {r['statement']}\n" for r in reqs))
    added = sum(1 for line in ref.splitlines() if line.startswith("+") and not line.startswith("+++"))
    spec = from_dict({
        "task": _slug(subject, sha), "category": "core_logic", "difficulty": _level(added),
        "instruction": instruction, "reference_diff": ref, "feature_tests": feature_tests,
        "f2p": list(f2p), "requirements": reqs,
    })
    validate(spec)
    require_ok(spec)
    return spec


def base_of(repo: Path, commit: str) -> str:
    """The first parent of COMMIT: the base commit the task is built on."""
    return _git(repo, "rev-parse", "--verify", f"{commit}^1").strip()


def new_commits(repo: Path, since: str | None, branch: str = "HEAD") -> list[str]:
    """First-parent commits on BRANCH after SINCE (oldest first); with no SINCE, just the tip."""
    if since is None:
        return [_git(repo, "rev-parse", "--verify", f"{branch}^{{commit}}").strip()]
    shas = _git(repo, "rev-list", "--first-parent", "--reverse", f"{since}..{branch}").split()
    return shas
