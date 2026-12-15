"""Isolated process-table probes. Never send a real signal or open a service."""

import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="POSIX launch scripts")


def _run(path: Path, script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", script], cwd=path, env={"HOME": str(path), "PATH": "/usr/bin:/bin"},
        capture_output=True, text=True, timeout=10,
    )


@pytest.mark.parametrize("fixture", ["port", "db", "bot", "lab"])
def test_cold_start_never_treats_a_port_file_or_pid_as_permission_to_kill(
    tmp_path: Path, fixture: str,
) -> None:
    # Only the startup preamble through the listener checks is evaluated.
    source = (ROOT / "start_all.sh").read_text()
    prefix = source[source.index("info() {"):source.index('info "Starting backend on port')]
    entry = prefix.index('info "Checking service ports') if 'info "Checking service ports' in prefix else prefix.index(
        'info "Cleaning up stale listeners'
    )
    (tmp_path / "bot.lock").write_text("45678" if fixture == "bot" else "")
    (tmp_path / "forven.db").write_text("preserve")
    result = _run(tmp_path, r"""
set -euo pipefail
DIR=$PWD
FORVEN_HOME=$PWD
BACKEND_PORT=49103
FRONTEND_PORT=49104
FORCE_RESTART=1
START_BOT=0
START_DAEMON=0
START_LAB_WORKER=0
DB_PATH=$PWD/forven.db
PIDS=()
""" + f"fixture={fixture}\n" + prefix[:entry] + r"""
function kill { echo "SIGNAL $*"; }
function sleep { :; }
function ps { echo 'python fake-credential'; }
function ss { :; }
function lsof { :; }
function python3 { :; }
function listener_pids { if [[ "$fixture" == port && "$1" == "$BACKEND_PORT" ]]; then echo 45678; fi; }
function file_holder_pids { if [[ "$fixture" == db ]]; then echo 45678; fi; }
function get_lab_worker_status_line { if [[ "$fixture" == lab ]]; then echo '0|45678'; else echo '0|'; fi; }
function stop_orphaned_backend_workers { echo "UNSOLICITED SWEEP"; }
""" + prefix[entry:] + "\necho READY\n")
    output = result.stdout + result.stderr
    assert "SIGNAL" not in output
    assert "UNSOLICITED SWEEP" not in output
    assert "fake-credential" not in output
    assert (tmp_path / "bot.lock").exists()
    assert (tmp_path / "forven.db").read_text() == "preserve"
    if fixture == "port":
        assert result.returncode != 0 and "49103" in output
    else:
        assert result.returncode == 0 and "READY" in output


def test_cleanup_ignores_pids_that_are_no_longer_direct_children(tmp_path: Path) -> None:
    source = (ROOT / "start_all.sh").read_text()
    functions = source[source.index("info() {"):source.index("trap cleanup EXIT")]
    result = _run(tmp_path, r"""
set -eu
PIDS=(45678)
""" + functions + r"""
function kill { echo "SIGNAL $*"; }
function ps { echo 321; }
function sleep { :; }
cleanup
""")
    assert result.returncode == 0, result.stderr
    assert "SIGNAL" not in result.stdout


def test_launcher_stop_never_targets_a_child_or_an_unowned_listener(tmp_path: Path) -> None:
    source = (ROOT / "launcher.sh").read_text()
    functions = source[source.index("cmd_stop() {"):source.index("cmd_restart() {")]
    result = _run(tmp_path, r"""
set -u
BACKEND_PORT=49103
FRONTEND_PORT=49104
FORVEN_STOP_GRACE_SECONDS=1
function warn { echo "$*"; }
function info { echo "$*"; }
function kill { echo "SIGNAL $*"; }
function wait_for { return 0; }
function sleep { :; }
function supervisor_pids { echo 45678; }
function is_supervisor { [[ "$1" == 45678 ]]; }
function no_supervisor { return 0; }
function listener_pids { echo 45679; }
function owned_listeners { echo 45679; }
function foreign_listeners { :; }
""" + functions + "\ncmd_stop\n")
    assert "SIGNAL -TERM 45678" in result.stdout
    assert "SIGNAL -TERM 45679" not in result.stdout
    assert "SIGNAL -9" not in result.stdout
    assert result.returncode != 0, "The launcher falsely claimed a clean stop"


@pytest.mark.parametrize(
    ("listeners", "failure", "healthy", "expected"),
    [("45678", False, True, False), ("45678 45679", False, True, False),
     ("45679", True, True, False), ("45679", False, False, False),
     ("", False, True, False), ("45679", False, True, True)],
)
def test_launcher_waits_for_healthy_replacement(
    tmp_path: Path, listeners: str, failure: bool, healthy: bool, expected: bool,
) -> None:
    source = (ROOT / "launcher.sh").read_text()
    functions = source[source.index("wait_for_replacement() {"):source.index("cmd_status() {")]
    if failure:
        (tmp_path / "restart.request.failed").touch()
    result = _run(tmp_path, f"""
set -eu
SUPERVISOR_LOG=supervisor.log
function no_supervisor {{ return 1; }}
function warn {{ echo "$*"; }}
function listener_pids {{ echo '{listeners}'; }}
function http_ok {{ return {int(not healthy)}; }}
function sleep {{ echo waiting; }}
""" + functions + "\nwait_for_replacement 49103 '45678 ' probe restart.request 2\n")
    assert (result.returncode == 0) == expected
    if failure:
        assert "waiting" not in result.stdout
    if not expected:
        assert "supervisor.log" in result.stdout


@pytest.mark.parametrize("probe", [0, 3, 1])
def test_discord_optional_only_when_unconfigured(tmp_path: Path, probe: int) -> None:
    source = (ROOT / "start_all.sh").read_text()
    probe_start = source.index('if [[ "$START_BOT" == "1" ]]; then', source.index('info "Waiting 2s'))
    probe_end = source.index('if [[ "$START_BOT" == "1" ]]; then', probe_start + 1)
    result = _run(tmp_path, f"""
set -eu
START_BOT=1
function info {{ echo "$*"; }}
function die {{ echo "$*"; exit 1; }}
function python3 {{ return {probe}; }}
""" + source[probe_start:probe_end] + '\necho "enabled:$START_BOT"\n')
    if probe == 1:
        assert result.returncode != 0
        assert "Check profile access" in result.stdout
    else:
        assert result.returncode == 0
        assert f"enabled:{int(probe == 0)}" in result.stdout
