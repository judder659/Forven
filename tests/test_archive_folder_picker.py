"""Desktop folder selection never mounts, tests or saves an archive by itself."""
import asyncio
import subprocess
import sys
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from filelock import FileLock

from forven.control_plane import folder_picker as picker
from forven.storage_archive import state

URL = "/api/system/storage/archive/browse"


def _client(peer: str = "127.0.0.1") -> TestClient:
    from forven.api import app

    return TestClient(app, base_url="http://localhost", client=(peer, 10335))


def test_local_selection_is_only_a_draft(forven_db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    target = tmp_path / "Archive with spaces"
    target.mkdir()
    choose = AsyncMock(side_effect=[str(target), None])
    monkeypatch.setattr(picker, "_choose", choose)
    client = _client()
    assert client.post(URL, json={}).json() == {"directory": str(target)}
    assert client.post(URL, json={}).json() == {"directory": None}
    assert choose.await_count == 2
    assert list(target.iterdir()) == []
    assert state.current() == {"revision": "new"}
    assert not (state.local() / "test.json").exists()


def test_only_local_operators_can_open_one_picker(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    choose = AsyncMock()
    monkeypatch.setattr(picker, "_choose", choose)
    client = _client()
    assert client.get(URL).status_code in (404, 405)
    assert _client("192.0.2.4").post(URL, json={}).status_code == 403
    assert client.post(URL, json={}, headers={"origin": "https://remote.example"}).status_code == 403
    with FileLock(str(state.local() / ".picker.lock")):
        assert client.post(URL, json={}).status_code == 409
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "synthetic-operator")
    assert client.post(URL, json={}).status_code in (401, 403)
    choose.assert_not_awaited()


@pytest.mark.parametrize("directory", [
    "", "/", "//unmounted/share", r"\\unmounted\share", "relative", "/path/../escape", "/tmp/dir\nanother",
    "file://remote/path", "file:///one/%0Anext", "ftp://remote/share", "smb://user:password@host/drive",
])
def test_rejects_unusable_or_ambiguous_paths(directory: str) -> None:
    with pytest.raises(ValueError):
        picker._local_path(directory)


def test_os_picker_uses_fixed_commands_and_strips_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "sensitive")
    monkeypatch.setenv("FORVEN_PROPR_API_KEY", "sensitive")
    monkeypatch.setenv("DISPLAY", ":123")
    assert "sensitive" not in picker._environment().values()
    for platform, expected in (("linux", "--directory"), ("darwin", "choose folder"), ("win32", "FolderBrowserDialog")):
        monkeypatch.setattr(picker, "sys", SimpleNamespace(platform=platform, executable=sys.executable))
        monkeypatch.setattr(picker.shutil, "which", lambda x: "/usr/bin/" + x)
        assert expected in " ".join(picker._command())
        assert "--ok-label" not in picker._command()  # Unsupported in the Zenity 4 folder dialog.
    assert picker._local_path("Q:\\Saved results\\") == "Q:\\Saved results"
    monkeypatch.setattr(picker, "sys", SimpleNamespace(platform="linux", executable=sys.executable))
    monkeypatch.delenv("DISPLAY")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    with pytest.raises(HTTPException) as exc:
        picker._command()
    assert exc.value.status_code == 503


def test_cancel_and_error_do_not_leak_output() -> None:
    assert picker._selection(1, b"", "/usr/bin/zenity") is None
    assert picker._selection(0, b"\r\n", "powershell") is None
    for code, value, status in [(2, b"private", 503), (0, b"private", 400), (0, b"\xff", 400)]:
        with pytest.raises(HTTPException) as exc:
            picker._selection(code, value, "zenity")
        assert exc.value.status_code == status
        assert "private" not in str(exc.value.detail)


def test_gvfs_uses_the_real_mounted_path_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(picker, "sys", SimpleNamespace(platform="linux"))
    # Simulate the mount registry only. Never connect to SMB.
    mount = PurePosixPath("/run/user/1000/gvfs") / "smb-share:server=files.test,share=Server%20Storage"
    directory = mount / "Forven Backup"
    mounts = [mount]
    monkeypatch.setattr(picker, "_mounts", lambda: mounts)
    expected = str(directory)
    assert picker._local_path(expected) == expected
    assert picker._local_path("smb://files.test/server%20storage/Forven%20Backup") == expected
    assert picker._selection(0, directory.as_uri().encode() + b"\n", "zenity") == expected
    for uri in ["smb://files.test/other/folder", "smb://elsewhere.test/server%20storage/backups",
                "smb://files.test/server%20storage/%2e%2e", "smb://files.test/server%20storage/a%2Fb"]:
        with pytest.raises(ValueError):
            picker._local_path(uri)
    mounts.append(mount.with_name(mount.name + ",user=second"))
    with pytest.raises(ValueError):
        picker._local_path("smb://files.test/Server%20Storage/backup")


@pytest.mark.parametrize("disconnected", [False, True])
def test_deadline_and_departure_reap_the_dialog(monkeypatch: pytest.MonkeyPatch, disconnected: bool) -> None:
    import threading

    released = threading.Event()
    process = Mock()
    process.poll.return_value = None
    process.kill.side_effect = released.set
    process.communicate.side_effect = lambda: (released.wait(5), None)
    monkeypatch.setattr(picker, "_SECONDS", 0)
    monkeypatch.setattr(picker, "_command", lambda: ["test-picker"])
    monkeypatch.setattr(picker.subprocess, "Popen", Mock(return_value=process))
    request = Mock(is_disconnected=AsyncMock(return_value=disconnected))
    if disconnected:
        assert asyncio.run(picker._choose(request)) is None
    else:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(picker._choose(request))
        assert exc.value.status_code == 408
    process.kill.assert_called_once()
    process.communicate.assert_called_once()
    assert released.is_set()


def test_picker_child_gets_eof_and_no_operator_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "sensitive")
    script = (
        "import os, sys\n"
        "assert 'FORVEN_OPERATOR_KEY' not in os.environ\n"
        "assert sys.stdin.buffer.read(1) == b''\n"
    )
    monkeypatch.setattr(picker, "_command", lambda: [sys.executable, "-I", "-c", script])
    monkeypatch.setattr(picker, "_SECONDS", 15)
    request = Mock(is_disconnected=AsyncMock(return_value=False))
    assert asyncio.run(picker._choose(request)) is None


def test_native_desktop_picker_script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise the shipped scripts without opening a modal window in CI."""
    if sys.platform == "darwin":
        program = picker._command()[-1]
        command = ["/usr/bin/osacompile", "-o", str(tmp_path / "picker.scpt"), "-e", program]
    elif sys.platform == "win32":
        command = picker._command()
        assert command[-1].count("$picker.ShowDialog()") == 1
        command[-1] = command[-1].replace("$picker.ShowDialog()", "[System.Windows.Forms.DialogResult]::Cancel")
        # Use the actual noninteractive child process, closed stdin, private
        # environment, deadline and cleanup. Only suppress the modal dialog.
        monkeypatch.setattr(picker, "_command", lambda: command)
        request = Mock(is_disconnected=AsyncMock(return_value=False))
        assert asyncio.run(picker._choose(request)) is None
        return
    else:
        monkeypatch.setenv("DISPLAY", ":123")
        monkeypatch.setattr(picker.shutil, "which", lambda name: None)
        compile(picker._command()[-1], "<folder-picker>", "exec")
        return
    result = subprocess.run(command, check=True, env=picker._environment(), timeout=30, capture_output=True)
    assert not result.stdout.strip()
