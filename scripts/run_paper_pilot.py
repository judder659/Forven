"""Launch one offline paper exercise on private source and profile copies."""

from __future__ import annotations

import argparse
from collections.abc import Iterator
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


def _save(path: Path, state: dict) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(state, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temp.replace(path)


def _environment(work: Path) -> dict[str, str]:
    env = {k: os.environ[k] for k in ("PATH", "LANG", "SYSTEMROOT", "WINDIR", "COMSPEC") if k in os.environ}
    for name in ("home", "profile", "tmp", "market", "results", "source"):
        (work / name).mkdir(mode=0o700)
    env.update(
        HOME=str(work / "home"), USERPROFILE=str(work / "home"), LOCALAPPDATA=str(work / "home"),
        TMPDIR=str(work / "tmp"), TEMP=str(work / "tmp"), TMP=str(work / "tmp"), TZ="UTC",
        FORVEN_HOME=str(work / "profile"), FORVEN_DATA_DIR=str(work / "market"),
        FORVEN_REPO_RESULTS_DIR=str(work / "results"), FORVEN_DEFAULT_SEED_DATA="", FORVEN_EXECUTION_MODE="paper",
        FORVEN_ALLOW_MAINNET="0", FORVEN_ALLOW_PROPR_LIVE="0", FORVEN_SUPERVISED_PAPER="1",
        FORVEN_API_CONTROL_PLANE_ONLY="0", FORVEN_BACKTEST_PROCESS_ISOLATION="0",
        FORVEN_RESEARCH_RUNTIME="1", FORVEN_RESEARCH_MISSIONS="1", FORVEN_RESEARCH_PHASE2="1",
        FORVEN_RESEARCH_PHASE3="1", FORVEN_RESEARCH_PORTFOLIO="1", FORVEN_RESEARCH_PROPOSALS="1",
        FORVEN_RESEARCH_PHASE4_SHADOW="1", FORVEN_RESEARCH_PHASE4="1", FORVEN_RESEARCH_RUNNER="0",
        FORVEN_RESEARCH_SHADOW_CLOCK="0", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1",
    )
    return env


def _check(root: Path, revision: str, smoke: bool) -> None:
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    if head != revision or (not smoke and subprocess.check_output(
        ["git", "--no-optional-locks", "status", "--porcelain", "--untracked-files=all"], cwd=root
    )):
        raise ValueError("Sustained evidence requires a clean checkout at the requested commit. Smoke still requires HEAD.")


def _working_sources(root: Path) -> Iterator[tuple[str, bytes]]:
    from scripts.verify_paper_pilot import SOURCES, include_source

    names = subprocess.check_output([
        "git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *SOURCES,
    ], cwd=root).decode().split("\0")
    for name in sorted(filter(None, names)):
        path = root / name
        if not include_source(name):
            continue
        if path.resolve() != path or not path.is_relative_to(root):
            raise ValueError("Unexpected link in pilot sources")
        yield name, path.read_bytes()


def _snapshot(root: Path, source: Path, smoke: bool, revision: str) -> str:
    from scripts.verify_paper_pilot import committed_sources, source_digest

    for name, content in (_working_sources(root) if smoke else committed_sources(revision)):
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as output:
            output.write(content)
    return source_digest(source)


def run(evidence: Path, revision: str, *, smoke: bool = False) -> dict:
    from scripts.verify_paper_pilot import verify

    if not re.fullmatch("[a-f0-9]{40}", revision):
        raise ValueError("Supply a full lowercase commit SHA")
    protected = [ROOT, *(Path.home() / n for n in (".forven", ".judex", ".juddex"))]
    protected.extend(Path(os.environ[k]).expanduser() for k in (
        "FORVEN_HOME", "FORVEN_DATA_DIR", "FORVEN_REPO_RESULTS_DIR") if os.getenv(k))
    if not evidence.is_absolute() or evidence != evidence.resolve() or any(
        evidence.is_relative_to(base.resolve()) for base in protected
    ):
        raise ValueError("Choose a new absolute evidence directory outside the checkout and user profiles")
    _check(ROOT, revision, smoke)
    evidence.mkdir(mode=0o700, parents=True, exist_ok=False)
    run_id = uuid4().hex
    mode = "smoke" if smoke else "sustained"
    report = evidence / "report.json"
    state = {"revision": revision, "mode": mode, "run_id": run_id, "status": "incomplete",
             "python": platform.python_version(), "system": platform.system()}
    _save(report, state)
    work = evidence / f"work-{run_id}"
    work.mkdir(mode=0o700)
    env = _environment(work)
    source = work / "source"
    state["source_sha256"] = _snapshot(ROOT, source, smoke, revision)
    state["started"] = time.time()
    _save(report, state)
    began = time.monotonic()
    with (evidence / "worker.log").open("xb") as output:
        child = subprocess.run(
            [sys.executable, "-I", "-B", "scripts/paper_pilot_workload.py", run_id, revision, mode],
            cwd=source, env=env, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
            timeout=120 if smoke else 9 * 86400,
        )
    state.update(duration_s=time.monotonic() - began, ended=time.time(), exit_code=child.returncode)
    _save(report, state)
    child.check_returncode()
    _check(ROOT, revision, smoke)
    with (evidence / "pilot.jsonl").open("rb") as stream:
        state["sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
    _save(report, {**state, "status": "recorded"})
    return verify(evidence, revision, smoke=smoke)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--smoke", action="store_true", help="Short functional test only. No sustained evidence.")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(run(**vars(args)), indent=2))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Paper pilot incomplete. Inspect the private evidence directory. {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
