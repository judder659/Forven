"""Ask the local operator to choose an existing archive directory.

Browser directory handles have no absolute path. The server owns the desktop
dialog, never receives an initial path and never lists the host's files.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import unquote, urlsplit

from fastapi import HTTPException, Request
from filelock import FileLock, Timeout

from forven.api_security import is_loopback_host
from forven.storage_archive import state
from forven.storage_archive.codec import ArchiveError

_SECONDS = 180
_TITLE = "Choose a Forven archive folder"
_UNAVAILABLE = "No desktop folder picker available. Enter the full path to a mounted or mapped folder."
_INVALID = "Choose a dedicated folder on a mounted or mapped drive."
# Fixed scripts only. No browser input, path, secret or profile is interpolated.
_WINDOWS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Application]::EnableVisualStyles()
$picker = New-Object System.Windows.Forms.FolderBrowserDialog
$picker.Description = 'Choose a Forven archive folder'
$picker.ShowNewFolderButton = $false
try {
    if ($picker.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
        [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
        [Console]::WriteLine($picker.SelectedPath)
    }
} finally { $picker.Dispose() }
"""
_MAC = """try
    return POSIX path of (choose folder with prompt "Choose a Forven archive folder")
on error number -128
    return ""
end try"""
_TK = """import sys, tkinter
from tkinter import filedialog
root = tkinter.Tk()
root.withdraw()
folder = filedialog.askdirectory(parent=root, title="Choose a Forven archive folder", mustexist=True)
root.destroy()
sys.stdout.buffer.write(folder.encode("utf-8"))
"""


def _command() -> list[str]:
    if sys.platform == "win32":
        shell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        return [str(shell), "-NoProfile", "-NonInteractive", "-STA", "-Command", _WINDOWS]
    if sys.platform == "darwin":
        return ["/usr/bin/osascript", "-e", _MAC]
    if not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
        raise HTTPException(503, _UNAVAILABLE)
    if zenity := shutil.which("zenity"):
        return [zenity, "--file-selection", "--directory", "--title", _TITLE]
    if kdialog := shutil.which("kdialog"):
        return [kdialog, "--title", _TITLE, "--getexistingdirectory"]
    return [sys.executable, "-I", "-c", _TK]


def _environment() -> dict[str, str]:
    # The child only needs access to the local desktop. Do not forward the
    # launcher's exchange secrets, provider keys, or Python/module overrides.
    keep = {
        "PATH", "HOME", "DISPLAY", "WAYLAND_DISPLAY", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE",
        "DBUS_SESSION_BUS_ADDRESS", "XAUTHORITY", "XDG_CURRENT_DESKTOP", "XDG_RUNTIME_DIR", "XDG_DATA_DIRS",
        "SYSTEMROOT", "WINDIR", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "TMPDIR",
    }
    return {k: v for k, v in os.environ.items() if k.upper() in keep}


def _mounts() -> list[PurePosixPath]:
    root = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "gvfs"
    return [PurePosixPath(p) for p in root.glob("smb-share:*")]


def _mounted_share(text: str) -> str:
    """Resolve an SMB URI returned by a Linux chooser to exactly one existing GVfs mount.

    Only inspect the desktop's local mount names. Never contact a host, invoke a
    mount command, or interpret an entered path as a network address.
    """
    uri = urlsplit(text)
    if uri.username or uri.password or uri.port or uri.query or uri.fragment or not uri.hostname:
        raise ValueError(_INVALID)
    parts = [unquote(p, errors="strict") for p in uri.path.strip("/").split("/")]
    if any(p in ("", ".", "..") or "/" in p or "\\" in p for p in parts):
        raise ValueError(_INVALID)
    matches = []
    for item in _mounts():
        fields = {}
        for pair in item.name.removeprefix("smb-share:").split(","):
            key, _, value = pair.partition("=")
            fields[key] = unquote(value)
        if (
            fields.get("server", "").casefold() == uri.hostname.casefold()
            and fields.get("share", "").casefold() == parts[0].casefold()
            and not fields.get("port") and not fields.get("password")
        ):
            matches.append(item)
    if len(matches) != 1:
        raise ValueError(_INVALID)
    return str(matches[0].joinpath(*parts[1:]))


def _local_path(text: str) -> str:
    """Decode a file URI exactly once. A plain GVfs path may itself contain %20."""
    if sys.platform.startswith("linux") and text.startswith("smb://"):
        text = _mounted_share(text)
    if text.startswith("file://"):
        uri = urlsplit(text)
        if uri.netloc not in ("", "localhost") or uri.query or uri.fragment:
            raise ValueError(_INVALID)
        text = unquote(uri.path, errors="strict")
    if (
        not text or len(text) > 2048 or text != text.strip() or any(ord(c) < 32 or ord(c) == 127 for c in text)
        or text.startswith(("//", "\\\\")) or "://" in text
    ):
        raise ValueError(_INVALID)
    path = PureWindowsPath(text) if sys.platform == "win32" else PurePosixPath(text)
    if not path.is_absolute() or path == path.parent or ".." in path.parts:
        raise ValueError(_INVALID)
    return str(path)


def _selection(code: int, data: bytes, command: str) -> str | None:
    if code == 1 and Path(command).name in ("zenity", "kdialog") and not data:
        return None
    if code:
        raise HTTPException(503, _UNAVAILABLE)
    try:
        text = data.decode("utf-8-sig").removesuffix("\n").removesuffix("\r")
        return _local_path(text) if text else None
    except ValueError:
        raise HTTPException(400, _INVALID) from None


async def _choose(request: Request) -> str | None:
    command = _command()
    launch = asyncio.create_task(asyncio.to_thread(
        subprocess.Popen, command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=_environment(), cwd=Path.home(), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ))
    try:
        process = await asyncio.shield(launch)
    except asyncio.CancelledError:
        process = await launch
        process.kill()
        await asyncio.to_thread(process.communicate)
        raise
    # Avoid the Windows selector loop's missing subprocess support. Only one
    # picker can hold a reader, and abandoning a tab closes its dialog.
    output = asyncio.create_task(asyncio.to_thread(process.communicate))
    deadline = asyncio.get_running_loop().time() + _SECONDS
    try:
        while not output.done():
            await asyncio.wait({output}, timeout=0.25)
            if output.done():
                break
            if await request.is_disconnected():
                return None
            if asyncio.get_running_loop().time() >= deadline:
                raise HTTPException(408, "The folder picker timed out. Open it again to continue.")
        data, _ = output.result()
        return await asyncio.to_thread(_selection, process.returncode, data, command[0])
    finally:
        if process.poll() is None:
            process.kill()
        await asyncio.shield(output)


async def browse(request: Request) -> dict[str, str | None]:
    """Open one local dialog across API workers. A selection is only a draft."""
    origin = request.headers.get("origin")
    try:
        local_origin = not origin or is_loopback_host(urlsplit(origin).hostname or "invalid")
    except ValueError:
        local_origin = False
    if (
        not request.client or not request.client.host or not is_loopback_host(request.client.host)
        or not request.url.hostname or not is_loopback_host(request.url.hostname) or not local_origin
    ):
        raise HTTPException(403, "Open Settings on localhost to use the desktop folder picker.")
    try:
        with FileLock(str(state.local() / ".picker.lock"), timeout=0):
            return {"directory": await _choose(request)}
    except Timeout:
        raise HTTPException(409, "A folder picker is already open. Check your desktop.") from None
    except (OSError, ArchiveError, subprocess.SubprocessError):
        raise HTTPException(503, _UNAVAILABLE) from None
