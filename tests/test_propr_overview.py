"""Exercise actual Propr read paths with an in-memory venue and no network."""
from __future__ import annotations

import json
import threading
import time
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import pytest

from forven.control_plane import propr_overview as overview
from forven.exchange import propr

_ATTEMPT = {"id": "challenge-A", "accountId": "acct-A", "status": "active",
            "account": {"type": "funded", "marginBalance": "123.45"}}
_USER = "/users/me"
_ATTEMPTS = "/challenge-attempts"
_POSITIONS = "/accounts/acct-A/positions"
_ORDERS = "/accounts/acct-A/orders"
_TRADES = "/accounts/acct-A/trades"


class Venue:
    def __init__(self) -> None:
        self.key = "synthetic-secret"
        self.revision = ""
        self.calls: list[tuple[str, str, dict]] = []
        self.rows: dict[str, Any] = {
            _USER: {"userId": "user-A"}, _ATTEMPTS: [_ATTEMPT], "/challenges": [],
            _ATTEMPTS + "/challenge-A": _ATTEMPT,
            _POSITIONS: [{"asset": "BTC", "quantity": "2"}, {"asset": "ETH", "quantity": "0"}],
            _ORDERS: [{"orderId": "order-A"}], _TRADES: [{"tradeId": "trade-A"}],
        }

    def read(self, method: str, path: str, **kwargs: Any) -> Any:
        self.calls.append((method, path, kwargs))
        response = self.rows[path]
        if isinstance(response, Exception):
            raise response
        return response() if callable(response) else response

    def warm(self) -> None:
        # A public first read pins the adapter's cached values to this credential.
        # A pre-populated cache on its own is never an authenticated warm read.
        verified = overview.ensure_overview_identity(propr)
        assert verified and verified[1:] == ("acct-A", "challenge-A")
        self.calls.clear()


@pytest.fixture
def venue(monkeypatch: pytest.MonkeyPatch) -> Venue:
    fake = Venue()
    monkeypatch.delenv("FORVEN_PROPR_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("FORVEN_ALLOW_PROPR_LIVE", raising=False)
    monkeypatch.setattr(propr, "propr_enabled", lambda: True)
    monkeypatch.setattr(propr, "get_api_key", lambda: fake.key)
    monkeypatch.setattr(propr, "get_base_url", lambda: "https://example.invalid/v1")
    monkeypatch.setattr(propr, "_settings", lambda: {})
    monkeypatch.setattr(propr, "kv_get", lambda key, default: fake.revision)
    monkeypatch.setattr(propr, "_account_cache", {"account_id": None, "attempt_id": None, "at": 0.0})
    monkeypatch.setattr(propr, "_account_type_cache", {"type": None, "at": 0.0})
    monkeypatch.setattr(propr, "_request", fake.read)
    return fake


def _drain() -> None:
    until = time.monotonic() + 3
    while overview._RUNNING and time.monotonic() < until:
        time.sleep(0.005)
    assert not overview._RUNNING


def test_disconnected_and_disabled_skip_all_remote_reads(venue: Venue, monkeypatch: pytest.MonkeyPatch) -> None:
    venue.key = ""
    out = overview.load_overview(propr)
    assert out == {"status": propr.get_status(include_remote=False), **dict.fromkeys(overview._SECTIONS)}
    assert overview.overview_identity(propr) is None
    venue.key = "synthetic-secret"
    monkeypatch.setattr(propr, "propr_enabled", lambda: False)
    assert overview.load_overview(propr)["status"] == {"enabled": False}
    assert overview.overview_identity(propr) is None
    assert not venue.calls


def test_cold_reads_overlap_without_duplicate_account_resolution(venue: Venue) -> None:
    phase = threading.Barrier(3, timeout=3)
    # Only the first attempt list call joins the initial three readers. The
    # adapter internally needs one more list read to resolve a cold account.
    def synchronize(path: str) -> Any:
        value = initial[path]
        venue.rows[path] = value
        phase.wait()
        return value

    initial = dict(venue.rows)
    for path in (_USER, _ATTEMPTS, "/challenges"):
        venue.rows[path] = lambda path=path: synchronize(path)
    scope = overview.overview_identity(propr)
    assert scope and scope[1:] == ("", "") and not venue.calls
    out = overview.load_overview(propr)
    assert "errors" not in out
    assert out["status"] == {
        **propr.get_status(include_remote=False), "connected": True, "user_id": "user-A",
        "account_id": "acct-A", "attempt_id": "challenge-A", "account_value": 123.45,
        "attempt_status": "active", "account_type": "funded",
        "orders_allowed": False, "closes_allowed": True,
    }
    assert out["positions"] == [{"asset": "BTC", "quantity": "2"}]
    assert out["orders"] == venue.rows[_ORDERS] and out["trades"] == venue.rows[_TRADES]
    assert out["attempts"] == [_ATTEMPT] and out["challenges"] == []
    assert overview.overview_identity(propr) == (scope[0], "acct-A", "challenge-A")
    assert Counter(path for _, path, _ in venue.calls) == {
        _USER: 1, _ATTEMPTS: 2, _ATTEMPTS + "/challenge-A": 2,
        "/challenges": 1, _POSITIONS: 1, _TRADES: 1, _ORDERS: 1,
    }
    for method, path, kwargs in venue.calls:
        assert method == "GET" and kwargs["breaker"] is propr.propr_account_breaker
        if path in {_ORDERS, _TRADES}:
            assert kwargs["params"] == {"limit": 50}


def test_errors_do_not_leak_or_hide_other_sections(venue: Venue) -> None:
    venue.rows[_USER] = propr.ProprApiError(401, venue.key)
    venue.rows[_TRADES] = RuntimeError(f"Sensitive /tmp/private-file {venue.key}")
    venue.rows[_ORDERS] = [{"price": float("nan")}]
    out = overview.load_overview(propr)
    assert out["status"]["connected"] is False and out["status"]["connection_error"]
    assert out["status"]["orders_allowed"] is False and out["status"]["closes_allowed"] is False
    assert out["positions"][0]["asset"] == "BTC" and out["attempts"] == [_ATTEMPT]
    assert set(out["errors"]) == {"trades", "orders"}
    assert out["orders"] is None and out["trades"] is None
    text = json.dumps(out, allow_nan=False)
    assert venue.key not in text and "private-file" not in text


def test_no_account_does_not_look_connected_to_a_tradable_book(venue: Venue) -> None:
    venue.rows[_ATTEMPTS] = []
    out = overview.load_overview(propr)
    assert out["status"]["connected"] and out["status"]["account_error"]
    assert out["status"]["orders_allowed"] is False and out["status"]["closes_allowed"] is False
    assert out["attempts"] == [] and out["positions"] is None
    assert not any(path.startswith("/accounts/") for _, path, _ in venue.calls)
    assert sum(path == _ATTEMPTS for _, path, _ in venue.calls) == 2


def test_simultaneous_readers_share_only_inflight_work(venue: Venue, monkeypatch: pytest.MonkeyPatch) -> None:
    venue.warm()
    waiting = threading.Event()
    arrived = threading.Event()
    release = threading.Event()

    class ObservedFlight(Future):
        def result(self, timeout: float | None = None) -> Any:
            if not self.done():
                waiting.set()
            return super().result(timeout=timeout)

    def order_read() -> list:
        arrived.set()
        assert release.wait(3)
        return [{"orderId": "first"}]

    monkeypatch.setattr(overview, "Future", ObservedFlight)
    venue.rows[_ORDERS] = order_read
    with ThreadPoolExecutor(max_workers=2) as callers:
        first = callers.submit(overview.load_overview, propr)
        try:
            assert arrived.wait(2)
            other = callers.submit(overview.load_overview, propr)
            assert waiting.wait(2)
        finally:
            release.set()
        assert first.result() == other.result()
    assert len(venue.calls) == 7 and not overview._FLIGHTS
    venue.rows[_ORDERS] = []
    assert overview.load_overview(propr)["orders"] == []
    assert len(venue.calls) == 14


@pytest.mark.parametrize("change", ["key", "remove", "base", "override", "cache", "permission"])
def test_midflight_account_changes_discard_remote_data(
    venue: Venue, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    venue.warm()
    def swap() -> list:
        if change in ("key", "remove"):
            venue.key = "another-key" if change == "key" else ""
        elif change == "base":
            monkeypatch.setattr(propr, "get_base_url", lambda: "https://other.invalid")
        elif change == "override":
            monkeypatch.setenv("FORVEN_PROPR_ACCOUNT_ID", "acct-B")
        elif change == "cache":
            propr._account_cache.update(account_id="acct-B", attempt_id="challenge-B")
        else:
            monkeypatch.setenv("FORVEN_ALLOW_PROPR_LIVE", "1")
        return [{"orderId": "stale"}]

    venue.rows[_ORDERS] = swap
    out = overview.load_overview(propr)
    _drain()
    assert all(out[key] is None for key in overview._SECTIONS)
    assert not out["status"]["connected"] and not out["status"]["closes_allowed"]
    assert "acct-A" not in json.dumps(out) and "stale" not in json.dumps(out)


def test_previous_credential_account_cache_cannot_supply_a_different_book(venue: Venue) -> None:
    venue.warm()
    venue.key = "replacement"
    venue.rows[_ATTEMPTS] = [{"accountId": "acct-B", "id": "challenge-B"}]
    out = overview.load_overview(propr)
    assert "acct-A" not in json.dumps(out) and out["positions"] is None
    assert not out["status"]["orders_allowed"] and not out["status"]["closes_allowed"]


def test_timed_out_section_never_supplies_old_rows_or_blocks_other_sections(
    venue: Venue, monkeypatch: pytest.MonkeyPatch,
) -> None:
    venue.warm()
    release = threading.Event()
    def delayed() -> list:
        assert release.wait(4)
        return [{"orderId": "late"}]

    venue.rows[_ORDERS] = delayed
    monkeypatch.setattr(overview, "_TIMEOUT_S", 0.2)
    started = time.monotonic()
    try:
        out = overview.load_overview(propr)
        assert time.monotonic() - started < 1.5
        assert out["orders"] is None and "too long" in out["errors"]["orders"]
        assert out["positions"] and out["trades"] and out["status"]["connected"]
        again = overview.load_overview(propr)
        assert again["orders"] is None and again["trades"]
        assert sum(path == _ORDERS for _, path, _ in venue.calls) == 1
    finally:
        release.set()
        _drain()
    assert out["orders"] is None
    venue.rows[_ORDERS] = []
    assert overview.load_overview(propr)["orders"] == []


def test_blocked_transport_cannot_build_an_executor_backlog(venue: Venue, monkeypatch: pytest.MonkeyPatch) -> None:
    venue.warm()
    release = threading.Event()
    def blocked() -> list:
        assert release.wait(4)
        raise propr.ProprApiError(0, "Transport timeout")

    for path in (_USER, _ATTEMPTS, _POSITIONS):
        venue.rows[path] = blocked
    monkeypatch.setattr(overview, "_TIMEOUT_S", 0.2)
    try:
        first = overview.load_overview(propr)
        assert first["status"]["connected"] is False and first["status"]["closes_allowed"] is False
        for _ in range(12):
            assert overview.load_overview(propr)["positions"] is None
        assert len(venue.calls) == 3
    finally:
        release.set()
        _drain()
    assert len(venue.calls) == 3


def test_venue_rate_limit_stops_queued_reads(venue: Venue) -> None:
    venue.warm()
    # A surfaced 429 has already spent the adapter's own transport retries.
    # Keep the other two reads occupied until the limit is known.
    release = threading.Event()
    def other() -> list:
        assert release.wait(3)
        return []
    venue.rows[_POSITIONS] = other
    venue.rows[_USER] = other
    venue.rows[_ATTEMPTS] = propr.ProprApiError(429, venue.key)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(overview.load_overview, propr)
        try:
            until = time.monotonic() + 2
            while len(venue.calls) < 3 and time.monotonic() < until:
                time.sleep(0.005)
            assert len(venue.calls) == 3
        finally:
            release.set()
        out = future.result()
    assert "limiting" in out["errors"]["attempts"]
    assert out["orders"] is None and out["trades"] is None
    assert not any(path in (_ORDERS, _TRADES, "/challenges") for _, path, _ in venue.calls)
    assert venue.key not in json.dumps(out)


def test_current_account_replaces_no_stale_paper_permission(venue: Venue) -> None:
    venue.warm()
    propr._account_type_cache.update(type="paper")
    # Even an explicit verification can report a paper type that contradicts
    # the list of funded attempts. Preserve the denial until both agree.
    venue.rows[_ATTEMPTS + "/challenge-A"] = {**_ATTEMPT, "account": {"type": "paper"}}
    out = overview.load_overview(propr)
    assert not out["status"]["orders_allowed"]
    assert out["status"]["connection_error"]
    assert not out["status"]["connected"]


def test_independent_status_exception_keeps_sibling_reads(venue: Venue) -> None:
    venue.warm()
    venue.rows[_USER] = RuntimeError(venue.key)
    out = overview.load_overview(propr)
    assert out["status"]["connected"] is False and out["status"]["connection_error"]
    assert out["status"]["orders_allowed"] is False and out["status"]["closes_allowed"] is False
    assert out["positions"] and out["orders"] and out["trades"]
    assert venue.key not in json.dumps(out)


@pytest.mark.parametrize("rotation", ["key", "revision", "first-read"])
def test_foreign_warm_paper_cache_cannot_survive_unavailable_verification(
    venue: Venue, rotation: str,
) -> None:
    if rotation != "first-read":
        assert overview.load_overview(propr)["status"]["account_id"] == "acct-A"
    propr._account_cache.update(account_id="acct-A", attempt_id="challenge-A", at=time.time())
    propr._account_type_cache.update(type="paper", at=time.time())
    if rotation == "key":
        venue.key = "another"
    else:
        venue.revision = "external-worker-change"
    venue.calls.clear()
    venue.rows[_ATTEMPTS] = propr.ProprApiError(503, venue.key)
    result = overview.load_overview(propr)
    assert result["status"]["orders_allowed"] is False
    assert result["status"]["closes_allowed"] is False
    assert result["positions"] is None and result["orders"] is None and result["trades"] is None
    assert "acct-A" not in json.dumps(result) and "paper" not in json.dumps(result)
    assert overview.overview_identity(propr)[1:] == ("", "")
    assert not any("/accounts/" in path for _, path, _ in venue.calls)


def test_revision_rotation_revalidates_without_switching_cached_ledger_ownership(venue: Venue) -> None:
    first = overview.load_overview(propr)
    assert first["status"]["account_id"] == "acct-A"
    before = overview.overview_identity(propr)
    venue.revision = "changed-in-another-process"
    next_scope = overview.overview_identity(propr)
    assert next_scope and next_scope[0] != before[0] and next_scope[1:] == ("", "")
    venue.rows[_ATTEMPTS] = propr.ProprApiError(503, venue.key)
    assert overview.ensure_overview_identity(propr) is None
    book = {"id": "challenge-B", "accountId": "acct-B", "status": "active",
            "account": {"type": "funded", "marginBalance": "321.0"}}
    venue.rows[_ATTEMPTS] = [book]
    venue.rows[_ATTEMPTS + "/challenge-B"] = book
    for name in ("positions", "orders", "trades"):
        venue.rows["/accounts/acct-B/" + name] = []
    propr._account_type_cache.update(type="paper", at=time.time())
    fresh = overview.ensure_overview_identity(propr)
    assert fresh == (next_scope[0], "acct-B", "challenge-B")
    venue.calls.clear()
    assert overview.ensure_overview_identity(propr) == fresh
    assert not venue.calls
    result = overview.load_overview(propr)
    assert result["status"]["account_id"] == "acct-B"
    assert result["status"]["account_type"] == "funded"
    assert result["status"]["orders_allowed"] is False
    assert result["status"]["closes_allowed"] is True
    assert "acct-A" not in json.dumps(result)
    assert len(venue.calls) == 7


def test_remote_status_uses_only_the_scoped_status_reader(venue: Venue, monkeypatch: pytest.MonkeyPatch) -> None:
    venue.key = ""
    assert overview.load_status(propr) == propr.get_status(include_remote=False)
    assert overview.ensure_overview_identity(propr) is None
    monkeypatch.setattr(propr, "propr_enabled", lambda: False)
    venue.key = "another"
    assert overview.load_status(propr) == {"enabled": False}
    assert not venue.calls
    monkeypatch.setattr(propr, "propr_enabled", lambda: True)
    actual = overview.load_status(propr)
    assert actual["account_id"] == "acct-A"
    assert actual["orders_allowed"] is False and actual["closes_allowed"] is True
    assert Counter(path for _, path, _ in venue.calls) == {
        _USER: 1, _ATTEMPTS: 1, _ATTEMPTS + "/challenge-A": 2
    }
    venue.calls.clear()
    venue.revision = "stored-elsewhere"
    venue.rows[_ATTEMPTS] = propr.ProprApiError(503, venue.key)
    denied = overview.load_status(propr)
    assert not denied["connected"] and not denied["orders_allowed"] and not denied["closes_allowed"]
    assert denied["connection_error"] and venue.key not in json.dumps(denied)
    assert "acct-A" not in json.dumps(denied)
    assert [path for _, path, _ in venue.calls] == [_ATTEMPTS]


def test_standalone_scorecard_and_overview_share_a_cold_resolution(venue: Venue) -> None:
    waiting, listed = threading.Event(), threading.Event()
    def user() -> dict:
        waiting.set()
        assert listed.wait(3)
        return {"userId": "user-A"}

    def attempts() -> list:
        listed.set()
        return [_ATTEMPT]

    venue.rows[_USER] = user
    venue.rows[_ATTEMPTS] = attempts
    with ThreadPoolExecutor(max_workers=2) as pool:
        resolution = pool.submit(overview.ensure_overview_identity, propr)
        assert waiting.wait(2)
        combined = pool.submit(overview.load_overview, propr)
        assert combined.result(timeout=4)["status"]["account_id"] == "acct-A"
        assert resolution.result(timeout=4)[1:] == ("acct-A", "challenge-A")
    assert len(venue.calls) == 9
    assert sum(path == _USER for _, path, _ in venue.calls) == 1


@pytest.mark.parametrize("outcome", ["revision", "timeout", "early_timeout"])
def test_late_discovery_cannot_bind_or_continue_reading_an_obsolete_attempt(
    venue: Venue, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    venue.warm()
    venue.revision = "new-revision"
    waiting, release = threading.Event(), threading.Event()
    def delayed() -> list:
        waiting.set()
        assert release.wait(3)
        return [{"id": "challenge-late", "accountId": "acct-late", "status": "active"}]

    venue.rows[_ATTEMPTS] = delayed
    if outcome != "revision":
        monkeypatch.setattr(overview, "_TIMEOUT_S", 0.2)
    if outcome == "early_timeout":
        # A timed wait can expire before the next monotonic clock tick on Windows.
        monkeypatch.setattr(overview, "time", SimpleNamespace(time=time.time, monotonic=lambda: 100.0))
    with ThreadPoolExecutor(max_workers=1) as caller:
        resolution = caller.submit(overview.ensure_overview_identity, propr)
        try:
            assert waiting.wait(2)
            if outcome == "revision":
                venue.revision = "changed-again"
                release.set()
            assert resolution.result(timeout=2) is None
        finally:
            release.set()
            _drain()
    assert [path for _, path, _ in venue.calls] == [_ATTEMPTS]
    assert overview.overview_identity(propr)[1:] == ("", "")


@pytest.mark.parametrize("view", ["status", "overview"])
def test_timed_out_status_keeps_its_slot_but_cannot_verify_an_account(
    venue: Venue, monkeypatch: pytest.MonkeyPatch, view: str,
) -> None:
    venue.warm()
    venue.revision = "new-revision"
    release = threading.Event()

    def delayed() -> list:
        assert release.wait(3)
        return [_ATTEMPT]

    venue.rows[_ATTEMPTS] = delayed
    monkeypatch.setattr(overview, "_TIMEOUT_S", 0.2)
    monkeypatch.setattr(overview, "time", SimpleNamespace(time=time.time, monotonic=lambda: 100.0))
    try:
        status = overview.load_status(propr) if view == "status" else overview.load_overview(propr)["status"]
        assert not status["connected"] and status["connection_error"] == overview._TIMEOUT
        assert overview.load_status(propr)["connection_error"] == overview._BUSY
    finally:
        release.set()
        _drain()
    assert all(path in {_ATTEMPTS, "/challenges"} for _, path, _ in venue.calls)
    assert overview.overview_identity(propr)[1:] == ("", "")
    assert overview.ensure_overview_identity(propr)[1:] == ("acct-A", "challenge-A")


def test_shorter_wait_cannot_cancel_another_readers_valid_discovery(
    venue: Venue, monkeypatch: pytest.MonkeyPatch,
) -> None:
    waiting, release = threading.Event(), threading.Event()

    def delayed() -> list:
        waiting.set()
        assert release.wait(3)
        return [_ATTEMPT]

    venue.rows[_ATTEMPTS] = delayed
    with ThreadPoolExecutor(max_workers=1) as caller:
        first = caller.submit(overview.ensure_overview_identity, propr)
        try:
            assert waiting.wait(2)
            monkeypatch.setattr(overview, "_TIMEOUT_S", 0.0)
            assert overview.load_status(propr)["connection_error"] == overview._TIMEOUT
        finally:
            release.set()
        assert first.result(timeout=2)[1:] == ("acct-A", "challenge-A")
    assert sum(path == _ATTEMPTS for _, path, _ in venue.calls) == 1


def test_account_override_does_not_inherit_old_paper_type(venue: Venue, monkeypatch: pytest.MonkeyPatch) -> None:
    venue.warm()
    propr._account_type_cache.update(type="paper", at=time.time())
    monkeypatch.setenv("FORVEN_PROPR_ACCOUNT_ID", "acct-explicit")
    status = overview.load_status(propr)
    assert status["account_id"] == "acct-explicit"
    assert status["account_type"] is None
    assert status["orders_allowed"] is False and status["closes_allowed"] is True
    assert overview.overview_identity(propr)[1:] == ("acct-explicit", "")
    assert [path for _, path, _ in venue.calls] == [_USER]
