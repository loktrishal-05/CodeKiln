import logging
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    required: bool
    detail: str  # what was found, or the exact fix when not ok


Run = Callable[[list[str]], str | None]


def _run(cmd: list[str]) -> str | None:
    """stdout of cmd, or None when it is missing, fails or hangs."""
    if shutil.which(cmd[0]) is None:
        return None
    try:
        p = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("doctor check %s failed: %s", cmd[0], exc)
        return None
    return p.stdout.strip() if p.returncode == 0 else None


def run_checks(
    llm_api_key: str, run: Run = _run, py: tuple[int, int] = sys.version_info[:2]
) -> list[Check]:
    def tool(name: str, cmd: list[str], fix: str) -> Check:
        return Check(name, run(cmd) is not None, True, "ok" if run(cmd) is not None else fix)

    harbor = run(["harbor", "--version"])
    harbor_ok = bool(harbor and "0.25" in harbor)
    harbor_fix = 'uv tool install "harbor==0.25.*"' if harbor is None else (
        f'found {harbor}; uv tool install --force "harbor==0.25.*"'
    )
    return [
        Check("Python 3.12+", py >= (3, 12), True,
              f"{py[0]}.{py[1]}" if py >= (3, 12)
              else f"found {py[0]}.{py[1]}; install 3.12+ (uv python install 3.12)"),
        tool("git", ["git", "--version"], "install git from https://git-scm.com"),
        tool("Docker running", ["docker", "info", "--format", "{{.ServerVersion}}"],
             "start Docker Desktop (or the docker daemon)"),
        tool("Docker buildx", ["docker", "buildx", "version"], "install the docker buildx plugin"),
        tool("Docker compose", ["docker", "compose", "version"],
             "install the docker compose plugin (Harbor needs it)"),
        Check("Harbor 0.25", harbor_ok, True, harbor or "" if harbor_ok else harbor_fix),
        Check("LLM key (only to generate new tasks)", bool(llm_api_key), False,
              "set" if llm_api_key
              else "optional: set CODEKILN_LLM_API_KEY in .env; shipped samples verify without it"),
    ]
