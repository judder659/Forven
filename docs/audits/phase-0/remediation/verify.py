"""Verify or copy the Phase 0 remediation candidate. Replay checks only on a disposable copy."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import ModuleType

HERE = Path(__file__).resolve().parent
REVIEW = HERE.parent / "independent-review"
ROOT = HERE.parents[3]
INVENTORY = HERE / "manifest.sha256"
INVENTORY_HASH = "469529dc5aa28a68e5995fc999e27ee2822d6f09d8797dc0b9dbbd6c8d06432e"


def load_helper(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(path.stem, path)
    if not spec or not spec.loader:
        raise SystemExit(f"Missing verification helper {path.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_inputs() -> None:
    if hashlib.sha256(INVENTORY.read_bytes()).hexdigest() != INVENTORY_HASH:
        raise SystemExit("Unexpected source manifest.")
    for line in (HERE / "inputs.sha256").read_text(encoding="utf-8").splitlines():
        expected, name = line.split("  ", 1)
        source = HERE.parent / name
        if not source.is_file() or source.resolve() != source or not source.is_relative_to(HERE.parent):
            raise SystemExit(f"Missing or indirect input {name}")
        if hashlib.sha256(source.read_bytes()).hexdigest() != expected:
            raise SystemExit(f"Audit input changed at {name}")


def run_python(work: Path, env: dict[str, str], suite: str) -> int:
    if sys.prefix == sys.base_prefix or importlib.util.find_spec("orjson"):
        raise SystemExit("Run the checks in a Python test virtual environment without orjson.")
    probes = sorted(
        probe
        for folder in (REVIEW / "probes", REVIEW / "engine")
        for probe in folder.glob("*_regression.py")
    )
    if len(probes) != 19:
        raise SystemExit("Expected all 19 independent Python modules.")
    tests = []
    for probe in probes:
        name = probe.name.removesuffix("_regression.py")
        if suite == "controls" and name not in {"admission", "offer", "recovery"}:
            continue
        test = f"tests/test_independent_{name}.py"
        shutil.copyfile(probe, work / test)
        tests.append(test)
    if suite != "legacy":
        subprocess.run(["git", "apply", str(HERE / "contracts.patch")], cwd=work, env=env, check=True)
    check = "import forven,pathlib; assert pathlib.Path(forven.__file__).is_relative_to(pathlib.Path.cwd())"
    subprocess.run([sys.executable, "-s", "-c", check], cwd=work, env=env, check=True)
    command = [sys.executable, "-s", "-m", "pytest", "-q", "--tb=short", "-rfEs", "-p", "no:cacheprovider"]
    return subprocess.run([*command, *tests], cwd=work, env=env, check=False).returncode


def main() -> int:
    if not sys.flags.isolated:
        raise SystemExit("Use python -I.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT, help="Checkout or extracted source archive")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--export", type=Path, help="New directory outside the checkout")
    action.add_argument("--suite", choices=["current", "legacy", "controls", "components"])
    parser.add_argument("--npm-cache", type=Path, help="Offline npm cache for the component tests")
    args = parser.parse_args()
    if args.suite == "components" and not args.npm_cache:
        parser.error("Provide --npm-cache for the component suite.")
    os.umask(0o077)
    check_inputs()
    export = load_helper(HERE.parent / "export_candidate.py")
    export.ROOT = args.source.resolve(strict=True)
    export.MANIFEST = INVENTORY
    if not args.suite:
        if args.export and args.export.resolve().is_relative_to(ROOT):
            parser.error("Choose a new directory outside this checkout.")
        export.verify(args.export)
        return 0
    replay = load_helper(REVIEW / "replay.py")
    with tempfile.TemporaryDirectory(prefix="forven-remediation-") as tmp:
        area = Path(tmp).resolve()
        work = area / "src"
        export.verify(work)
        env = replay.isolated_environment(area)
        if args.suite == "components":
            for engine in (False, True):
                code = replay.run_component(work, env, args.npm_cache, engine)
                if code:
                    return code
            return 0
        return run_python(work, env, args.suite)


if __name__ == "__main__":
    sys.exit(main())
