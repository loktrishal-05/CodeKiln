"""Cloud sandbox fleet runner (issue #53): dispatch Harbor trials to docker, modal, or daytona."""
import json
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from codekiln.validation.harbor_runner import read_rewards

Backend = Literal["docker", "modal", "daytona"]
BACKENDS: tuple[Backend, ...] = ("docker", "modal", "daytona")
_BACKEND_MAP: dict[str, Backend] = {b: b for b in BACKENDS}
FleetRunner = Callable[[list[str], int | None], subprocess.CompletedProcess[str]]


class FleetError(ValueError):
    pass


@dataclass(frozen=True)
class FleetConfig:
    backend: Backend = "docker"
    concurrency: int = 8
    timeout_s: int = 900
    retry_crashes: bool = True


@dataclass(frozen=True)
class FleetResult:
    backend: Backend
    agent: str
    rewards: dict[str, float | None]
    elapsed_s: float
    attempts: int

    @property
    def crashed(self) -> tuple[str, ...]:
        return tuple(sorted(name for name, reward in self.rewards.items() if reward is None))

    def to_json(self) -> str:
        return json.dumps(
            {
                "backend": self.backend,
                "agent": self.agent,
                "elapsed_s": round(self.elapsed_s, 3),
                "attempts": self.attempts,
                "crashed": list(self.crashed),
                "rewards": self.rewards,
            },
            indent=2,
        )


def parse_backend(name: str) -> Backend:
    backend = _BACKEND_MAP.get(name.strip().lower())
    if backend is None:
        raise FleetError(f"unsupported sandbox backend {name!r}; expected one of {BACKENDS}")
    return backend


def build_harbor_command(
    path: Path, out: Path, *, agent: str, config: FleetConfig
) -> list[str]:
    """Construct Harbor 0.25 CLI args targeting local docker or cloud Modal/Daytona backends."""
    if config.concurrency < 1:
        raise FleetError("fleet concurrency must be >= 1")
    if config.timeout_s < 1:
        raise FleetError("fleet timeout_s must be >= 1")
    cmd = [
        "harbor",
        "run",
        "-p",
        str(path),
        "-a",
        agent,
        "-k",
        "1",
        "-n",
        str(config.concurrency),
        "-o",
        str(out),
        "--no-delete",
        "-y",
    ]
    if config.backend != "docker":
        cmd.extend(["--env", config.backend])
    return cmd


def _run_subprocess(cmd: list[str], timeout_s: int | None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout_s)
    except FileNotFoundError as exc:
        raise FleetError("harbor binary not found on PATH") from exc
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            args=cmd, returncode=124, stdout="", stderr=f"fleet run timed out after {timeout_s}s"
        )


def _task_names(paths: Sequence[Path]) -> list[tuple[Path, str]]:
    items: list[tuple[Path, str]] = []
    for p in paths:
        if (p / "task.toml").is_file():
            items.append((p, p.name))
        elif p.is_dir():
            for child in sorted(d for d in p.iterdir() if (d / "task.toml").is_file()):
                items.append((child, child.name))
        else:
            raise FleetError(f"{p} is neither a Harbor task nor a dataset directory")
    if not items:
        raise FleetError("no Harbor tasks found to run")
    return items


def run_fleet(
    paths: Sequence[Path],
    out: Path,
    *,
    agent: str = "oracle",
    config: FleetConfig | None = None,
    runner: FleetRunner | None = None,
) -> FleetResult:
    """Dispatch Harbor trials across PATHS using CONFIG.backend; retries crashed trials once if enabled."""
    cfg = config or FleetConfig()
    parse_backend(cfg.backend)
    run_cmd = runner or _run_subprocess
    targets = _task_names(paths)
    out.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()

    rewards: dict[str, float | None] = {}
    attempts = 1
    for task_path, name in targets:
        job_out = out / "pass-1" / name
        run_cmd(build_harbor_command(task_path, job_out, agent=agent, config=cfg), cfg.timeout_s)
        rewards[name] = read_rewards(job_out).get(name)

    if cfg.retry_crashes and any(v is None for v in rewards.values()):
        attempts += 1
        for task_path, name in targets:
            if rewards[name] is not None:
                continue
            retry_out = out / "pass-2" / name
            run_cmd(
                build_harbor_command(task_path, retry_out, agent=agent, config=cfg), cfg.timeout_s
            )
            rewards[name] = read_rewards(retry_out).get(name)

    return FleetResult(
        backend=cfg.backend,
        agent=agent,
        rewards=rewards,
        elapsed_s=time.monotonic() - started,
        attempts=attempts,
    )
