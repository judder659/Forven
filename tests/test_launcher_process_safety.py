"""Isolated process-table probes. Never send a real signal or open a service."""

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="POSIX launch scripts")


def _run(path: Path, script: str) -> subprocess.CompletedProcess[str]:
    # Assigning zero alone leaves Bash's wall clock ticking alongside the
    # simulated sleep function. Unset it first to get an ordinary counter.
    if "\nSECONDS=0\n" in script:
        script = "unset SECONDS\n" + script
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
TMP_DIR=$PWD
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


def test_launcher_waits_through_a_large_upgrade_backup_and_schema_work(tmp_path: Path) -> None:
    source = (ROOT / "launcher.sh").read_text()
    functions = source[source.index("wait_for_startup() {"):source.index("cmd_stop() {")]
    result = _run(tmp_path, r"""
set -eu
SECONDS=0
SUPERVISOR_LOG=supervisor.log
function info { echo "$*"; }
function warn { echo "$*"; }
function sleep { SECONDS=$((SECONDS + 30)); }
function supervisor_pids { echo 45678; }
function database_starting { ((SECONDS < 1850)); }
function backend_initializing { ((SECONDS < 1920)); }
function backend_up { ((SECONDS >= 1920)); }
function backend_health { echo healthy; }
function frontend_up { ((SECONDS >= 1980)); }
function frontend_proxy_up { ((SECONDS >= 2025)); }
DASHBOARD_URL=dashboard
""" + functions + "\nwait_for_startup\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Still preparing the database" in result.stdout
    assert "Forven is ready" in result.stdout


@pytest.mark.parametrize("recovered", [True, False])
def test_launcher_gives_new_task_workers_time_to_check_in(tmp_path: Path, recovered: bool) -> None:
    source = (ROOT / "launcher.sh").read_text()
    probe = source[source.index("backend_health() {"):source.index("database_starting() {")]
    report = source[source.index("report_backend_health() {"):source.index("cmd_stop() {")]
    result = _run(tmp_path, r"""
set -euo pipefail
SECONDS=0
BACKEND_HEALTH_URL=probe
PROBE_HOST=localhost
DASHBOARD_URL=dashboard
function info { echo "$*"; }
function warn { echo "$*" >&2; }
function sleep { SECONDS=$((SECONDS + 2)); }
function curl {
    if ((SECONDS >= RECOVERY)); then
        echo '{"status":"ok","issues":[]}'
    else
        echo '{"status":"degraded","issues":["api task-worker heartbeat stale"]}'
    fi
}
""" + f"RECOVERY={12 if recovered else 60}\n" + probe + report + """
report_backend_health ready
echo "elapsed:$SECONDS"
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert ("ready" in result.stdout) == recovered
    assert ("degraded" in result.stderr) != recovered
    assert f"elapsed:{12 if recovered else 30}" in result.stdout


def test_launcher_does_not_call_unrelated_responding_ports_a_ready_start(tmp_path: Path) -> None:
    source = (ROOT / "launcher.sh").read_text()
    functions = source[source.index("wait_for_startup() {"):source.index("cmd_stop() {")]
    (tmp_path / "supervisor.log").write_text("Database bootstrap did not start.")
    result = _run(tmp_path, r"""
set -eu
SECONDS=0
SUPERVISOR_LOG=supervisor.log
DASHBOARD_URL=dashboard
function backend_up { return 0; }
function frontend_up { return 0; }
function frontend_proxy_up { return 0; }
function supervisor_pids { :; }
function database_starting { return 1; }
function backend_initializing { return 1; }
function sleep { SECONDS=$((SECONDS + 1)); }
function info { echo "$*"; }
function warn { echo "$*"; }
""" + functions + "\nwait_for_startup\n")
    assert result.returncode != 0
    assert "Startup stopped early" in result.stdout
    assert "Forven is ready" not in result.stdout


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
SECONDS=0
SUPERVISOR_LOG=supervisor.log
function no_supervisor {{ return 1; }}
function warn {{ echo "$*"; }}
function listener_pids {{ echo '{listeners}'; }}
function http_ok {{ return {int(not healthy)}; }}
function sleep {{ echo waiting; SECONDS=$((SECONDS + 1)); }}
""" + functions + "\nwait_for_replacement 49103 '45678 ' probe restart.request 2\n")
    assert (result.returncode == 0) == expected
    if failure:
        assert "waiting" not in result.stdout
    if not expected:
        assert "supervisor.log" in result.stdout


def test_reload_waits_for_unbound_worker_after_old_supervisor_timeout(tmp_path: Path) -> None:
    source = (ROOT / "launcher.sh").read_text()
    functions = source[source.index("backend_initializing() {"):source.index("cmd_status() {")]
    (tmp_path / "restart.request.failed").touch()
    result = _run(tmp_path, r"""
set -eu
SECONDS=0
BACKEND_PORT=49103
BACKEND_REQUEST=restart.request
SUPERVISOR_LOG=supervisor.log
function supervisor_pids { echo 45678; }
function no_supervisor { return 1; }
function pgrep { [[ "$1" == -P && "$2" == 45678 ]]; }
function ps { [[ "$4" == 45680 ]] && echo 45678; }
function info { echo "$*"; }
function warn { echo "$*"; }
function listener_pids { if ((SECONDS>=1940)); then echo 45680; fi; }
function http_ok { ((SECONDS>=1942)); }
function sleep { SECONDS=$((SECONDS + 15)); }
""" + functions + "\nwait_for_replacement 49103 '45679 ' probe restart.request 2100\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Waiting for the replacement backend" in result.stdout


@pytest.mark.parametrize("owner", ["supervisor", "backend", "foreign"])
def test_ready_backend_is_checked_before_an_older_supervisor_timeout(tmp_path: Path, owner: str) -> None:
    source = (ROOT / "launcher.sh").read_text()
    functions = source[source.index("backend_initializing() {"):source.index("cmd_status() {")]
    (tmp_path / "restart.request.failed").touch()
    result = _run(tmp_path, f"""
set -eu
SECONDS=0
BACKEND_PORT=49103 BACKEND_REQUEST=restart.request SUPERVISOR_LOG=supervisor.log
OWNER={shlex.quote(owner)}
""" + r"""
function supervisor_pids { echo 45678; }
function no_supervisor { return 1; }
function info { echo "$*"; }
function warn { echo "$*"; }
function listener_pids { echo 45680; }
function http_ok { return 0; }
function ps {
    case "$4:$OWNER" in
        45680:supervisor|45681:backend) echo 45678 ;;
        45680:backend) echo 45681 ;;
        *) echo 1 ;;
    esac
}
""" + functions + "\nwait_for_replacement 49103 '45679 ' probe restart.request 2100\n")
    assert (result.returncode == 0) == (owner != "foreign"), result.stdout + result.stderr


@pytest.mark.parametrize("backend_lifetime", [45, 2100])
def test_backend_startup_wait_is_bounded_and_reports_an_early_exit(tmp_path: Path, backend_lifetime: int) -> None:
    source = (ROOT / "start_all.sh").read_text()
    functions = source[source.index("wait_for_http() {"):source.index("module_available() {")]
    result = _run(tmp_path, r"""
set -eu
SECONDS=0
BACKEND_PID=34567
BACKEND_HEALTH_URL=backend
BACKEND_LOG=backend.log
FRONTEND_ROOT_URL=frontend
FRONTEND_HEALTH_URL=frontend-backend
function info { echo "$*"; }
function warn { echo "$*"; }
function curl { return 1; }
function sleep { SECONDS=$((SECONDS + 15)); }
""" + f"function is_supervised_child {{ ((SECONDS < {backend_lifetime})); }}\n" + functions + """
if wait_for_http "$BACKEND_HEALTH_URL" "Backend" 2100; then exit 93; fi
echo "elapsed:$SECONDS"
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Waiting for backend startup" in result.stdout
    assert ("stopped during startup" in result.stdout) == (backend_lifetime < 2100)
    assert f"elapsed:{backend_lifetime}" in result.stdout


def test_simultaneous_start_enters_db_initialization_once(tmp_path: Path) -> None:
    copy = tmp_path / "start_all.sh"
    shutil.copy(ROOT / "start_all.sh", copy)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_python = fake_bin / "python3"
    fake_python.write_text(r"""#!/bin/bash
case "$*" in
    *'fcntl.flock'*) exec "$TEST_PYTHON" "$@" ;;
    '-m forven.launcher_bind '*) echo '127.0.0.1 127.0.0.1'; exit 0 ;;
    '-m forven.frontend_deps verify') exit "$TEST_PREFLIGHT_EXIT" ;;
    '-m forven db init')
        [[ ! -e /proc/$$/fd/9 ]] || exit 97
        echo initialized >>"$TEST_ROOT/db-calls"
        while [[ ! -e "$TEST_ROOT/release" ]]; do /bin/sleep 0.05; done
        exit 1 ;;
    '-m forven.preflight'|'-c '*) exit 0 ;;
    *) exit 94 ;;
esac
""")
    fake_python.chmod(0o755)
    for tool in ("ss", "lsof"):
        fake = fake_bin / tool
        fake.write_text("#!/bin/sh\nexit 0\n")
        fake.chmod(0o755)
    env = {
        "HOME": str(tmp_path), "FORVEN_HOME": str(tmp_path / "profile"),
        "PATH": f"{fake_bin}:/usr/bin:/bin", "TEST_PYTHON": sys.executable, "TEST_ROOT": str(tmp_path),
        "TEST_PREFLIGHT_EXIT": "0", "FORVEN_PORT": "49103", "FRONTEND_PORT": "49104",
        "START_BOT": "0", "START_DAEMON": "0",
    }
    command = ["bash", str(copy)]
    first = subprocess.Popen(command, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 5
        while not (tmp_path / "db-calls").exists() and first.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (tmp_path / "db-calls").read_text().splitlines() == ["initialized"]
        second = subprocess.run(command, env=env, text=True, capture_output=True, timeout=5)
        assert second.returncode != 0 and "active or starting" in second.stderr
        assert (tmp_path / "db-calls").read_text().splitlines() == ["initialized"]
    finally:
        (tmp_path / "release").touch()
        first.communicate(timeout=10)
    assert first.returncode != 0

    # A failed startup releases the same advisory lock, and dashboard failures
    # abort the next attempt before it reaches the profile.
    failed_dashboard = subprocess.run(
        command, env={**env, "TEST_PREFLIGHT_EXIT": "1"}, text=True, capture_output=True, timeout=5,
    )
    assert failed_dashboard.returncode != 0 and "Dashboard preflight failed" in failed_dashboard.stderr
    assert (tmp_path / "db-calls").read_text().splitlines() == ["initialized"]


@pytest.mark.parametrize("startup", ["ready", "newer_request", "bad_dependencies"])
def test_cold_start_reconciles_only_the_old_request_after_verified_startup(tmp_path: Path, startup: str) -> None:
    source = (ROOT / "start_all.sh").read_text()
    entry = source.index("\nclaim_supervisor_lock\n")
    loop = source.index("\nwhile true; do", entry)
    (tmp_path / ".tmp").mkdir()
    (tmp_path / "frontend").mkdir()
    marker = tmp_path / ".tmp" / "restart.request"
    marker.write_text("old request\n", encoding="utf-8")
    fake_node = tmp_path / "node"
    fake_node.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_node.chmod(0o755)
    result = _run(tmp_path, f"""
set -eu
exec 9>/dev/null
export PATH="$PWD:$PATH" PYTHONPATH={shlex.quote(str(ROOT))}
TEST_PYTHON={shlex.quote(sys.executable)}
FIXTURE={shlex.quote(startup)}
""" + """
DIR="$PWD"
TMP_DIR="$DIR/.tmp"
BACKEND_PORT=49103 FRONTEND_PORT=49104 BACKEND_WORKERS=1 BACKEND_STARTUP_GRACE_SECONDS=2100
START_BOT=0 START_LAB_WORKER=0 START_DAEMON=0 BACKEND_HOST=localhost FRONTEND_HOST=localhost
BACKEND_HEALTH_URL=backend FRONTEND_ROOT_URL=frontend FRONTEND_HEALTH_URL=proxy FORVEN_HEALTH_URL=backend
BACKEND_LOG="$DIR/backend.log" FRONTEND_LOG="$DIR/frontend.log" UVICORN_APP_DIR="$DIR" PROBE_HOST=localhost
PIDS=()
function claim_supervisor_lock { :; }
function require_free_port { :; }
function module_available { return 0; }
function wait_for_http { return 0; }
function sleep { :; }
function move_log_aside { :; }
function info { echo "$*"; }
function warn { echo "$*" >&2; }
function die { echo "$*" >&2; exit 1; }
function python3 {
    case "$*" in
        '-m forven.launcher_restart '*) "$TEST_PYTHON" "$@" ;;
        '-m forven.frontend_deps verify') [[ "$FIXTURE" != bad_dependencies ]] ;;
        '-m forven db init')
            if [[ "$FIXTURE" == newer_request ]]; then
                echo 'newer request' > "$TMP_DIR/next"
                mv "$TMP_DIR/next" "$TMP_DIR/restart.request"
            fi ;;
        *) return 0 ;;
    esac
}
""" + source[entry:loop] + "\nwait\n")
    if startup == "bad_dependencies":
        assert result.returncode != 0 and "Dashboard preflight failed" in result.stderr
        assert marker.read_text(encoding="utf-8") == "old request\n"
    elif startup == "newer_request":
        assert result.returncode == 0, result.stdout + result.stderr
        assert marker.read_text(encoding="utf-8") == "newer request\n"
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert not marker.exists()
        assert "Earlier restart request completed" in result.stdout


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


@pytest.mark.parametrize("script", ["start_all.sh", "launcher.sh"])
def test_launcher_does_not_execute_a_new_revision_mid_start(tmp_path: Path, script: str) -> None:
    """An in-place update during a slow startup must not mix two script revisions."""
    source = (ROOT / script).read_text()
    # Simulate the update from inside the blocked command. Write well beyond
    # Bash's input buffer, then only the original revision should finish.
    rewrite = r"""printf '%65536s\nexit 99\n' '' > "$0" """
    if script == "start_all.sh":
        marker = 'if ! addresses='
        probe = rewrite + "\n#" + "-" * 16384 + "\nexit 17\n" + marker
    else:
        marker = "main() {"
        probe = marker + "\n" + rewrite + "\nreturn 17\n"
    assert source.count(marker) == 1
    copy = tmp_path / script
    copy.write_text(source.replace(marker, probe))
    result = _run(tmp_path, f"bash ./{script}")
    assert copy.read_text().endswith("exit 99\n")
    assert result.returncode == 17, result.stderr
