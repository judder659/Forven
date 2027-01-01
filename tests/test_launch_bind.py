"""Probe the actual startup configuration without starting or stopping services."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _bash_config(tmp_path: Path, **overrides: str) -> subprocess.CompletedProcess[str]:
    if not shutil.which("bash") or os.name == "nt":
        pytest.skip("POSIX shell paths are covered on Linux and macOS")
    source = (ROOT / "start_all.sh").read_text()
    setup = source[source.index("BACKEND_PORT="):source.index("PIDS=()")]
    return subprocess.run(
        ["bash", "-c", 'set -euo pipefail\nDIR="$PWD"\n' + setup +
         '\nprintf "%s %s %s %s %s\\n" "$BACKEND_HOST" "$FRONTEND_HOST" "${FORVEN_BIND_HOST:-}" "$FORVEN_CLIENT_BASE" "$FRONTEND_ROOT_URL"'],
        env={"FORVEN_PORT": "49201", "FRONTEND_PORT": "49202", "PYTHONPATH": str(ROOT),
             "PYTHONDONTWRITEBYTECODE": "1", "HOME": str(tmp_path),
             "PATH": os.pathsep.join([str(Path(sys.executable).parent), os.environ["PATH"]]), **overrides},
        cwd=tmp_path, capture_output=True, text=True, timeout=10,
    )


@pytest.mark.parametrize(("env", "bind", "probe"), [
    ({}, "127.0.0.1", "127.0.0.1"),
    ({"FORVEN_BIND_HOST": "localhost"}, "127.0.0.1", "127.0.0.1"),
    ({"FORVEN_HOST": "127.0.0.2"}, "127.0.0.2", "127.0.0.2"),
    ({"FORVEN_BIND_HOST": " 127.0.0.1 ", "FORVEN_HOST": "0.0.0.0"}, "127.0.0.1", "127.0.0.1"),
    ({"FORVEN_BIND_HOST": "::1"}, "::1", "[::1]"),
    ({"FORVEN_BIND_HOST": "[::1]"}, "::1", "[::1]"),
])
def test_dashboard_backend_and_proxy_share_the_effective_bind(
    tmp_path: Path, env: dict[str, str], bind: str, probe: str,
) -> None:
    result = _bash_config(tmp_path, **env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"{bind} {bind} {bind} http://{probe}:49201 http://{probe}:49202/"


@pytest.mark.parametrize(("host", "probe"), [
    ("0.0.0.0", "127.0.0.1"), ("::", "[::1]"), ("192.0.2.11", "192.0.2.11"),
])
def test_public_bind_is_explicit_and_proxy_cannot_target_a_different_api(
    tmp_path: Path, host: str, probe: str,
) -> None:
    env = {"FORVEN_HOST": host, "FORVEN_API_KEY": "sample-basic", "FORVEN_OPERATOR_KEY": "sample-operator"}
    result = _bash_config(tmp_path, **env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"{host} {host} {host} http://{probe}:49201 http://{probe}:49202/"
    for key in ("FORVEN_CLIENT_BASE", "FORVEN_API_ORIGIN"):
        result = _bash_config(tmp_path, **env, **{key: "http://sample-secret@127.0.0.1:49203/"})
        assert result.returncode != 0
        assert key in result.stderr
        assert "sample-" not in result.stdout + result.stderr


@pytest.mark.parametrize("host", ["--host", "127.0.0.1 --host ::", "[::", "[]", "127.0.0.1/path", "127.0.0.1\n::"])
def test_invalid_bind_is_never_replaced_by_a_different_listener(tmp_path: Path, host: str) -> None:
    result = _bash_config(tmp_path, FORVEN_BIND_HOST=host)
    assert result.returncode != 0
    assert "FORVEN_BIND_HOST" in result.stderr


@pytest.mark.parametrize("keys", [
    {},
    {"FORVEN_API_KEY": "one"},
    {"FORVEN_OPERATOR_KEY": "two"},
    {"FORVEN_API_KEY": "one", "FORVEN_OPERATOR_KEY": "   "},
])
def test_public_dashboard_refuses_partial_authentication(
    monkeypatch: pytest.MonkeyPatch, keys: dict[str, str],
) -> None:
    from forven.api_security import assert_auth_keys_configured
    from forven.launcher_bind import launcher_addresses

    for key in ("FORVEN_BIND_HOST", "FORVEN_API_KEY", "FORVEN_OPERATOR_KEY", "FORVEN_AUTH_REQUIRED"):
        monkeypatch.delenv(key, raising=False)
    for key, value in keys.items():
        monkeypatch.setenv(key, value)
    host, _probe = launcher_addresses({"FORVEN_HOST": "0.0.0.0"}, 49201)
    monkeypatch.setenv("FORVEN_BIND_HOST", host)
    with pytest.raises(RuntimeError, match="BOTH FORVEN_API_KEY and FORVEN_OPERATOR_KEY"):
        assert_auth_keys_configured()
    monkeypatch.setenv("FORVEN_API_KEY", "sample-api")
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "sample-operator")
    assert_auth_keys_configured()


def test_no_launcher_can_start_a_dashboard_before_its_auth_check() -> None:
    bash = (ROOT / "start_all.sh").read_text()
    assert bash.index("forven.launcher_bind") < bash.index("assert_auth_keys_configured()") < bash.index("start_frontend()")
    windows = (ROOT / "start_all.ps1").read_text()
    assert windows.index("Set-LauncherBind -Python") < windows.index("Assert-LauncherApiConfiguration -Python")
    assert windows.index("Assert-LauncherApiConfiguration -Python") < windows.index("Ensure-FrontendDeps -Npm")
    watchdog = (ROOT / "watchdog.ps1").read_text()
    frontend = watchdog[watchdog.index("function Ensure-WatchdogFrontend "):watchdog.index("function Wait-WatchdogFrontend ")]
    start = "Start-Process -FilePath $node.Source"
    assert watchdog.count(start) == 1
    assert frontend.index("Assert-LauncherApiConfiguration -Python") < frontend.index(start)
    assert "$frontend = Ensure-WatchdogFrontend" in watchdog
    assert "if ($null -ne (Ensure-WatchdogFrontend))" in watchdog
