"""Operator checks and bounded drive access for Settings > Data."""
from __future__ import annotations

import threading
import time
from concurrent.futures import Future
from typing import Callable

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from forven.api_security import is_loopback_host
from forven.storage_archive import direct, jobs, state, store, usage
from forven.storage_archive.codec import ArchiveError

_DRIVE = threading.Lock()
_DRIVE_SECONDS = 7.0


class StorageRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    revision: str = Field(min_length=1, max_length=64)


class TransferRequest(StorageRequest):
    preview_id: str = Field(min_length=1, max_length=64)


class FolderRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    directory: str = Field(min_length=1, max_length=2048)


class ArchiveRequest(StorageRequest, FolderRequest):
    backups: bool
    results: bool
    minimum_days: int = Field(ge=1, le=36500)
    automatic: bool
    remove_local: bool
    ticket: SecretStr | None = None
    passphrase: SecretStr | None = None


def _drive_call(action: Callable[[], dict]) -> dict:
    """Bound mount access. Only the caller may commit a returned result."""
    if not _DRIVE.acquire(blocking=False):
        raise HTTPException(503, "A drive check is still in progress. Check the mount and retry.")
    result: Future[dict] = Future()
    deadline = time.monotonic() + _DRIVE_SECONDS

    def run() -> None:
        try:
            result.set_result(action())
        except Exception as exc:
            result.set_exception(exc)
        finally:
            _DRIVE.release()

    try:
        threading.Thread(target=run, name="forven-drive-check", daemon=True).start()
    except RuntimeError:
        _DRIVE.release()
        raise
    try:
        value = result.result(timeout=max(0.0, deadline - time.monotonic()))
        if time.monotonic() >= deadline:
            raise TimeoutError
        return value
    except TimeoutError:
        raise HTTPException(503, state.OFFLINE) from None


def handle(
    action: str, body: StorageRequest | FolderRequest | None = None, *, request: Request | None = None,
) -> dict:
    try:
        job = None
        if action == "test" and isinstance(body, FolderRequest):
            return state.probe(body.directory, run_drive=_drive_call)
        if action == "save" and isinstance(body, ArchiveRequest):
            if body.passphrase is not None and (
                not request or (request.url.scheme != "https" and (
                    not request.client or not request.client.host or not is_loopback_host(request.client.host)
                    or not request.url.hostname or not is_loopback_host(request.url.hostname)
                ))
            ):
                raise HTTPException(403, "Connect through localhost or HTTPS to set the recovery passphrase.")
            state.configure(
                body.revision, body.model_dump(include=set(state.PUBLIC)),
                ticket=body.ticket.get_secret_value() if body.ticket else None,
                passphrase=body.passphrase.get_secret_value() if body.passphrase else None,
                run_drive=_drive_call,
            )
        elif action == "disconnect" and isinstance(body, StorageRequest):
            state.disconnect(body.revision)
        elif action == "preview" and isinstance(body, StorageRequest):
            job = jobs.start(body.revision)
        elif action == "run" and isinstance(body, TransferRequest):
            job = jobs.start(body.revision, preview_id=body.preview_id)
        elif action not in {"status", "refresh"}:
            raise HTTPException(400, "Check the requested storage action.")
        current = state.current()
        stream = store.direct_backups(current)
        return {
            "revision": current["revision"], "archive": state.public(current),
            "backup_route": "direct" if stream else "local",
            "database_backup": direct.status(state.profile(), current),
            "usage": usage.status(refresh=action == "refresh", direct=stream),
            "job": job or jobs.status(current["revision"]),
        }
    except ArchiveError as exc:
        code = 409 if str(exc) in (state.CHANGED, jobs.BUSY, jobs.PREVIEW_CHANGED) else 400
        raise HTTPException(code, str(exc)) from None
    except (OSError, RuntimeError, ValueError, TypeError):
        raise HTTPException(503, "Storage unavailable. Check folder access and free space, then retry.") from None
