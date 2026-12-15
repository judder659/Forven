"""Exercise the real update branch with no processes, installs or network calls."""

from pathlib import Path
import shutil
import sys
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("failure", ["preflight", "prepare", "activate", "none"])
@pytest.mark.skipif(not shutil.which("bash") or sys.platform == "win32", reason="Bash launcher")
def test_restart_only_after_verified_dependencies(tmp_path: Path, failure: str) -> None:
    source = (ROOT / "start_all.sh").read_text(encoding="utf-8")
    section = source[source.index('if [[ -f "$DIR/.tmp/restart.request"'):source.index("# launcher.sh restart-frontend:")]
    (tmp_path / ".tmp").mkdir()
    (tmp_path / ".tmp" / "restart.request").touch()
    script = r"""
set -euo pipefail
DIR=$PWD
FRONTEND_PID=mock
FRONTEND_PORT=front
BACKEND_PORT=back
FRONTEND_ROOT_URL=front
function python3 {
    if [[ "$2" == forven.preflight ]]; then echo preflight; [[ "$1" == "-m" && "$failure" != preflight ]]; return; fi
    echo "$3"
    [[ "$3" != check && "$3" != "$failure" ]]
}
function warn { :; }
function info { :; }
function is_supervised_child { [[ "$1" == "$FRONTEND_PID" ]]; }
function kill { [[ "$1" == -TERM && "$2" == "$FRONTEND_PID" ]] || exit 2; echo stop-vite; }
function kill_port_listener { echo "stop-$1"; if [[ "$1" == back ]]; then exit 0; fi; }
function wait_for_http { return 0; }
function start_frontend { echo start-vite; }
for once in 1; do
""" + section + "\ndone\n"
    result = subprocess.run(
        ["bash", "-c", script], env={"failure": failure}, cwd=tmp_path,
        capture_output=True, text=True, timeout=10, check=True,
    )
    events = result.stdout.splitlines()
    assert events[0] == "preflight"
    assert ("stop-back" in events) == (failure == "none")
    if failure in ("preflight", "prepare"):
        assert "stop-vite" not in events
    else:
        assert events.index("prepare") < events.index("stop-vite") < events.index("activate") < events.index("start-vite")
        if failure == "none":
            assert events[-1] == "stop-back"
    assert not (tmp_path / ".tmp" / "restart.request").exists()
    assert (tmp_path / ".tmp" / "restart.request.failed").exists() == (failure != "none")


@pytest.mark.parametrize("filename", ["start_all.ps1", "watchdog.ps1"])
def test_powershell_restart_checks_precede_backend_stop(filename: str) -> None:
    source = (ROOT / filename).read_text(encoding="utf-8")
    section = source[source.index("$restartSentinel = "):]
    stop = "Stop-BackendProcesses -ListenerPids" if filename == "watchdog.ps1" else "Stop-StartedProcessIfRunning -Process $backendProc"
    checks = ["forven.preflight", "forven.frontend_deps prepare", "forven.frontend_deps activate", stop]
    positions = [section.index(check) for check in checks]
    assert positions == sorted(positions)
    for left, right in zip(positions, positions[1:]):
        assert "$LASTEXITCODE" in section[left:right]
    assert "forven.preflight --install" not in section
