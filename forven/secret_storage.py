from __future__ import annotations

import logging
import os
import sqlite3
import sys
import tempfile
import threading
from contextlib import closing
from pathlib import Path

from cryptography.fernet import Fernet
from filelock import FileLock

from forven import config as cfg


log = logging.getLogger("forven.secret_storage")
_ENCRYPTION_PREFIX = "fernet:"
_KEY_FILE_NAME = ".forven_key"


def _restrict_to_owner(path: Path) -> None:
    """Restrict a secret file to the current user only (audit 2026-06-22, L1).

    POSIX: chmod 0600. Windows: ``os.chmod`` only toggles the read-only bit and
    does NOT restrict ACLs, so on a multi-user/shared box the Fernet master key
    could be world-readable. Use icacls to drop inherited ACEs and grant the
    current user full control. Best-effort — never raises (a failure leaves the
    default ACL, which on a stock single-user box is already owner/SYSTEM/Admins).
    """
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    if not sys.platform.startswith("win"):
        return
    user = os.environ.get("USERNAME") or os.environ.get("USER")
    if not user:
        return
    try:
        import subprocess

        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
            check=False,
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:  # noqa: BLE001 — best-effort hardening
        log.debug("icacls hardening skipped for %s: %s", path, exc)

_CACHED_FERNET: Fernet | None = None
_CACHED_KEY_BYTES: bytes | None = None
_CACHED_KEY_PATH: Path | None = None
_KEY_LOCK = threading.RLock()


def _preferred_key_path() -> Path:
    """Return the preferred key-file path — outside any cloud-sync folder.

    Windows: %LOCALAPPDATA%\\Forven\\.forven_key (not synced by OneDrive/Drive).
    Others:  $XDG_CONFIG_HOME/forven/.forven_key, else ~/.config/forven/.forven_key.
    """
    if sys.platform.startswith("win"):
        local_appdata = os.environ.get("LOCALAPPDATA")
        if local_appdata:
            return Path(local_appdata) / "Forven" / _KEY_FILE_NAME
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "forven" / _KEY_FILE_NAME


def secret_config_dir() -> Path:
    """The operator-only folder holding the key file (outside FORVEN_HOME)."""
    return _preferred_key_path().parent


def _legacy_key_path() -> Path:
    return Path(cfg.FORVEN_HOME) / _KEY_FILE_NAME


def _key_path() -> Path:
    """Resolve the live key path.

    Prefers the non-synced path; falls back to the legacy in-home path when
    that's the only one present, so existing installs keep working until the
    first successful migration.
    """
    preferred = _preferred_key_path()
    if preferred.exists():
        return preferred
    legacy = _legacy_key_path()
    if legacy.exists():
        return legacy
    return preferred


def _publish_key(path: Path, key: bytes) -> None:
    """Publish a complete owner-only key under the caller's file lock."""
    Fernet(key)  # Do not copy a damaged legacy key over a recoverable setup.
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".forven-key-", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            _restrict_to_owner(temp)
            stream.write(key + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        if path.exists() or path.is_symlink():
            raise FileExistsError("The master key changed during setup. Retry the operation.")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _has_existing_encrypted_data() -> bool:
    """Check every credential store before first use, without generating a key."""
    auth = Path(cfg.AUTH_FILE)
    try:
        from forven.result_artifacts import open_result_file

        archive = cfg.FORVEN_HOME / "storage-archive/settings.json"
        try:
            archive.parent.lstat()
            with open(archive, "rb", opener=open_result_file) as settings:
                if _ENCRYPTION_PREFIX.encode() in settings.read():
                    return True
        except FileNotFoundError:
            pass
        for path in (auth, Path(cfg.CONFIG_FILE), *auth.parent.glob(auth.name + ".bak.*")):
            try:
                if _ENCRYPTION_PREFIX.encode() in path.read_bytes():
                    return True
            except FileNotFoundError:
                continue
        database = Path(cfg.FORVEN_DB)
        try:
            database.stat()
        except FileNotFoundError:
            return False
        # Use a read-only probe before startup, independently of the API and
        # KV layer (ordinary KV reads would recursively try to decrypt).
        uri = database.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kv'").fetchone():
                return False
            return conn.execute(
                "SELECT 1 FROM kv WHERE key IN ('forven:settings:secrets','forven:settings:api-keys') "
                "AND instr(value, ?) > 0 LIMIT 1", (_ENCRYPTION_PREFIX,),
            ).fetchone() is not None
    except (OSError, sqlite3.Error) as exc:
        raise RuntimeError(
            "Could not verify the existing credential stores. Check permissions or restore the original "
            "database and encryption key before retrying."
        ) from exc


def _load_fernet_key() -> tuple[bytes, Path | None]:
    """Resolve the key and its recovery path. Environment keys stay in memory."""
    if str(os.environ.get("FORVEN_NO_MASTER_KEY") or "").strip() == "1":
        raise RuntimeError("The master encryption key is not available in this process.")
    configured = str(os.environ.get("FORVEN_ENCRYPTION_KEY") or "").strip()
    if configured:
        return configured.encode("utf-8"), None

    cfg.ensure_dirs()
    preferred = _preferred_key_path()
    if preferred.exists():
        return preferred.read_bytes().strip(), preferred

    # Restoration, legacy migration and initial creation all compete for the
    # same destination. Recheck it while holding the cross-process lock.
    legacy = _legacy_key_path()
    try:
        preferred.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_path = preferred.with_suffix(preferred.suffix + ".lock")
        with FileLock(str(lock_path), timeout=10):
            if preferred.exists():
                return preferred.read_bytes().strip(), preferred
            if _CACHED_KEY_PATH == preferred and _CACHED_KEY_BYTES is not None:
                _publish_key(preferred, _CACHED_KEY_BYTES)
                log.warning("Restored this profile's missing local encryption key from memory.")
                return _CACHED_KEY_BYTES, preferred
            if legacy.exists():
                key = legacy.read_bytes().strip()
                _publish_key(preferred, key)
                log.info("Copied the legacy encryption key to its private directory.")
                return key, preferred
            if _has_existing_encrypted_data():
                raise RuntimeError(
                    f"Refusing to generate a fresh Fernet key at {preferred}: "
                    "encrypted data already exists but no matching key was found. "
                    f"Restore the original key to {preferred} or set "
                    "FORVEN_ENCRYPTION_KEY before continuing."
                )
            key = Fernet.generate_key()
            _publish_key(preferred, key)
            return key, preferred
    except OSError:
        if not preferred.exists() and legacy.exists():
            return legacy.read_bytes().strip(), legacy
        if not preferred.exists() and _CACHED_KEY_PATH == preferred and _CACHED_KEY_BYTES is not None:
            log.warning("Could not restore the local encryption key. Retain this process and restore the file.")
            return _CACHED_KEY_BYTES, preferred
        raise


def _get_fernet() -> Fernet:
    global _CACHED_FERNET, _CACHED_KEY_BYTES, _CACHED_KEY_PATH
    with _KEY_LOCK:
        key, path = _load_fernet_key()
        if _CACHED_FERNET is not None and _CACHED_KEY_BYTES == key and _CACHED_KEY_PATH == path:
            return _CACHED_FERNET
        # Construct first. A failed parse must never bind an invalid key to
        # the previous, still usable Fernet instance.
        cipher = Fernet(key)
        _CACHED_FERNET, _CACHED_KEY_BYTES, _CACHED_KEY_PATH = cipher, key, path
        return cipher


def _reset_cache_for_tests() -> None:
    global _CACHED_FERNET, _CACHED_KEY_BYTES, _CACHED_KEY_PATH
    with _KEY_LOCK:
        _CACHED_FERNET = _CACHED_KEY_BYTES = _CACHED_KEY_PATH = None


def is_encrypted_secret(value: object) -> bool:
    return isinstance(value, str) and value.startswith(_ENCRYPTION_PREFIX)


def encrypt_secret(value: str) -> str:
    secret = str(value or "")
    if not secret:
        return ""
    if is_encrypted_secret(secret):
        return secret
    token = _get_fernet().encrypt(secret.encode("utf-8")).decode("utf-8")
    return f"{_ENCRYPTION_PREFIX}{token}"


def decrypt_secret(value: str) -> str:
    secret = str(value or "")
    if not secret or not is_encrypted_secret(secret):
        return secret
    token = secret[len(_ENCRYPTION_PREFIX):].encode("utf-8")
    return _get_fernet().decrypt(token).decode("utf-8")
