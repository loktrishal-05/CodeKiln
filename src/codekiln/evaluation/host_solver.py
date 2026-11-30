"""Host-side solver: measured solve rates without a provider key inside any container.

Harbor's named agents run inside the task container and would need the key there. Here the model runs on the
host, sees only `instruction.md` and the repo at the base commit (never tests or the reference), and answers
with edits; code builds the diff and the hardened verifier container grades it. The reward decides, never the
model. One shot with a file-picking step is a weaker solver than an agent loop, so a rate is a LOWER BOUND.
"""
import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol

from codekiln.synthesis.edits import AGENT_MAX_TOKENS, EDITS_FORMAT, diff_from_reply
from codekiln.synthesis.llm_router import ModelConfig, Post, RouterError, complete, http_post
from codekiln.synthesis.models import SynthesisError
from codekiln.synthesis.scout import context_pack

SYSTEM = (
    "You are a software engineer implementing one feature in an existing Python repository from its written "
    "requirements. The tests are hidden. Implement exactly what the requirements say, with the names, "
    "signatures and error types they give."
)
MAX_FILES = 4
LISTING_LIMIT = 150
NOT_SOURCE = ("tests/", "test/", "docs/", "examples/", "scripts/", ".github/")


class SolveError(ValueError):
    """The solver could not produce a patch (counted as a failed attempt, not a crash)."""


class Solver(Protocol):
    def solve(self, instruction: str) -> str:
        """A unified diff for INSTRUCTION; raises SolveError when none could be built."""
        ...


@dataclass(frozen=True)
class Grade:
    reward: float | None
    allowed: bool = True


Grader = Callable[[str, Path], Grade]  # (diff, work dir) -> Grade


def source_files(root: Path) -> list[str]:
    """Python source paths in the checkout the solver may read: no tests, docs or CI."""
    out = subprocess.run(
        ["git", "ls-files", "*.py"], cwd=root, capture_output=True, text=True, check=False
    ).stdout.splitlines()
    return [p for p in out if not p.startswith(NOT_SOURCE)][:LISTING_LIMIT]


class LLMSolver:
    """Two completions: pick the files to read, then send edits anchored on their real symbols."""

    def __init__(self, config: ModelConfig, workspace: Path, post: Post | None = None) -> None:
        self._config = replace(config, max_tokens=min(config.max_tokens, AGENT_MAX_TOKENS))
        self._root = workspace
        self._post = post or http_post

    def _ask(self, messages: list[dict[str, str]]) -> str:
        try:
            return complete(self._config, messages, self._post)
        except RouterError as e:
            raise SolveError(f"model call failed: {e}") from e

    def solve(self, instruction: str) -> str:
        listing = "\n".join(source_files(self._root))
        base = [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": (
                f"# Requirements\n{instruction}\n\n# Source files\n{listing}\n\n"
                f'Which files must you read to implement this? Reply JSON only: {{"files": [up to {MAX_FILES} paths]}}.'
            )},
        ]
        reply = self._ask(base)
        try:
            raw = json.loads(reply[reply.index("{"): reply.rindex("}") + 1])["files"]
            files = [f for f in raw if isinstance(f, str)][:MAX_FILES]
        except (ValueError, KeyError, TypeError) as e:
            raise SolveError("model did not name files to read") from e
        pack = context_pack(self._root, files)
        messages = [*base, {"role": "assistant", "content": json.dumps({"files": files})}, {"role": "user", "content": (
            f"# Context pack (real symbols)\n{pack}\n\nImplement the requirements.\n{EDITS_FORMAT}"
        )}]
        last = ""
        for _ in range(2):  # one repair, fed the exact reason the edits were refused
            reply = self._ask(messages)
            try:
                return diff_from_reply(reply, self._root)
            except SynthesisError as e:
                last = str(e)
                messages = [*messages[:3], {"role": "assistant", "content": reply},
                            {"role": "user", "content": f"Rejected: {last}\nReturn corrected JSON only."}]
        raise SolveError(f"no applicable edits: {last}")


@dataclass(frozen=True)
class Attempt:
    outcome: str  # passed | failed | no_patch | blocked | crashed
    reward: float | None
    detail: str = ""


@dataclass(frozen=True)
class SolveResult:
    package: str
    model: str
    attempts: tuple[Attempt, ...] = field(default_factory=tuple)

    @property
    def passed(self) -> int:
        return sum(a.outcome == "passed" for a in self.attempts)

    @property
    def rate(self) -> float:
        return self.passed / len(self.attempts) if self.attempts else 0.0

    def to_dict(self) -> dict[str, object]:
        rewards = [a.reward or 0.0 for a in self.attempts]
        return {
            "package": self.package, "model": self.model, "attempts": len(self.attempts),
            "passed": self.passed, "solve_rate": round(self.rate, 3),
            "mean_reward": round(sum(rewards) / len(rewards), 3) if rewards else 0.0,
            "outcomes": [{"outcome": a.outcome, "reward": a.reward, "detail": a.detail} for a in self.attempts],
            "method": "host-side one-shot (file pick + edits), graded by the hardened verifier; a lower bound",
        }


def solve_package(
    package: Path, model: str, solver: Solver, grade: Grader, work: Path, attempts: int = 3
) -> SolveResult:
    """ATTEMPTS independent tries at PACKAGE; every verdict is the verifier's reward."""
    instruction = (package / "instruction.md").read_text(encoding="utf-8")
    done: list[Attempt] = []
    for i in range(attempts):
        try:
            diff = solver.solve(instruction)
        except SolveError as e:
            done.append(Attempt("no_patch", 0.0, str(e)[:300]))
            continue
        try:
            g = grade(diff, work / f"{package.name}-{i}")
        except Exception as e:  # noqa: BLE001 - one broken grade must not lose the other attempts
            done.append(Attempt("crashed", None, f"{type(e).__name__}: {e}"[:300]))
            continue
        outcome = "passed" if g.reward == 1.0 and g.allowed else "blocked" if not g.allowed else "failed"
        done.append(Attempt(outcome, g.reward))
    return SolveResult(package.name, model, tuple(done))
