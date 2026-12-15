"""Cross-process singleton locks for the gateway, daemon and runtime."""

from __future__ import annotations

import os
import stat
import threading
from contextlib import suppress
from pathlib import Path
from weakref import WeakSet

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None


_OPEN: WeakSet[ServiceLock] = WeakSet()
_GUARD = threading.RLock()


def _after_fork() -> None:
    # flock belongs to the open file description shared across fork. Closing
    # the child's copy is safe. LOCK_UN or truncation would change the parent's
    # ownership and retaining the fd would outlive a dead owner.
    global _GUARD
    for lock in list(_OPEN):
        fd, lock._fd = lock._fd, None
        if fd is not None:
            with suppress(OSError):
                os.close(fd)
    _OPEN.clear()
    _GUARD = threading.RLock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=lambda: _GUARD.acquire(), after_in_parent=lambda: _GUARD.release(), after_in_child=_after_fork,
    )


def read_service_pid(path: Path) -> int | None:
    """Read only the advisory PID, never the byte reserved for ownership."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        # A buffered read can cross the mandatory Windows lock at byte 1024
        # even when the caller asks for only the first few bytes.
        with path.open("rb", buffering=0) as handle:
            raw = handle.read(65)
        if len(raw) > 64 or not raw.strip().isdigit():
            return None
        pid = int(raw)
        return pid if pid > 0 else None
    except (OSError, ValueError):
        return None


class ServiceLock:
    """Keep a stable lock file across handoffs. The PID is advisory only."""

    def __init__(self, path: Path, *, offset: int = 1024) -> None:
        self.path = path
        self._offset = offset
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def _open_locked(self, *, create: bool) -> int | None:
        """Return the exclusive descriptor or None when another owner holds it."""
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise OSError(f"Refusing a linked service lock at {self.path}")
        fd = os.open(
            self.path, (os.O_CREAT if create else 0) | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
            0o600,
        )
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError(f"Expected a dedicated service lock at {self.path}")
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                elif msvcrt is not None:
                    # Windows denies reads in the locked region. Keep the
                    # original byte far above the PID that launchers read.
                    os.lseek(fd, self._offset, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:  # pragma: no cover
                    raise RuntimeError("Cannot start a singleton service without file locking")
            except (BlockingIOError, PermissionError):
                return None
            locked, fd = fd, -1
            return locked
        finally:
            if fd >= 0:
                os.close(fd)

    def clear_stale_pid(self, expected_pid: int) -> bool:
        """Clear a previously verified dead PID only if no successor has claimed the file."""
        with _GUARD:
            if self.held:
                return False
            fd = self._open_locked(create=False)
            if fd is None:
                return False
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                if os.read(fd, 64).strip() != str(expected_pid).encode("ascii"):
                    return False
                os.ftruncate(fd, 0)
                return True
            finally:
                os.close(fd)

    def try_acquire(self) -> bool:
        with _GUARD:
            if self.held:
                return False
            fd = self._open_locked(create=True)
            if fd is None:
                return False
            try:
                os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)
                pid = str(os.getpid()).encode("ascii")
                if os.write(fd, pid) != len(pid):
                    raise OSError("Incomplete PID in service lock")
                _OPEN.add(self)
                self._fd, fd = fd, -1
                return True
            finally:
                if fd >= 0:
                    os.close(fd)

    def release(self) -> None:
        with _GUARD:
            fd, self._fd = self._fd, None
            if fd is None:
                return
            _OPEN.discard(self)
            # Clear the PID while we still own the lock. Unlinking after
            # release could leave a successor holding an unlinked inode.
            with suppress(OSError):
                os.ftruncate(fd, 0)
            with suppress(OSError):
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif msvcrt is not None:
                    os.lseek(fd, self._offset, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            with suppress(OSError):
                os.close(fd)
