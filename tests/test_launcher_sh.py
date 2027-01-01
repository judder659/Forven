"""launcher.sh (the Linux launcher) against a stand-in start_all.sh.

The stand-in serves /api/health on two free ports and honours the same
restart-request files as the real supervisor, so the launcher's start, reload,
restart and stop paths run for real without the Forven stack.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux")
    or not all(shutil.which(t) for t in ("curl", "setsid", "pgrep"))
    or not (shutil.which("ss") or shutil.which("lsof")),
    reason="launcher.sh is Linux-only and needs ss or lsof, curl, setsid and pgrep",
)

FAKE_SUPERVISOR = r"""#!/usr/bin/env bash
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"; cd "$DIR"
PIDS=()
cleanup() { for p in "${PIDS[@]}"; do kill "$p" 2>/dev/null; done; }
trap cleanup EXIT; trap 'exit 130' INT; trap 'exit 143' TERM
serve_backend() { python3 -m http.server "$FORVEN_PORT" --bind 127.0.0.1 -d "$DIR/www" >/dev/null 2>&1 & B=$!; PIDS+=("$B"); }
serve_frontend() { (cd frontend; exec python3 -m http.server "$FRONTEND_PORT" --bind 127.0.0.1 -d "$DIR/www" >/dev/null 2>&1) & F=$!; PIDS+=("$F"); }
serve_backend; serve_frontend
while true; do
	if [[ -f .tmp/restart.request ]]; then rm -f .tmp/restart.request; echo backend-reloaded >> .tmp/events; kill "$B"; wait "$B"; serve_backend; continue; fi
	if [[ -f .tmp/restart-frontend.request ]]; then rm -f .tmp/restart-frontend.request; echo frontend-restarted >> .tmp/events; kill "$F"; wait "$F"; serve_frontend; continue; fi
	sleep 1
done
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def checkout(tmp_path: Path):
    root = tmp_path.resolve() / "forven"
    (root / "www" / "api").mkdir(parents=True)
    (root / "www" / "api" / "health").write_text("ok")
    (root / "frontend").mkdir()
    shutil.copy(ROOT / "launcher.sh", root / "launcher.sh")
    (root / "start_all.sh").write_text(FAKE_SUPERVISOR)
    for name in ("launcher.sh", "start_all.sh"):
        (root / name).chmod(0o755)
    env = {
        **os.environ,
        "FORVEN_PORT": str(_free_port()),
        "FRONTEND_PORT": str(_free_port()),
        "HOME": str(tmp_path),
        "XDG_DATA_HOME": str(tmp_path / "share"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
    }
    env.pop("VIRTUAL_ENV", None)

    def run(*args: str, answer: str = "", extra_env: dict | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(root / "launcher.sh"), *args],
            cwd=root,
            env={**env, **(extra_env or {})},
            input=answer,
            capture_output=True,
            text=True,
            timeout=120,
        )

    yield root, run
    run("-y", "stop")


def test_lifecycle(checkout):
    root, run = checkout

    assert "Supervisor: not running" in run("status").stdout
    assert run("-y", "restart-backend").returncode != 0  # nothing to reload yet

    started = run("start")
    assert started.returncode == 0, started.stdout + started.stderr
    status = run("status").stdout
    assert "Backend" in status and status.count("healthy") == 2
    assert "already running" in run("start").stdout

    assert run("-y", "restart-backend").returncode == 0
    assert run("restart-frontend").returncode == 0
    assert (root / ".tmp" / "events").read_text().split() == [
        "backend-reloaded",
        "frontend-restarted",
    ]

    old = run("status").stdout
    assert run("-y", "restart").returncode == 0
    new = run("status").stdout
    assert new.count("healthy") == 2 and new != old  # a new supervisor PID

    assert run("-y", "stop").returncode == 0
    assert "Supervisor: not running" in run("status").stdout


def test_degraded_health_is_visible_without_restarting_responding_services(checkout) -> None:
    root, run = checkout
    health = root / "www" / "api" / "health"
    health.write_text('{"status":"degraded","issues":["Mark price checks delayed"],"details":{"status":"ok"}}')
    started = run("start")
    assert started.returncode == 0
    assert "Forven is ready" not in started.stdout
    assert "degraded" in started.stderr
    assert "degraded" in run("status").stdout
    assert not (root / ".tmp" / "events").exists()
    reloaded = run("-y", "restart-backend")
    assert reloaded.returncode == 0
    assert "degraded" in reloaded.stderr
    assert "reloaded and healthy" not in reloaded.stdout
    assert (root / ".tmp" / "events").read_text().split() == ["backend-reloaded"]
    health.write_text('{"status":"ok","issues":[]}')
    assert run("status").stdout.count("healthy") == 2


def test_restart_waits_for_existing_database_startup(checkout) -> None:
    root, run = checkout
    # A local stand-in for the exact foreground command run by start_all.sh.
    (root / "forven.py").write_text(
        "import time\nfrom pathlib import Path\n"
        "Path('preparing').touch()\n"
        "while not Path('release').exists(): time.sleep(0.05)\n"
    )
    (root / "start_all.sh").write_text(FAKE_SUPERVISOR.replace(
        "serve_backend; serve_frontend", "python3 -m forven db init\nserve_backend; serve_frontend"
    ))
    with ThreadPoolExecutor(max_workers=2) as pool:
        start = pool.submit(run, "start")
        try:
            for _ in range(100):
                if (root / "preparing").exists():
                    break
                time.sleep(0.05)
            status = run("status").stdout
            assert "preparing database" in status and "waiting for backend" in status
            restart = pool.submit(run, "-y", "restart")
            time.sleep(2)
            assert not restart.done()
        finally:
            (root / "release").touch()
        for action in (start, restart):
            result = action.result(timeout=15)
            assert result.returncode == 0, result.stdout + result.stderr
            assert "Preparing the database" in result.stdout and "Forven is ready" in result.stdout
    assert (root / ".tmp/logs/start_all.log").read_text().count("started by launcher") == 1


def test_stop_needs_confirmation(checkout):
    _root, run = checkout
    assert run("start").returncode == 0
    assert run("stop", answer="n\n").returncode != 0
    assert "healthy" in run("status").stdout
    assert run("stop", answer="y\n").returncode == 0
    assert "Supervisor: not running" in run("status").stdout


def test_install_adds_menu_entry(checkout, tmp_path):
    root, run = checkout
    assert run("install").returncode == 0
    entry = (tmp_path / "share" / "applications" / "forven.desktop").read_text()
    assert f'Exec="{root}/launcher.sh"' in entry and "Terminal=true" in entry
    assert run("uninstall").returncode == 0
    assert not (tmp_path / "share" / "applications" / "forven.desktop").exists()


def test_installed_shortcut_requires_both_a_display_and_the_gtk_launcher(checkout, tmp_path: Path) -> None:
    root, run = checkout
    python = tmp_path / "Desktop Python"
    python.write_text("#!/bin/sh\n[ \"$1\" = -c ]\n", encoding="utf-8")
    python.chmod(0o755)
    desktop = {"FORVEN_GUI_PYTHON": str(python), "DISPLAY": ":1", "WAYLAND_DISPLAY": ""}
    entry = tmp_path / "share" / "applications" / "forven.desktop"
    assert run("install", extra_env=desktop).returncode == 0
    assert f'Exec="{root}/launcher.sh" menu' in entry.read_text()
    (root / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "launcher_gtk.py", root / "scripts")
    assert run("install", extra_env=desktop).returncode == 0
    assert f'Exec="{root}/launcher.sh" gui' in entry.read_text()
    assert "Terminal=false" in entry.read_text()
    assert run("install", extra_env={**desktop, "DISPLAY": ""}).returncode == 0
    assert "Terminal=true" in entry.read_text()


def test_install_reports_an_unwritable_desktop_directory(checkout, tmp_path: Path) -> None:
    _root, run = checkout
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("preserved")
    result = run("install", extra_env={"XDG_DATA_HOME": str(blocked)})
    assert result.returncode != 0 and "Added Forven" not in result.stdout
    assert blocked.read_text() == "preserved"


def test_autostart_without_systemd_uses_desktop_login(checkout, tmp_path):
    root, run = checkout
    xdg = {"FORVEN_AUTOSTART_MODE": "xdg"}
    entry_path = tmp_path / "config" / "autostart" / "forven.desktop"

    assert "Start on boot: off" in run("autostart", extra_env=xdg).stdout
    turned_on = run("autostart", "on", extra_env=xdg)
    assert turned_on.returncode == 0, turned_on.stdout + turned_on.stderr
    entry = entry_path.read_text()
    assert f'Exec="{root}/launcher.sh" start' in entry
    assert "Start on boot: on" in run("autostart", extra_env=xdg).stdout
    assert "Supervisor: not running" in run("status").stdout  # turning it on starts nothing

    assert run("autostart", "off", extra_env=xdg).returncode == 0
    assert not entry_path.exists()
    assert "already off" in run("autostart", "off", extra_env=xdg).stdout


def test_autostart_reports_an_unwritable_desktop_directory(checkout, tmp_path: Path) -> None:
    _root, run = checkout
    blocked = tmp_path / "not-a-config-directory"
    blocked.write_text("existing profile setting", encoding="utf-8")
    result = run("autostart", "on", extra_env={"FORVEN_AUTOSTART_MODE": "xdg", "XDG_CONFIG_HOME": str(blocked)})
    assert result.returncode != 0 and "will start when you log in" not in result.stdout
    assert blocked.read_text(encoding="utf-8") == "existing profile setting"


@pytest.mark.parametrize("mode", ["systemd", "xdg"])
def test_autostart_disable_reports_an_entry_it_cannot_remove(checkout, tmp_path: Path, mode: str) -> None:
    _root, run = checkout
    relative_entry = "systemd/user/forven.service" if mode == "systemd" else "autostart/forven.desktop"
    entry = tmp_path / "config" / relative_entry
    entry.parent.mkdir(parents=True)
    entry.write_text("previous startup entry\n", encoding="utf-8")
    bin_dir = tmp_path / "blocked-removal"
    bin_dir.mkdir()
    commands = {
        "rm": '#!/bin/sh\n[ "$2" != "$BLOCKED_ENTRY" ] || exit 1\nexec /bin/rm "$@"\n',
        "systemctl": "#!/bin/sh\nexit 0\n",
        "loginctl": "#!/bin/sh\nexit 0\n",
    }
    for name, script in commands.items():
        stub = bin_dir / name
        stub.write_text(script, encoding="utf-8")
        stub.chmod(0o755)
    env = {
        "BLOCKED_ENTRY": str(entry), "FORVEN_AUTOSTART_MODE": mode,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
    }

    stopped = run("autostart", "off", extra_env=env)

    assert stopped.returncode != 0
    assert "will no longer start" not in stopped.stdout
    assert "Could not remove" in stopped.stderr
    assert entry.read_text(encoding="utf-8") == "previous startup entry\n"
    assert "Start on boot: on" in run("autostart", extra_env=env).stdout


@pytest.mark.parametrize("existing_unit", [False, True])
@pytest.mark.parametrize("failed_command", ["daemon-reload", "enable"])
def test_autostart_enable_failure_preserves_previous_startup_entries(
    checkout, tmp_path: Path, existing_unit: bool, failed_command: str,
) -> None:
    _root, run = checkout
    desktop = tmp_path / "config" / "autostart" / "forven.desktop"
    desktop.parent.mkdir(parents=True)
    desktop.write_bytes(b"previous desktop entry\n")
    unit = tmp_path / "config" / "systemd" / "user" / "forven.service"
    if existing_unit:
        unit.parent.mkdir(parents=True)
        unit.write_bytes(b"previous systemd unit\n")
    bin_dir = tmp_path / "stub-systemd"
    bin_dir.mkdir()
    systemctl = bin_dir / "systemctl"
    systemctl.write_text(f'#!/bin/sh\n[ "$2" != "{failed_command}" ]\n', encoding="utf-8")
    systemctl.chmod(0o755)
    result = run("autostart", "on", extra_env={
        "FORVEN_AUTOSTART_MODE": "systemd", "PATH": f"{bin_dir}:{os.environ['PATH']}",
    })
    assert result.returncode != 0 and "will start by itself" not in result.stdout
    assert desktop.read_bytes() == b"previous desktop entry\n"
    if existing_unit:
        assert unit.read_bytes() == b"previous systemd unit\n"
    else:
        assert not unit.exists()


def test_autostart_with_systemd_writes_a_user_service(checkout, tmp_path):
    root, run = checkout
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    for tool, linger in (("systemctl", ""), ("loginctl", "no")):
        stub = bin_dir / tool
        stub.write_text(
            "#!/usr/bin/env bash\n"
            f'echo "{tool} $*" >> "{calls}"\n'
            f'[[ "$*" == *"--value"* ]] && echo {linger or "no"}\n'
            "exit 0\n"
        )
        stub.chmod(0o755)
    path = f"{bin_dir}:/opt/100%tools:{os.environ['PATH']}"
    sd = {"FORVEN_AUTOSTART_MODE": "systemd", "PATH": path}
    unit_path = tmp_path / "config" / "systemd" / "user" / "forven.service"
    desktop_path = tmp_path / "config" / "autostart" / "forven.desktop"
    assert run("autostart", "on", extra_env={"FORVEN_AUTOSTART_MODE": "xdg"}).returncode == 0
    assert desktop_path.exists()
    assert run("start").returncode == 0
    running = run("status").stdout

    turned_on = run("autostart", "on", extra_env=sd)
    assert turned_on.returncode == 0, turned_on.stdout + turned_on.stderr
    unit = unit_path.read_text()
    assert f'ExecStart="{root}/launcher.sh" start' in unit
    assert f'ExecStop="{root}/launcher.sh" -y stop' in unit
    assert "KillMode=process" in unit and "WantedBy=default.target" in unit
    assert "TimeoutStartSec=2160" in unit  # 35 minutes of startup plus systemd overhead
    assert "/opt/100%%tools" in unit  # systemd specifiers escaped
    logged = calls.read_text()
    assert "systemctl --user enable forven.service" in logged
    assert "enable-linger" in logged
    assert "starts at boot" in turned_on.stdout
    assert not desktop_path.exists()
    assert run("status").stdout == running

    assert run("autostart", "off", extra_env=sd).returncode == 0
    assert not unit_path.exists()
    assert "systemctl --user disable forven.service" in calls.read_text()
    assert run("status").stdout == running


def _gtk_python() -> str | None:
    for py in ("/usr/bin/python3", sys.executable):
        probe = (
            'import gi; gi.require_version("Gtk", "3.0"); from gi.repository import Gtk'
        )
        if subprocess.run([py, "-c", probe], capture_output=True).returncode == 0:
            return py
    return None


@pytest.mark.skipif(not shutil.which("xvfb-run"), reason="needs xvfb-run for a display")
def test_gtk_window_builds():
    py = _gtk_python()
    if py is None:
        pytest.skip("GTK 3 for Python is not installed")
    result = subprocess.run(
        [
            "xvfb-run",
            "-a",
            py,
            str(ROOT / "scripts" / "launcher_gtk.py"),
            "--smoke-test",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "constructed successfully" in result.stdout, result.stdout + result.stderr


def test_gtk_without_a_display_reports_the_terminal_alternative(tmp_path):
    py = _gtk_python()
    if py is None:
        pytest.skip("GTK 3 for Python is not installed")
    result = subprocess.run(
        [py, str(ROOT / "scripts" / "launcher_gtk.py"), "--smoke-test"],
        env={"HOME": str(tmp_path), "PATH": os.environ["PATH"], "GDK_BACKEND": "x11"},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode != 0
    assert "launcher.sh menu" in result.stderr
    assert "Traceback" not in result.stderr
