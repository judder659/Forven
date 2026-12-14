"""Run the full stability test in a private clone on an always-on host.

Use a new evidence directory outside the checkout. The log is readable during
the run. Only a successful exit and a complete report count as evidence.
"""

import argparse
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DURATION = 86400


def _check_source(root: Path, revision: str) -> None:
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    dirty = subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=all"], cwd=root)
    if head != revision or dirty:
        raise ValueError("Expected a clean source checkout at the requested commit")


def _save(path: Path, data: dict) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temp.replace(path)


def run(root: Path, revision: str, evidence: Path) -> None:
    root, evidence = root.resolve(), evidence.resolve()
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Supply a full lowercase commit SHA")
    if evidence.is_relative_to(root):
        raise ValueError("Choose a new evidence directory outside the source checkout")
    _check_source(root, revision)
    evidence.mkdir(mode=0o700, parents=True, exist_ok=False)
    state = {"revision": revision, "started": time.time(), "status": "incomplete",
             "python": platform.python_version(), "system": platform.system(),
             "release": platform.release(), "architecture": platform.machine()}
    report = evidence / "report.json"
    samples = evidence / "soak.jsonl"
    _save(report, state)
    print(f"Monitoring {revision} in {evidence}", flush=True)
    with tempfile.TemporaryDirectory(prefix="forven-verify-") as tmp:
        source = Path(tmp) / "source"
        subprocess.run(["git", "clone", "--quiet", "--no-hardlinks", "--no-checkout", str(root), str(source)],
                       check=True)
        subprocess.run(["git", "checkout", "--quiet", "--detach", revision], cwd=source, check=True)
        _check_source(source, revision)
        python = [sys.executable, "-I", "-B"]
        # A developer shell can point at real market files, profile data and
        # credentials. Pass through only settings needed to run Python and Git.
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "LANG", "TEMP", "TMP", "TMPDIR",
            "OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS",
        }}
        env.update(HOME=tmp, USERPROFILE=tmp, FORVEN_HOME=tmp, FORVEN_ALLOW_MAINNET="0")
        with samples.open("xb") as output, (evidence / "stderr.log").open("xb") as errors:
            process_started = time.time()
            started_monotonic = time.monotonic()
            result = subprocess.run(
                [*python, "scripts/release_soak.py", "--seconds", str(DURATION), "--interval", "30"],
                cwd=source, stdin=subprocess.DEVNULL, stdout=output, stderr=errors,
                env=env,
            )
            process_duration = time.monotonic() - started_monotonic
            process_ended = time.time()
        state.update(exit_code=result.returncode, process_started=process_started,
                     process_ended=process_ended, process_duration_s=process_duration)
        _save(report, state)
        result.check_returncode()
        _check_source(source, revision)
        verified = subprocess.check_output(
            [*python, "scripts/verify_release_soak.py", str(samples), "--revision", revision], cwd=source, text=True
        )
        metrics = json.loads(verified)
        if metrics.get("complete") is not True or metrics.get("revision") != revision:
            raise ValueError("The stability report does not cover this revision")
        # Check against the launcher as well as the log's internal timestamps.
        # A copied log or clock jump cannot substitute for a full day of runtime.
        # The child records elapsed time to the nearest 0.01 seconds.
        if (process_duration < DURATION or metrics["elapsed_s"] > process_duration + 0.005
                or not process_started <= metrics["start"] <= metrics["last_sample"] <= process_ended):
            raise ValueError("The stability evidence exceeds the observed process lifetime")
    with samples.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    _save(report, {**state, "status": "complete", "ended": time.time(), "metrics": metrics, "sha256": digest})
    print(f"Stability run complete. Review memory and latency in {report}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--evidence", required=True, type=Path)
    args = parser.parse_args()
    try:
        run(ROOT, args.revision, args.evidence)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Stability check incomplete. {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
