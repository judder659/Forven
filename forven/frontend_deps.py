"""Keep the dashboard's npm packages in step with ``frontend/package-lock.json``.

The launchers used to run ``npm install`` only when ``frontend/node_modules``
was missing, so an update that added or bumped an npm package left the
dashboard on stale packages until someone reinstalled by hand. This records a
hash of the lockfile next to the installed packages and reinstalls when it
changes. The ``start_all`` supervisors and the Windows watchdog call it after
an in-app update. Prepare dependencies separately while Vite runs. Stop
Vite only to activate the verified directory, since Windows locks open files.

    python -m forven.frontend_deps check     # exit 0 = in step, 3 = install needed
    python -m forven.frontend_deps verify   # check the runtime and npm install without changing files
    python -m forven.frontend_deps prepare   # stage a clean npm ci
    python -m forven.frontend_deps activate  # switch modules with Vite stopped
    python -m forven.frontend_deps install   # npm install, then record the lockfile hash

Standard library only, so it runs before anything else is importable.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

NEEDS_INSTALL = 3
_STAMP_NAME = ".forven-lock.sha256"
_INSTALL_TIMEOUT_S = 15 * 60
_CREATION_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0


def _frontend_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "frontend"


def _lock_hash(frontend: Path) -> str | None:
    lock = frontend / "package-lock.json"
    if not lock.is_file():
        return None
    return hashlib.sha256(lock.read_bytes()).hexdigest()


def _stamp_path(frontend: Path) -> Path:
    return frontend / "node_modules" / _STAMP_NAME


def needs_install(frontend: Path | None = None) -> bool:
    """True when node_modules is missing or was installed from another lockfile.

    An install with no stamp yet (every install before this existed) counts as
    out of step: one ``npm install`` against an up-to-date tree is quick and
    changes nothing.
    """
    frontend = frontend or _frontend_dir()
    if not (frontend / "node_modules").is_dir():
        return True
    current = _lock_hash(frontend)
    if current is None:
        return False
    try:
        return _stamp_path(frontend).read_text(encoding="utf-8").strip() != current
    except OSError:
        return True


def _npm() -> str | None:
    return shutil.which("npm.cmd") if os.name == "nt" else shutil.which("npm") or shutil.which("npm.cmd")


def _json_object(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return value


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(map(int, version.split(".")))


def _node_supported(version: str, requirement: str) -> bool:
    installed = re.fullmatch(r"v?(\d+\.\d+\.\d+)", version.strip())
    if not installed:
        return False
    actual = _version_key(installed[1])
    # package.json uses major-scoped lower bounds plus an open-ended range.
    for clause in requirement.split("||"):
        constraint = re.fullmatch(r"\s*(\^|>=)(\d+\.\d+\.\d+)\s*", clause)
        if constraint:
            minimum = _version_key(constraint[2])
            if actual >= minimum and (constraint[1] == ">=" or actual[0] == minimum[0]):
                return True
    return False


def _installed_packages_match(frontend: Path) -> bool:
    # npm writes a hidden lock from the actual install, even after a manual
    # npm ci. Platform-specific optional packages may be absent.
    expected = _json_object(frontend / "package-lock.json")["packages"]
    actual = _json_object(frontend / "node_modules" / ".package-lock.json")["packages"]
    for path, package in expected.items():
        if path and not package.get("optional") and path not in actual:
            return False
    return all(
        path in expected and all(package.get(field) == expected[path].get(field) for field in ("version", "integrity", "resolved"))
        for path, package in actual.items() if path
    )


def verify(frontend: Path | None = None) -> int:
    """Verify a source dashboard can start before touching the operator profile."""
    frontend = frontend or _frontend_dir()
    try:
        requirement = _json_object(frontend / "package.json")["engines"]["node"]
        node = shutil.which("node.exe" if os.name == "nt" else "node")
        if not node:
            raise ValueError(f"Install Node.js {requirement}")
        version = subprocess.run(
            [node, "--version"], check=True, capture_output=True, text=True, timeout=10,
            creationflags=_CREATION_FLAGS,
        ).stdout.strip()
        if not _node_supported(version, requirement):
            raise ValueError(f"Node.js {version} does not satisfy {requirement}")
        modules = frontend / "node_modules"
        required = ("vite/bin/vite.js", "@sveltejs/kit/svelte-kit.js")
        if not all((modules / path).is_file() for path in required) or not _installed_packages_match(frontend):
            raise ValueError("Installed dashboard packages do not match package-lock.json")
    except (OSError, ValueError, LookupError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        print(f"Dashboard verification failed: {exc}. Use a supported Node.js and run npm ci in frontend.", file=sys.stderr)
        return 1
    return 0


def install(frontend: Path | None = None) -> int:
    frontend = frontend or _frontend_dir()
    npm = _npm()
    if npm is None:
        print("forven frontend_deps: npm not found on PATH; install Node.js, then restart Forven.", file=sys.stderr)
        return 1
    print(f"forven frontend_deps: npm install in {frontend}")
    try:
        rc = subprocess.call(
            [npm, "install", "--no-audit", "--no-fund"],
            cwd=str(frontend),
            timeout=_INSTALL_TIMEOUT_S,
            creationflags=_CREATION_FLAGS,
        )
    except subprocess.TimeoutExpired:
        print("forven frontend_deps: npm install timed out", file=sys.stderr)
        return 1
    if rc != 0:
        print(f"forven frontend_deps: npm install failed ({rc})", file=sys.stderr)
        return rc
    current = _lock_hash(frontend)
    if current is not None:
        _stamp_path(frontend).write_text(current + "\n", encoding="utf-8")
    return 0


def _stage(frontend: Path) -> Path:
    digest = hashlib.sha256()
    for manifest in ("package.json", "package-lock.json"):
        digest.update(hashlib.sha256((frontend / manifest).read_bytes()).digest())
    return frontend.parent / ".tmp" / f"dashboard-{digest.hexdigest()}"


def _ready(stage: Path) -> bool:
    modules = stage / "node_modules"
    return (
        not stage.is_symlink() and not modules.is_symlink()
        and not (stage / "previous").exists() and not needs_install(stage)
        and _stage(stage).name == stage.name
        and any((modules / ".bin" / name).is_file() for name in ("vite", "vite.cmd"))
    )


def prepare(frontend: Path | None = None) -> int:
    """Install into an isolated directory. Never modify packages used by Vite."""
    frontend = frontend or _frontend_dir()
    try:
        stage = _stage(frontend)
        if _ready(stage):
            return 0
        npm = _npm()
        if not npm:
            raise OSError("npm not found")
        stage.parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=stage.parent) as scratch:
            work = Path(scratch)
            for manifest in ("package.json", "package-lock.json"):
                shutil.copyfile(frontend / manifest, work / manifest)
            result = subprocess.call(
                [npm, "ci", "--no-audit", "--no-fund", "--engine-strict"],
                cwd=str(work), timeout=_INSTALL_TIMEOUT_S, creationflags=_CREATION_FLAGS,
            )
            if result or _stage(work).name != stage.name or _stage(frontend) != stage:
                raise OSError("npm ci failed or the package manifests changed")
            if not any((work / "node_modules" / ".bin" / name).is_file() for name in ("vite", "vite.cmd")):
                raise OSError("npm ci did not install Vite")
            _stamp_path(work).write_text(str(_lock_hash(work)) + "\n", encoding="utf-8")
            # Build a complete directory before publishing it for activation.
            if stage.exists():
                raise OSError("a previous stage is incomplete")
            work.rename(stage)
        return 0
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"Dashboard preparation failed: {exc}", file=sys.stderr)
        return 1


def activate(frontend: Path | None = None) -> int:
    """Replace only a matching, prepared dependency tree. Restore on rename failure."""
    frontend = frontend or _frontend_dir()
    try:
        stage = _stage(frontend)
        if not _ready(stage):
            raise OSError("no matching dashboard packages")
        modules = frontend / "node_modules"
        previous = stage / "previous"
        if modules.is_symlink() or previous.exists():
            raise OSError("nonstandard or interrupted installation requires review")
        if modules.exists():
            modules.rename(previous)
        try:
            (stage / "node_modules").rename(modules)
        except OSError:
            if previous.exists():
                previous.rename(modules)
            raise
        shutil.rmtree(stage, ignore_errors=True)
        return 0
    except OSError as exc:
        print(f"Dashboard activation failed: {exc}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    command = args[0] if args else "check"
    if command == "check":
        if needs_install():
            print("forven frontend_deps: dashboard packages are out of date")
            return NEEDS_INSTALL
        print("forven frontend_deps: dashboard packages are up to date")
        return 0
    if command == "install":
        return install()
    if command == "verify":
        return verify()
    if command == "prepare":
        return prepare()
    if command == "activate":
        return activate()
    print(f"usage: python -m forven.frontend_deps [check|verify|install|prepare|activate] (got {command!r})", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
