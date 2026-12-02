"""Static repository profiler: detect stack, versions, packaging, and test runner.

Trust boundary 1 (docs/SPEC.md): only static file inspection is performed; nothing from the
target repository is imported or executed. Supports Python (pytest), Node/TypeScript (vitest),
and C++ (CMake/CTest).
"""
import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Stack = Literal["python", "node", "cpp", "unknown"]
PackageManager = Literal["uv", "poetry", "pip", "pnpm", "npm", "yarn", "cmake", "none"]
TestRunner = Literal["pytest", "unittest", "vitest", "ctest", "unknown"]

SUPPORTED_PYTHON_VERSIONS = ("3.10", "3.11", "3.12", "3.13")
SUPPORTED_NODE_VERSIONS = ("20", "22")
DEFAULT_PYTHON_VERSION = "3.12"
DEFAULT_NODE_VERSION = "22"
_MAX_MANIFEST_BYTES = 2 * 1024 * 1024
_SAFE_EXTRA_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_SAFE_RELPATH_RE = re.compile(r"^[A-Za-z0-9_./-]+$")
_PY_VER_RE = re.compile(r"3\.(\d+)")
_NODE_VER_RE = re.compile(r"\b(20|22)\b")
_DEV_EXTRAS = ("dev", "test", "tests", "testing")
_REQ_CANDIDATES = (
    "requirements.txt",
    "requirements-dev.txt",
    "requirements-test.txt",
    "requirements/base.txt",
    "requirements/dev.txt",
    "requirements/test.txt",
)
_SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".tox", "dist", "build"}


class ProfileError(Exception):
    pass


@dataclass(frozen=True)
class RepoProfile:
    stack: Stack
    python_version: str
    package_manager: PackageManager
    test_runner: TestRunner
    test_command: tuple[str, ...]
    install_commands: tuple[str, ...]
    dependency_files: tuple[str, ...]
    extras: tuple[str, ...] = ()
    node_version: str = DEFAULT_NODE_VERSION


def _safe_read_text(root: Path, rel_path: str) -> str | None:
    base = root.resolve()
    candidate = root / rel_path
    if not candidate.exists() and not candidate.is_symlink():
        return None
    resolved = candidate.resolve()
    if not resolved.is_relative_to(base):
        raise ProfileError(f"manifest symlink escapes repo: {rel_path}")
    if not resolved.is_file():
        return None
    if resolved.stat().st_size > _MAX_MANIFEST_BYTES:
        raise ProfileError(f"manifest file exceeds size cap: {rel_path}")
    return resolved.read_text(encoding="utf-8", errors="replace")


def _has_files(root: Path, *suffixes: str) -> bool:
    for p in root.rglob("*"):
        rel_parts = p.relative_to(root).parts
        if any(part in _SKIP_DIRS or part.startswith(".") for part in rel_parts[:-1]):
            continue
        if p.is_file() and p.suffix in suffixes:
            return True
    return False


def _has_python_tests(root: Path) -> bool:
    for p in root.rglob("*.py"):
        rel_parts = p.relative_to(root).parts
        if any(part in _SKIP_DIRS or part.startswith(".") for part in rel_parts[:-1]):
            continue
        name = p.name
        if name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py":
            return True
    return False


def _pick_python_version(spec: str | None) -> str:
    if not spec:
        return DEFAULT_PYTHON_VERSION
    if m := re.search(r"==\s*3\.(\d+)", spec):
        ver = f"3.{m.group(1)}"
        if ver in SUPPORTED_PYTHON_VERSIONS:
            return ver
    if m := re.search(r"(?:>=|~=|\^)\s*3\.(\d+)", spec):
        minor = int(m.group(1))
        ver = f"3.{minor}"
        if ver in SUPPORTED_PYTHON_VERSIONS and minor >= 12:
            return ver
        if minor < 12 and "<3.12" not in spec.replace(" ", ""):
            return DEFAULT_PYTHON_VERSION
        if ver in SUPPORTED_PYTHON_VERSIONS:
            return ver
    if m := _PY_VER_RE.search(spec):
        ver = f"3.{m.group(1)}"
        if ver in SUPPORTED_PYTHON_VERSIONS:
            return ver
    return DEFAULT_PYTHON_VERSION


def _pick_node_version(root: Path, pkg: dict[str, object]) -> str:
    for fname in (".nvmrc", ".node-version"):
        raw = _safe_read_text(root, fname)
        if raw and (m := _NODE_VER_RE.search(raw)):
            return m.group(1)
    engines = pkg.get("engines")
    if (
        isinstance(engines, dict)
        and isinstance(node_spec := engines.get("node"), str)
        and (m := _NODE_VER_RE.search(node_spec))
    ):
        return m.group(1)
    return DEFAULT_NODE_VERSION


def _detect_python_version(root: Path, pyproject: dict[str, object]) -> str:
    py_ver_file = _safe_read_text(root, ".python-version")
    if py_ver_file:
        first_line = py_ver_file.strip().splitlines()[0].strip() if py_ver_file.strip() else ""
        if first_line:
            return _pick_python_version(first_line)
    project = pyproject.get("project")
    if isinstance(project, dict):
        req_py = project.get("requires-python")
        if isinstance(req_py, str):
            return _pick_python_version(req_py)
    tool = pyproject.get("tool")
    if isinstance(tool, dict):
        poetry = tool.get("poetry")
        if isinstance(poetry, dict):
            deps = poetry.get("dependencies")
            if isinstance(deps, dict) and isinstance(deps.get("python"), str):
                return _pick_python_version(deps["python"])
    return DEFAULT_PYTHON_VERSION


def _detect_extras(pyproject: dict[str, object]) -> tuple[str, ...]:
    project = pyproject.get("project")
    if not isinstance(project, dict):
        return ()
    opt = project.get("optional-dependencies")
    if not isinstance(opt, dict):
        return ()
    found: list[str] = []
    for name in _DEV_EXTRAS:
        if name in opt and _SAFE_EXTRA_RE.fullmatch(name):
            found.append(name)
    return tuple(found)


def _pyproject_mentions_pytest(pyproject: dict[str, object]) -> bool:
    tool = pyproject.get("tool")
    if isinstance(tool, dict) and "pytest" in tool:
        return True
    project = pyproject.get("project")
    if isinstance(project, dict):
        deps = project.get("dependencies")
        if isinstance(deps, list) and any("pytest" in str(d).lower() for d in deps):
            return True
        opt = project.get("optional-dependencies")
        if isinstance(opt, dict):
            for vals in opt.values():
                if isinstance(vals, list) and any("pytest" in str(d).lower() for d in vals):
                    return True
    return False


def _profile_node(root: Path, pkg_raw: str) -> RepoProfile:
    try:
        parsed = json.loads(pkg_raw)
    except json.JSONDecodeError as exc:
        raise ProfileError(f"invalid package.json: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ProfileError("package.json must be a JSON object")

    dep_files = ["package.json"]
    has_pnpm = _safe_read_text(root, "pnpm-lock.yaml") is not None
    has_yarn = _safe_read_text(root, "yarn.lock") is not None
    has_npm_lock = _safe_read_text(root, "package-lock.json") is not None

    install_cmds: tuple[str, ...]
    if has_pnpm:
        dep_files.append("pnpm-lock.yaml")
        pkg_mgr: PackageManager = "pnpm"
        install_cmds = ("corepack enable", "pnpm install --frozen-lockfile")
    elif has_yarn:
        dep_files.append("yarn.lock")
        pkg_mgr = "yarn"
        install_cmds = ("corepack enable", "yarn install --frozen-lockfile")
    elif has_npm_lock:
        dep_files.append("package-lock.json")
        pkg_mgr = "npm"
        install_cmds = ("npm ci",)
    else:
        pkg_mgr = "npm"
        install_cmds = ("npm install",)

    deps_all: dict[str, object] = {}
    for key in ("dependencies", "devDependencies"):
        sec = parsed.get(key)
        if isinstance(sec, dict):
            deps_all.update(sec)
    scripts = parsed.get("scripts")
    script_test = scripts.get("test", "") if isinstance(scripts, dict) else ""
    has_vitest_cfg = any(
        _safe_read_text(root, f"vitest.config.{ext}") is not None for ext in ("ts", "mts", "js", "mjs")
    )
    uses_vitest = "vitest" in deps_all or "vitest" in str(script_test).lower() or has_vitest_cfg
    runner: TestRunner = "vitest" if uses_vitest else "unknown"
    test_cmd: tuple[str, ...] = ("npx", "vitest", "run") if uses_vitest else ()

    return RepoProfile(
        stack="node",
        python_version=DEFAULT_PYTHON_VERSION,
        package_manager=pkg_mgr,
        test_runner=runner,
        test_command=test_cmd,
        install_commands=install_cmds,
        dependency_files=tuple(dep_files),
        node_version=_pick_node_version(root, parsed),
    )


def _profile_cpp(root: Path, cmake_raw: str) -> RepoProfile:
    low = cmake_raw.lower()
    uses_ctest = (
        "enable_testing" in low
        or "include(ctest)" in low
        or "add_test(" in low
        or (root / "test").is_dir()
        or (root / "tests").is_dir()
    )
    runner: TestRunner = "ctest" if uses_ctest else "unknown"
    install_cmds = (
        "cmake -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=ON",
        "cmake --build build -j2",
    )
    test_cmd: tuple[str, ...] = (
        ("ctest", "--test-dir", "build", "--output-on-failure") if uses_ctest else ()
    )
    return RepoProfile(
        stack="cpp",
        python_version=DEFAULT_PYTHON_VERSION,
        package_manager="cmake",
        test_runner=runner,
        test_command=test_cmd,
        install_commands=install_cmds,
        dependency_files=("CMakeLists.txt",),
    )


def _parse_pyproject(pyproject_raw: str | None) -> dict[str, object]:
    if pyproject_raw is None:
        return {}
    try:
        parsed = tomllib.loads(pyproject_raw)
        return parsed if isinstance(parsed, dict) else {}
    except tomllib.TOMLDecodeError as exc:
        raise ProfileError(f"invalid pyproject.toml: {exc}") from exc


def _python_dep_files(
    pyproject_raw: str | None,
    setup_cfg: str | None,
    setup_py: str | None,
    has_uv_lock: bool,
    has_poetry_lock: bool,
    req_files: list[str],
) -> tuple[str, ...]:
    candidates = [
        ("pyproject.toml", pyproject_raw is not None),
        ("setup.cfg", setup_cfg is not None),
        ("setup.py", setup_py is not None),
        ("uv.lock", has_uv_lock),
        ("poetry.lock", has_poetry_lock),
    ]
    return tuple([name for name, present in candidates if present] + req_files)


def _python_package_manager(
    pyproject: dict[str, object],
    has_uv_lock: bool,
    has_poetry_lock: bool,
    has_manifest: bool,
) -> PackageManager:
    tool = pyproject.get("tool")
    is_poetry = has_poetry_lock or (isinstance(tool, dict) and "poetry" in tool)
    if has_uv_lock:
        return "uv"
    if is_poetry:
        return "poetry"
    return "pip" if has_manifest else "none"


def _profile_python(
    root: Path,
    pyproject_raw: str | None,
    setup_py: str | None,
    setup_cfg: str | None,
    req_files: list[str],
) -> RepoProfile:
    pyproject = _parse_pyproject(pyproject_raw)
    has_uv_lock = _safe_read_text(root, "uv.lock") is not None
    has_poetry_lock = _safe_read_text(root, "poetry.lock") is not None
    dep_files = _python_dep_files(pyproject_raw, setup_cfg, setup_py, has_uv_lock, has_poetry_lock, req_files)
    has_pkg_meta = pyproject_raw is not None or setup_py is not None or setup_cfg is not None
    pkg_mgr = _python_package_manager(pyproject, has_uv_lock, has_poetry_lock, has_pkg_meta or bool(req_files))
    extras = _detect_extras(pyproject)
    install_cmds = [f"python -m pip install --no-cache-dir -r {req}" for req in req_files]
    if has_pkg_meta:
        target = f".[{','.join(extras)}]" if extras else "."
        install_cmds.append(f'python -m pip install --no-cache-dir "{target}"')
    req_mentions_pytest = any("pytest" in (_safe_read_text(root, r) or "").lower() for r in req_files)
    uses_pytest = (
        _pyproject_mentions_pytest(pyproject)
        or _safe_read_text(root, "pytest.ini") is not None
        or _safe_read_text(root, "conftest.py") is not None
        or req_mentions_pytest
        or _has_python_tests(root)
    )
    runner: TestRunner = "pytest" if uses_pytest else "unknown"
    test_cmd: tuple[str, ...] = ("pytest", "-q") if runner == "pytest" else ()
    return RepoProfile(
        stack="python",
        python_version=_detect_python_version(root, pyproject),
        package_manager=pkg_mgr,
        test_runner=runner,
        test_command=test_cmd,
        install_commands=tuple(install_cmds),
        dependency_files=dep_files,
        extras=extras,
    )


def profile_repo(root: Path) -> RepoProfile:
    """Statically inspect ROOT and return a validated RepoProfile."""
    if not root.exists() or not root.is_dir():
        raise ProfileError(f"repo directory does not exist: {root}")
    pyproject_raw = _safe_read_text(root, "pyproject.toml")
    setup_py = _safe_read_text(root, "setup.py")
    setup_cfg = _safe_read_text(root, "setup.cfg")
    req_files = [
        r for r in _REQ_CANDIDATES if _SAFE_RELPATH_RE.fullmatch(r) and _safe_read_text(root, r) is not None
    ]
    if any(x is not None for x in (pyproject_raw, setup_py, setup_cfg)) or req_files or _has_files(root, ".py"):
        return _profile_python(root, pyproject_raw, setup_py, setup_cfg, req_files)
    if (pkg_json_raw := _safe_read_text(root, "package.json")) is not None:
        return _profile_node(root, pkg_json_raw)
    if (cmake_raw := _safe_read_text(root, "CMakeLists.txt")) is not None:
        return _profile_cpp(root, cmake_raw)
    return RepoProfile(
        stack="unknown",
        python_version=DEFAULT_PYTHON_VERSION,
        package_manager="none",
        test_runner="unknown",
        test_command=(),
        install_commands=(),
        dependency_files=(),
    )
