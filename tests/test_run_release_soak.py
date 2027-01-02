"""Test the host launcher using a short fixture process and the actual log verifier."""
import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.run_release_soak import ROOT, run
from scripts.verify_release_soak import EXPECTED_DIGEST

WRITER = f"""
import json, os, subprocess, sys
from pathlib import Path

assert sys.argv[1:] == ["--seconds", "86400", "--interval", "30"]
assert sys.flags.isolated and sys.dont_write_bytecode
assert os.environ["FORVEN_ALLOW_MAINNET"] == "0"
assert all(k not in os.environ for k in ("FORVEN_REPO_RESULTS_DIR", "FORVEN_DATA_DIR", "FORVEN_API_KEY"))
assert os.environ["HOME"] == os.environ["FORVEN_HOME"] == os.environ["USERPROFILE"]
assert Path.cwd().parent == Path(os.environ["HOME"])
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
print(json.dumps(dict(revision=sha, dirty=False, start=1, seconds=86400, interval=30)))
for cycle in range(2881):
    print(json.dumps(dict(cycle=cycle+1, trades=23, elapsed_s=cycle*30, wall_time=cycle*30+2,
          rss_bytes=1234, filter_ms=12.5, restored=cycle%20==0, finished=cycle==2880,
          digest='{EXPECTED_DIGEST}')))
"""


def fixture_checkout(root: Path, program: str) -> str:
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "release_soak.py").write_text(program, encoding="utf-8")
    shutil.copyfile(ROOT / "scripts/verify_release_soak.py", scripts / "verify_release_soak.py")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "scripts"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit",
                    "--no-gpg-sign", "-qm", "fixture"], cwd=root, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()


def _launcher_clock(
    monkeypatch: pytest.MonkeyPatch, start: float, end: float, duration: float,
) -> None:
    # The child fixture emits a complete day of samples immediately. Simulate
    # the independent launcher clocks without changing the child or verifier.
    wall = iter([start, start, end, end])
    monotonic = iter([100, 100 + duration])
    monkeypatch.setattr("scripts.run_release_soak.time", SimpleNamespace(
        time=wall.__next__, monotonic=monotonic.__next__,
    ))


@pytest.mark.parametrize(("start", "end", "duration"), [
    (0, 86403, 2),  # wall clock jumped forward
    (2, 86405, 86403),  # old samples predate launcher
    (0, 86401, 86401),  # final sample after child exit
])
def test_report_cannot_outlive_its_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start: int, end: int, duration: int,
) -> None:
    root, evidence = tmp_path / "project", tmp_path / "output"
    sha = fixture_checkout(root, WRITER)
    _launcher_clock(monkeypatch, start, end, duration)
    with pytest.raises(ValueError, match="process"):
        run(root, sha, evidence)
    report = json.loads((evidence / "report.json").read_bytes())
    assert report["status"] == "incomplete" and report["exit_code"] == 0
    assert "metrics" not in report


def test_preserves_verified_log_and_never_overwrites_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("FORVEN_REPO_RESULTS_DIR", "FORVEN_DATA_DIR", "FORVEN_API_KEY", "FORVEN_ALLOW_MAINNET"):
        monkeypatch.setenv(name, "must-not-propagate")
    root, evidence = tmp_path / "project", tmp_path / "new evidence"
    sha = fixture_checkout(root, WRITER)
    _launcher_clock(monkeypatch, 0, 86403, 86403)
    run(root, sha, evidence)
    report = json.loads((evidence / "report.json").read_bytes())
    assert report["status"] == "complete" and report["exit_code"] == 0
    assert report["revision"] == sha and report["metrics"]["cycles"] == 2881
    assert report["sha256"] == hashlib.sha256((evidence / "soak.jsonl").read_bytes()).hexdigest()
    with pytest.raises(FileExistsError):
        run(root, sha, evidence)
    assert report == json.loads((evidence / "report.json").read_bytes())


@pytest.mark.parametrize("program", [
    "print('invalid')", WRITER.replace("range(2881)", "range(2)"),
    WRITER + "raise SystemExit(3)", WRITER + "Path('extra').touch()",
])
def test_failed_incomplete_or_modified_runs_never_pass(tmp_path: Path, program: str) -> None:
    root, evidence = tmp_path / "project", tmp_path / "output"
    sha = fixture_checkout(root, program)
    with pytest.raises((ValueError, subprocess.CalledProcessError)):
        run(root, sha, evidence)
    report = json.loads((evidence / "report.json").read_bytes())
    assert report["status"] == "incomplete"
    assert "metrics" not in report and (evidence / "soak.jsonl").is_file()


def test_requires_clean_pin_and_external_output(tmp_path: Path) -> None:
    root, evidence = tmp_path / "project", tmp_path / "output"
    sha = fixture_checkout(root, "raise AssertionError")
    for bad in ["0" * 40, sha[:7]]:
        with pytest.raises(ValueError):
            run(root, bad, evidence)
    with pytest.raises(ValueError, match="outside"):
        run(root, sha, root / "output")
    (root / "untracked").touch()
    with pytest.raises(ValueError, match="clean"):
        run(root, sha, evidence)
    assert not evidence.exists()
