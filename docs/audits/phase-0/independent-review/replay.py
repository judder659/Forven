"""Reproduce the independent Phase 0 checks on a disposable Linux source copy."""

from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


HERE = Path(__file__).resolve().parent
MANIFEST = "e2ef6c0510386aae3c47e604835e3b03bd148a3d67a2fa4df967d5e08f1f694b"


SNAPSHOTS = {
    "748264ef": (
        "",
        "748264ef0f9b825a7d08d7239081b4f49323d6d57b40ba342e84f3978b8530dd",
    ),
    "3d588cbb": (
        "engine-delta.csv",
        "3d588cbbb10c7ddeea1ff5997a862239779be87d74fcaab2f5f12cc4c4e6fc43",
    ),
    "fc5a0bed": (
        "recheck-delta.csv",
        "fc5a0bed8247e55ab596917236428e51dc3623c89a5448430c49e34e8b7201bf",
    ),
    "db524f5d": (
        "data-delta.csv",
        "db524f5d77736de5b6b816de982a89a80adb12fc30244109866660b00f547731",
    ),
}


def copy_review(root: Path, target: Path, revision: str) -> None:
    inventory = (HERE / "manifest.sha256").read_bytes()
    if hashlib.sha256(inventory).hexdigest() != MANIFEST:
        raise SystemExit("Unexpected source inventory. Use the original review bundle.")
    files = {line[66:]: line[:64] for line in inventory.decode("utf-8").splitlines()}
    changes, signature = SNAPSHOTS[revision]
    if changes:
        with (HERE / changes).open(encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                name = row["path"]
                if row["review_sha256"] != files.get(name, ""):
                    raise SystemExit(f"Unexpected change at {name}")
                files[name] = row["updated_sha256"]
    digest = hashlib.sha256()
    for name, expected in sorted(files.items()):
        digest.update(name.encode("utf-8") + b"\0" + bytes.fromhex(expected))
    if digest.hexdigest() != signature:
        raise SystemExit("Inventory does not match the reviewed revision.")
    for name, expected in files.items():
        source = root / name
        if source.resolve() != source or not source.is_file():
            raise SystemExit(
                f"Missing or indirect file {name}. Use the reviewed archive."
            )
        data = source.read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise SystemExit(f"Source differs at {name}. Use the reviewed archive.")
        dest = target / name
        dest.parent.mkdir(exist_ok=True, parents=True)
        dest.write_bytes(data)
        dest.chmod(0o700 if source.stat().st_mode & 0o111 else 0o600)


def isolated_environment(area: Path) -> dict[str, str]:
    for directory in ("home", "tmp", "cache", "profile", "results"):
        (area / directory).mkdir()
    return {
        "PATH": os.pathsep.join(
            [str(Path(sys.executable).parent), "/usr/local/bin", "/usr/bin", "/bin"]
        ),
        "HOME": str(area / "home"),
        "USERPROFILE": str(area / "home"),
        "TMPDIR": str(area / "tmp"),
        "XDG_CONFIG_HOME": str(area / "home/.config"),
        "XDG_CACHE_HOME": str(area / "cache"),
        "LANG": "C.UTF-8",
        "FORVEN_HOME": str(area / "profile"),
        "FORVEN_REPO_RESULTS_DIR": str(area / "results"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "VIRTUAL_ENV": sys.prefix,
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "NUMEXPR_NUM_THREADS": "1",
    }


def run_python(work: Path, env: dict[str, str], engine: bool) -> int:
    if sys.prefix == sys.base_prefix or importlib.util.find_spec("orjson"):
        raise SystemExit("Use an isolated Python test environment without orjson.")
    tests = []
    folder = HERE / ("engine" if engine else "probes")
    for probe in sorted(folder.glob("*_regression.py")):
        name = probe.name.removesuffix("_regression.py")
        test = f"tests/test_independent_{name}.py"
        shutil.copyfile(probe, work / test)
        tests.append(test)
    if len(tests) != (4 if engine else 15):
        raise SystemExit("Incomplete Python review probes.")
    prefix = [sys.executable, "-s"]
    check = (
        "import forven, pathlib; "
        "assert pathlib.Path(forven.__file__).is_relative_to(pathlib.Path.cwd())"
    )
    subprocess.run(prefix + ["-c", check], env=env, cwd=work, check=True)
    command = prefix + [
        "-m",
        "pytest",
        "-q",
        "--tb=short",
        "-rfEs",
        "-p",
        "no:cacheprovider",
        *tests,
    ]
    return subprocess.run(command, env=env, cwd=work, check=False).returncode


def run_component(work: Path, env: dict[str, str], cache: Path, engine: bool) -> int:
    if not cache.is_dir():
        raise SystemExit("Point --component-cache at an existing offline npm cache.")
    env["npm_config_cache"] = str(cache.resolve())
    frontend = work / "frontend"
    node, npm = shutil.which("node"), shutil.which("npm")
    if not node or not npm:
        raise SystemExit("Use a supported Node and npm on PATH.")
    env["PATH"] = os.pathsep.join(
        [str(Path(node).parent), str(Path(npm).parent), env["PATH"]]
    )
    subprocess.run(
        [npm, "ci", "--offline", "--no-audit", "--no-fund"],
        cwd=frontend,
        env=env,
        check=True,
    )
    subprocess.run(
        ["./node_modules/.bin/svelte-kit", "sync"], cwd=frontend, env=env, check=True
    )
    if engine:
        tests = [
            "src/tests/surfacedelta.test.ts",
            "src/tests/surfacedelta_routes.test.ts",
        ]
        for test in tests:
            shutil.copyfile(HERE / "engine" / Path(test).name, frontend / test)
    else:
        tests = ["src/tests/independentOffer.test.ts"]
        shutil.copyfile(HERE / "probes/offer.test.ts", frontend / tests[0])
    cmd = [npm, "test", "--", "--maxWorkers=2", *tests]
    return subprocess.run(cmd, cwd=frontend, env=env, check=False).returncode


def main() -> int:
    if not sys.flags.isolated:
        raise SystemExit("Run this file with python -I.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, help="Reviewed source root")
    parser.add_argument(
        "--component-cache",
        type=Path,
        help="Run only the UI check with this offline npm cache",
    )
    parser.add_argument(
        "--revision", choices=SNAPSHOTS, default="748264ef", help="Source inventory"
    )
    parser.add_argument(
        "--engine", action="store_true", help="Run the separate live-engine checks"
    )
    args = parser.parse_args()
    if args.engine and args.revision == "748264ef":
        parser.error("Choose a revision with the live-engine review.")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="phase-zero-review-") as temporary:
        area = Path(temporary)
        work = area / "src"
        root = (
            args.source.resolve()
            if args.source is not None
            else HERE.parent.parent.parent.parent
        )
        copy_review(root, work, args.revision)
        env = isolated_environment(area)
        if args.component_cache is not None:
            return run_component(work, env, args.component_cache, args.engine)
        return run_python(work, env, args.engine)


if __name__ == "__main__":
    raise SystemExit(main())
