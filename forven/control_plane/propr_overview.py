"""Read-only, deadline-bounded fan-out for the operator's Propr overview."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any, Callable

from forven.propr_accounts import matches_account, matches_attempt

Identity = tuple[bytes, str, str]


_Snapshot = tuple[Identity, float, float, str]
_VERIFIED: _Snapshot | None = None


_SECTIONS = ("positions", "orders", "trades", "attempts", "challenges")
_ACCOUNT_READS = frozenset({"status", "positions", "orders", "trades"})
_TIMEOUT_S = 10.0
_WORKERS = 3
_POOL = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="propr-overview")
_LOCK = threading.Lock()
_RUNNING: set[str] = set()
_FLIGHTS: dict[tuple[int, bytes], Future] = {}
_UNAVAILABLE = "Propr could not return this data. Refresh to retry."
_TIMEOUT = "Propr took too long to respond. Refresh to retry."
_BUSY = "A previous Propr read is still running. Refresh shortly."
_CHANGED = "The Propr connection or account changed. Refresh to load the current account."
_LIMITED = "Propr is limiting requests. Wait a moment before refreshing."


@dataclass
class _StatusJob:
    scope: bytes
    deadline: float
    future: Future = field(init=False)
    stopped: threading.Event = field(default_factory=threading.Event)

    def expired(self) -> bool:
        return self.stopped.is_set() or time.monotonic() >= self.deadline

    def stop(self, caller_deadline: float) -> None:
        # A slower caller can join a newer read with more time remaining.
        if caller_deadline < self.deadline:
            return
        # The wait can end before the worker's clock reaches the deadline.
        # Retain the worker's slot until it actually returns.
        with _LOCK:
            self.stopped.set()

    def result(self, caller_deadline: float) -> tuple[dict | None, str | None]:
        until = min(caller_deadline, self.deadline)
        try:
            return self.future.result(timeout=max(0, until - time.monotonic()))
        except TimeoutError:
            self.stop(caller_deadline)
            raise


_STATUS_JOB: _StatusJob | None = None


def _snapshot(propr: Any) -> _Snapshot | None:
    """Local scope only. An empty account may become known during the first read.

    The adapter's shared account cache is advisory, never a credential identity.
    Do not resolve an account over the network or change the trading cache here.
    """
    try:
        if not propr.propr_enabled():
            return None
        key = propr.get_api_key()
        if not key:
            return None
        override = str(os.environ.get("FORVEN_PROPR_ACCOUNT_ID") or "").strip() or str(
            propr._settings().get("propr_account_id") or ""
        ).strip()
        revision = propr.kv_get("forven:propr:connection_revision", "")
        scope = hashlib.sha256(json.dumps([key, propr.get_base_url(), override, revision]).encode()).digest()
        account, attempt, at = override, "", 0.0
        with propr._account_lock:
            cache = propr._account_cache
            if not override and 0 <= time.time() - cache["at"] < propr._ACCOUNT_CACHE_TTL_S and cache["account_id"]:
                account, attempt, at = str(cache["account_id"]), str(cache.get("attempt_id") or ""), cache["at"]
            kind = propr._account_type_cache.copy()
        return (scope, account, attempt), at, kind["at"], str(kind["type"] or "")
    except Exception:
        return None


def overview_identity(propr: Any) -> Identity | None:
    """Never attribute an adapter cache entry to a key merely because both exist."""
    current = _snapshot(propr)
    if not current:
        return None
    with _LOCK:
        return current[0] if current == _VERIFIED else (current[0][0], "", "")


def _current(propr: Any, start: Identity, job: _StatusJob) -> _Snapshot:
    if job.expired():
        raise TimeoutError
    current = _snapshot(propr)
    if job.expired():
        raise TimeoutError
    if not current or current[0][0] != start[0]:
        raise ValueError(_CHANGED)
    return current


def _verified_status(propr: Any, start: Identity, job: _StatusJob) -> dict:
    global _VERIFIED
    before = _current(propr, start, job)
    # Other workers can replace a key while this process still has the previous
    # account and paper verdict. Refresh through the adapter, never mutate its
    # trading caches or hold a lock over I/O. A genuinely cold adapter already
    # makes both reads during get_status().
    with _LOCK:
        unbound = before != _VERIFIED
    resolved = None
    account_type = None
    if unbound and (before[0][1] or before[3]):
        resolved = propr.resolve_account(force_refresh=True)
        if _current(propr, start, job)[0][1:] != (resolved[0], resolved[1] or ""):
            raise ValueError(_CHANGED)
        if before[3]:
            account_type = propr.get_account_type(force_refresh=True)
            _current(propr, start, job)
    status = propr.get_status()
    account = status.get("account_id")
    attempt = status.get("attempt_id")
    if not account and status.get("connection_error") and not start[1]:
        # The user profile can fail independently of challenge/account reads.
        _current(propr, start, job)
        account, attempt = resolved or propr.resolve_account(force_refresh=True)
    if job.expired():
        raise TimeoutError
    if account:
        if resolved and resolved != (account, attempt):
            raise ValueError(_CHANGED)
        if account_type and status.get("account_type") and status["account_type"] != account_type:
            raise ValueError(_CHANGED)
        after = _current(propr, start, job)
        if after[0] != (start[0], str(account), str(attempt or "")):
            raise ValueError(_CHANGED)
        if status.get("account_type") and status["account_type"] != after[3]:
            raise ValueError(_CHANGED)
        with _LOCK:
            if job.expired():
                raise TimeoutError
            _VERIFIED = after
    return status


def _status_job(propr: Any, start: Identity, deadline: float) -> _StatusJob | None:
    """Coalesce the first authenticated status read with standalone scorecards."""
    global _STATUS_JOB
    with _LOCK:
        if _STATUS_JOB:
            return _STATUS_JOB if _STATUS_JOB.scope == start[0] and not _STATUS_JOB.expired() else None
        if len(_RUNNING) >= _WORKERS or (not start[1] and _ACCOUNT_READS.intersection(_RUNNING)):
            return None
        job = _StatusJob(start[0], deadline)
        _RUNNING.add("status")
        try:
            job.future = _POOL.submit(_read, "status", lambda: _verified_status(propr, start, job))
        except RuntimeError:
            _RUNNING.remove("status")
            return None
        _STATUS_JOB = job
        return job


def ensure_overview_identity(propr: Any) -> Identity | None:
    """Return a verified account for the scorecard, without waiting for the page."""
    deadline = time.monotonic() + _TIMEOUT_S
    start = overview_identity(propr)
    if not start or start[1]:
        return start
    job = _status_job(propr, start, deadline)
    if not job:
        return None
    try:
        job.result(deadline)
    except TimeoutError:
        return None
    current = overview_identity(propr)
    return current if current and current[0] == start[0] and current[1] else None


def _empty(local: dict, error: str | None = None) -> dict:
    status = dict(local)
    result = {"status": status, **dict.fromkeys(_SECTIONS)}
    if error and status.get("enabled"):
        status.update(connected=False, orders_allowed=False, closes_allowed=False, connection_error=error)
        result["errors"] = dict.fromkeys(_SECTIONS, error)
    return result


def _read(name: str, call: Callable[[], Any]) -> tuple[Any, str | None]:
    global _STATUS_JOB
    try:
        data = call()
        if name == "status":
            if not isinstance(data, dict):
                return None, _UNAVAILABLE
            # The adapter also catches transport errors internally. Never forward
            # its raw exception text (which can include a URL or venue payload).
            data = dict(data)
            if data.get("connection_error") or not data.get("connected"):
                data["connection_error"] = "Could not verify the Propr connection. Check the key and retry."
            if data.get("account_error"):
                data["account_error"] = "Could not verify the Propr account. Check the active challenge and retry."
            if data.get("connection_error") or data.get("account_error") or not data.get("account_id"):
                data.update(orders_allowed=False, closes_allowed=False)
        elif not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
            return None, _UNAVAILABLE
        # One malformed section must not make FastAPI fail the entire response.
        json.dumps(data, allow_nan=False)
        return data, None
    except TimeoutError:
        return None, _TIMEOUT
    except Exception as exc:
        if getattr(exc, "status_code", None) == 429:
            return None, _LIMITED
        return None, _UNAVAILABLE
    finally:
        with _LOCK:
            _RUNNING.discard(name)
            if name == "status":
                _STATUS_JOB = None


def _collect(propr: Any, local: dict, start: Identity, deadline: float) -> tuple[Identity | None, dict]:
    calls = {
        "attempts": propr.list_challenge_attempts,
        "challenges": propr.list_challenges,
        "positions": propr.raw_positions,
        "orders": lambda: propr.list_orders(limit=50),
        "trades": lambda: propr.list_trades(limit=50),
    }
    result = _empty(local, _TIMEOUT)
    errors = result["errors"]
    errors["status"] = _TIMEOUT
    todo = list(calls)
    if start[1]:
        # Warm account: prioritize open exposure ahead of the challenge catalogue.
        todo.append(todo.pop(todo.index("challenges")))
    status = _status_job(propr, start, deadline)
    running: dict[Future, str] = {status.future: "status"} if status else {}
    if not status:
        errors["status"] = _BUSY
    scope = start
    limited = False
    while todo or running:
        if time.monotonic() >= deadline:
            break
        if limited:
            errors.update(dict.fromkeys(todo, _LIMITED))
            todo.clear()
        while todo and len(running) < _WORKERS:
            name = todo[0]
            # The adapter releases its account lock before cold discovery.
            # Allow only one account-dependent reader to discover it at a time.
            if not scope[1] and name in _ACCOUNT_READS:
                if "status" in running.values():
                    break
                errors[name] = "Check the active Propr challenge and refresh."
                todo.pop(0)
                continue
            with _LOCK:
                if len(_RUNNING) >= _WORKERS:
                    break
                todo.pop(0)
                if name in _RUNNING:
                    errors[name] = _BUSY
                    continue
                # An overdue call keeps its slot until it really returns. No
                # unbounded executor queue or extra copy on the next refresh.
                _RUNNING.add(name)
                try:
                    running[_POOL.submit(_read, name, calls[name])] = name
                except RuntimeError:
                    _RUNNING.remove(name)
                    errors[name] = _BUSY
        if not running:
            errors.update(dict.fromkeys(todo, _BUSY))
            break
        done, _ = wait(running, timeout=max(0, deadline - time.monotonic()), return_when=FIRST_COMPLETED)
        if not done:
            break
        current = overview_identity(propr)
        if not current or scope[0] != current[0] or (scope[1] and scope != current):
            return None, {}
        scope = current
        for future in done:
            name = running.pop(future)
            data, error = future.result()
            if error:
                limited |= error == _LIMITED
                errors[name] = error
            else:
                result[name] = data
                errors.pop(name, None)
    if status and status.future in running:
        status.stop(deadline)
    if "status" in errors:
        result["status"]["connection_error"] = errors["status"]
    if not errors:
        result.pop("errors")
    return scope, result


def _matches(propr: Any, scope: Identity, result: dict) -> bool:
    account, attempt = scope[1:]
    status = result["status"]
    if status.get("allow_live") != propr.allow_live():
        return False
    if status.get("account_id") and str(status["account_id"]) != account:
        return False
    if status.get("attempt_id") and str(status["attempt_id"]) != attempt:
        return False
    if attempt and result["attempts"] is not None:
        # A still-warm adapter cache may predate a credential replacement.
        matched = next((row for row in result["attempts"] if (
            propr._attempt_account_id(row) == account
            and propr._attempt_field(row, "id", "attemptId", "attempt_id") == attempt
        )), None)
        if not matched or not matches_attempt(matched, account, attempt):
            return False
        detail = matched.get("account")
        if isinstance(detail, dict) and detail.get("type") and status.get("account_type"):
            if str(detail["type"]).strip().lower() != status["account_type"]:
                return False
    for name in ("positions", "orders", "trades"):
        for row in result[name] or ():
            if not matches_account(row, account):
                return False
    return True


def _confirmed(propr: Any, start: Identity, scope: Identity | None, result: dict) -> bool:
    global _VERIFIED
    if not scope or scope != overview_identity(propr) or (start[1] and scope != start):
        return False
    if _matches(propr, scope, result):
        return True
    # A contradictory venue response invalidates this proof for later readers,
    # even if the next request cannot fetch the challenge list.
    with _LOCK:
        if _VERIFIED and _VERIFIED[0] == scope:
            _VERIFIED = None
    return False


def load_status(propr: Any) -> dict:
    """Serve the remote status route without requesting the other overview sections."""
    deadline = time.monotonic() + _TIMEOUT_S
    local = {"enabled": True}
    try:
        local = propr.get_status(include_remote=False)
        if not local.get("enabled") or not local.get("api_key_configured"):
            return local
        start = overview_identity(propr)
        if not start:
            return _empty(local, _UNAVAILABLE)["status"]
        job = _status_job(propr, start, deadline)
        if not job:
            return _empty(local, _BUSY)["status"]
        data, error = job.result(deadline)
        if error:
            return _empty(local, error)["status"]
        if not _confirmed(propr, start, overview_identity(propr), _empty(data)):
            return _empty(propr.get_status(include_remote=False), _CHANGED)["status"]
        return data
    except TimeoutError:
        return _empty(local, _TIMEOUT)["status"]
    except Exception:
        return _empty(local, _UNAVAILABLE)["status"]


def load_overview(propr: Any) -> dict:
    """Share only simultaneous refreshes. Never retain a completed overview."""
    deadline = time.monotonic() + _TIMEOUT_S
    try:
        local = propr.get_status(include_remote=False)
        if not local.get("enabled") or not local.get("api_key_configured"):
            return _empty(local)
        start = overview_identity(propr)
        if not start:
            return _empty(local, _UNAVAILABLE)
        key = (id(propr), start[0])
        with _LOCK:
            flight = _FLIGHTS.get(key)
            leader = flight is None
            if leader:
                flight = _FLIGHTS[key] = Future()
        if leader:
            try:
                flight.set_result(_collect(propr, local, start, deadline))
            except Exception:
                flight.set_result((start, _empty(local, _UNAVAILABLE)))
            finally:
                with _LOCK:
                    del _FLIGHTS[key]
        scope, result = flight.result(timeout=max(0, deadline - time.monotonic()))
        if not _confirmed(propr, start, scope, result):
            return _empty(propr.get_status(include_remote=False), _CHANGED)
        return result
    except TimeoutError:
        return _empty({"enabled": True}, _TIMEOUT)
    except Exception:
        return _empty({"enabled": True}, _UNAVAILABLE)
