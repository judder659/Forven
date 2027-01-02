"""Read-only Propr scorecards stay responsive without changing trading evidence."""
from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from forven import db, policy, propr_mirror as mirror, propr_scorecard as sc
from tests.test_propr_scorecard import FakeVenue, JOINED, _insert_strategy, _insert_trade


@pytest.fixture
def cache(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> list:
    identity = [(b"fixture", "account-one", "attempt-one"), "manual", ()]
    monkeypatch.setattr(sc, "_scope", lambda: tuple(identity), raising=False)
    sc.invalidate_scorecard()
    yield identity
    sc.invalidate_scorecard()


def test_manual_projection_skips_all_track_evidence_and_keeps_attribution(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _insert_strategy("S1", "paper")
    _insert_trade("E1", "S1", entry=100, exit_=115, stop=95)
    _insert_trade("E2", "S1", entry=100, exit_=90, stop=95, opened="2025-01-01T00:00:00Z")
    _insert_trade("E3", "S1", entry=100, exit_=90, stop=95)
    with db.get_db() as conn:
        conn.execute("""UPDATE trades SET signal_data='{"stop_loss":95,"paper_test_simulation":true}'
                        WHERE id='E3'""")
    args = dict(roster={"S1": JOINED}, state={}, starting_balance=5000, equity=5100)
    full = sc.build_scorecard(FakeVenue([], []), **args)
    monkeypatch.setattr(sc, "forward_records", lambda: pytest.fail("manual view loaded track records"))
    summary = sc.build_scorecard(FakeVenue([], []), **args, include_track_record=False)
    assert summary["track_record"]["included"] is False and summary["track_record"]["strategies"] == []
    assert full["track_record"]["strategies"][0]["strategy_id"] == "S1"
    assert summary["strategies"][0]["forward"]["mean_r"] == 3
    for key in ("strategies", "trades", "account", "fidelity", "inactive_roster"):
        assert summary[key] == full[key]


def test_cold_polls_coalesce_and_full_projection_cannot_use_summary(
    cache: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, release = threading.Event(), threading.Event()
    calls: list[bool] = []

    def build(*, include_track_record: bool = True) -> dict:
        calls.append(include_track_record)
        assert threading.current_thread().daemon
        started.set()
        assert release.wait(3)
        return {"full": include_track_record}

    monkeypatch.setattr(sc, "_build_now", build)
    request = dict(include_track_record=False, background=True)
    try:
        assert sc.get_scorecard(**request) == {"pending": True}
        assert started.wait(3)
        with ThreadPoolExecutor(max_workers=6) as callers:
            assert all(v == {"pending": True} for v in callers.map(lambda _: sc.get_scorecard(**request), range(15)))
        assert calls == [False]
        future = sc._active[False].future
    finally:
        release.set()
    assert future.result(timeout=3) == {"full": False}
    assert sc.get_scorecard(**request) == {"full": False}
    assert sc.get_scorecard(background=True) == {"pending": True}
    assert sc.get_scorecard() == {"full": True}
    assert calls == [False, True]


@pytest.mark.parametrize("change", ["roster", "credential", "account", "invalidate"])
def test_an_old_build_cannot_republish_after_a_scope_change(
    cache: list, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    started, release = threading.Event(), threading.Event()

    def old() -> dict:
        started.set()
        assert release.wait(3)
        return {"value": "old"}

    monkeypatch.setattr(sc, "_build_now", old)
    try:
        assert sc.get_scorecard(background=True) == {"pending": True}
        assert started.wait(3)
        first = sc._active[True].future
        if change == "roster":
            cache[2] = (("S1", JOINED),)
        elif change == "invalidate":
            sc.invalidate_scorecard()
        else:
            cache[0] = (b"another", "", "") if change == "credential" else (b"fixture", "account-two", "attempt-two")
        monkeypatch.setattr(sc, "_build_now", lambda: {"value": "new"})
        assert sc.get_scorecard() == {"value": "new"}
    finally:
        release.set()
    with pytest.raises(sc.ProprScorecardUnavailable):
        first.result(timeout=3)
    assert sc.get_scorecard() == {"value": "new"}


def test_invalidation_while_history_is_loading_preserves_the_old_ledger(
    cache: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = {"trades": {"old": {"id": "old"}}, "orders": {}, "refreshed_at": JOINED}
    db.kv_set(sc.LEDGER_KEY, original)

    class Changed(FakeVenue):
        def list_trades(self, limit: int | None = None) -> list:
            sc.invalidate_scorecard()
            return [{"id": "late"}]

    monkeypatch.setattr(sc, "_build_now", lambda: sc.refresh_venue_ledger(Changed([], [])))
    with pytest.raises(sc.ProprScorecardUnavailable):
        sc.get_scorecard()
    assert db.kv_get(sc.LEDGER_KEY) == original


def test_unavailable_positions_and_orders_do_not_claim_a_fresh_ledger(forven_db: Path) -> None:
    db.kv_set(sc.LEDGER_KEY, {"trades": {}, "orders": {}, "refreshed_at": JOINED})

    class Incomplete(FakeVenue):
        def list_orders(self, limit: int | None = None) -> list:
            raise TimeoutError("orders unavailable")

        def raw_positions(self) -> list:
            raise TimeoutError("positions unavailable")

    value = sc.build_scorecard(Incomplete([], []), roster={}, state={}, starting_balance=None, equity=None)
    assert value["ledger_errors"] == {"orders": "orders unavailable", "positions": "positions unavailable"}
    assert value["ledger_refreshed_at"] == JOINED
    assert db.kv_get(sc.LEDGER_KEY)["refreshed_at"] == JOINED


def test_failure_has_a_cooldown_then_allows_an_explicit_retry(
    cache: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def fail() -> dict:
        calls.append(1)
        raise RuntimeError("synthetic-private-payload")

    monkeypatch.setattr(sc, "_build_now", fail)
    for background in (False, True):
        with pytest.raises(sc.ProprScorecardUnavailable) as error:
            sc.get_scorecard(background=background)
        assert "synthetic-private-payload" not in str(error.value)
    assert len(calls) == 1
    monkeypatch.setattr(sc, "_build_now", lambda: {"ok": True})
    assert sc.get_scorecard(force=True) == {"ok": True}


@pytest.mark.parametrize(("container", "weighted"), [(False, False), (True, True), (False, True)])
@pytest.mark.parametrize("since", [None, "2026-08-03T00:00:00Z"])
def test_indexed_forward_lookup_matches_ledger_for_aliases_and_utc_ties(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, container: bool, weighted: bool, since: str | None,
) -> None:
    monkeypatch.setattr(policy, "strategy_container_coins", lambda _: ["ETH", "BTC"] if container else None)
    leg = {"container_weight": 0.5} if weighted else {}
    with db.get_db() as conn:
        for idx, (canonical, stage, stamp, metadata) in enumerate([
            (None, "paper", "2026-08-02T23:59:59Z", {}),
            (None, "paper", "2026-08-03T00:00:00Z", leg),
            ("S1", "paper_challenger", "2026-08-03T00:00:00Z", leg),
            ("", "paper", "2026-08-03T00:00:00Z", {}),
            ("S2", "paper", "2026-08-03T00:00:00Z", {}),
            ("S1", "live", "2026-08-03T00:00:00Z", {}),
            ("S1", "paper", "2026-08-03T00:00:00Z", {"paper_test_simulation": True}),
            ("S1", "paper", "2026-08-03T00:00:00Z", {"forced_test_signal": True}),
            ("S1", "paper", "2026-08-03T00:00:00Z", {"pnl_is_equity_fraction": False}),
            ("S1", "paper", "2026-08-04T00:00:00Z", {}),
        ]):
            conn.execute(
                """INSERT INTO trades(id,strategy_id,strategy,asset,direction,entry_price,exit_price,closed_at,
                   status,execution_type,pnl_pct,net_pnl_pct,signal_data)
                   VALUES(?,?,'S1','BTC','long',100,110,?,'CLOSED',?,0.7,?,?)""",
                (f"T{idx}", canonical, stamp, stage, (idx + 1) / 1000, json.dumps({"pnl_is_equity_fraction": True, **metadata})),
            )
        old = conn.execute(
            "SELECT COALESCE(net_pnl_pct,pnl_pct) AS pnl_pct,closed_at,signal_data FROM trades "
            "WHERE COALESCE(NULLIF(strategy_id,''),strategy)=? AND status='CLOSED' AND pnl_pct IS NOT NULL "
            "AND LOWER(COALESCE(execution_type,'')) LIKE 'paper%'" + policy._PARITY_PNL_FILTER
            + (" AND datetime(closed_at)>=datetime(?)" if since else "") + " ORDER BY datetime(closed_at)",
            ("S1", since) if since else ("S1",),
        ).fetchall()
    result = policy.live_forward_pnls("S1", since)
    assert result == policy._forward_pnls("S1", old)
    # The empty legacy ID, like NULL, falls back to the named strategy. A
    # different nonempty ID must still win over the legacy name.
    # Retiring a basket cannot change the size of its earlier fills.
    expected = [0.0065, 0.01] if weighted else [0.002, 0.003, 0.004, 0.01]
    assert result == pytest.approx(expected if since else [0.001, *expected])


def test_display_verdicts_match_the_trading_gate_and_compute_one_pool(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.gauntlet import deflated_sharpe
    from forven.robustness import engine

    settings = {"paper_trading": {"live_min_forward_trades": 3, "live_min_paper_days": 1}}
    monkeypatch.setattr(policy, "load_pipeline_config", lambda: settings)
    monkeypatch.setattr(policy, "strategy_container_coins", lambda sid: ["BTC", "ETH"] if sid == "POOL" else None)
    monkeypatch.setattr(engine, "holdout_gate_reason", lambda sid, **kw: ("Insufficient holdout",) if sid == "HOLD" else None)
    hits: list[str] = []
    pools: list[int] = []

    def artifacts(sid: str, config: dict) -> tuple[list, dict]:
        hits.append(sid)
        return [], {"reason": "missing"}

    monkeypatch.setattr(deflated_sharpe, "load_backtest_trade_returns", artifacts)
    monkeypatch.setattr(policy, "live_pool_size", lambda days: pools.append(days) or 13)
    for sid in ("GOOD", "NONE", "BAD", "HOLD", "POOL", "OLD", "SIM", "LIVE"):
        _insert_strategy(sid, "live_graduated" if sid == "LIVE" else "paper")
        with db.get_db() as conn:
            conn.execute("UPDATE strategies SET stage_changed_at=? WHERE id=?", (
                "2026-09-01" if sid == "OLD" else "2020-01-01", sid,
            ))
        for i in range(0 if sid == "NONE" else 5):
            tid = f"{sid}-{i}"
            _insert_trade(tid, sid)
            with db.get_db() as conn:
                conn.execute(
                    "UPDATE trades SET pnl_pct=?,execution_type='paper',signal_data=? WHERE id=?",
                    (-0.01 if sid == "BAD" else 0.01, json.dumps({
                        "pnl_is_equity_fraction": True, "paper_test_simulation": sid == "SIM",
                    }), tid),
                )
    records = mirror.forward_records()
    expected = mirror.track_record_verdicts(records)
    assert expected == {
        "GOOD": "qualified", "NONE": "probation", "BAD": "benched", "HOLD": "probation",
        "POOL": "probation", "OLD": "probation", "SIM": "probation", "LIVE": "qualified",
    }
    assert len(pools) == 7
    hits.clear()
    pools.clear()
    assert mirror.track_record_verdicts(records, display_only=True) == expected
    assert len(pools) == 1
    assert set(hits) == {"GOOD", "BAD", "HOLD", "POOL", "OLD"}


def test_worker_pins_the_first_resolved_account_during_a_cold_load(
    cache: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache[0] = (b"fixture", "", "")

    class Changed(FakeVenue):
        def list_trades(self, limit: int | None = None) -> list:
            cache[0] = (b"fixture", "first", "attempt-1")
            return [{"id": "first-trade"}]

        def list_orders(self, limit: int | None = None) -> list:
            cache[0] = (b"fixture", "second", "attempt-2")
            return [{"id": "second-order"}]

    monkeypatch.setattr(sc, "_build_now", lambda: sc.refresh_venue_ledger(Changed([], [])))
    with pytest.raises(sc.ProprScorecardUnavailable):
        sc.get_scorecard()
    assert db.kv_get(sc.LEDGER_KEY) is None


def test_cold_resolution_accepts_only_the_selected_venue_account(
    cache: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache[0] = (b"fixture", "", "")

    class Bound(FakeVenue):
        def list_trades(self, limit: int | None = None) -> list:
            cache[0] = (b"fixture", "first", "attempt-1")
            return [{"id": "first-trade", "accountId": "first"}]

    venue = Bound([], [])
    monkeypatch.setattr(sc, "_build_now", lambda: sc.refresh_venue_ledger(venue))
    value = sc.get_scorecard()
    assert sc.get_scorecard() == value
    assert "first-trade" in value["trades"]
    prior = db.kv_get(sc.LEDGER_KEY)
    venue._orders = [{"id": "wrong-owner", "account_id": "somebody-else"}]
    with pytest.raises(sc.ProprScorecardUnavailable):
        sc.get_scorecard(force=True)
    assert db.kv_get(sc.LEDGER_KEY) == prior


def test_synchronous_reader_times_out_and_a_late_build_cannot_replace_a_retry(
    cache: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, release = threading.Event(), threading.Event()
    workers: list[threading.Thread] = []

    def slow() -> dict:
        workers.append(threading.current_thread())
        started.set()
        release.wait(10)
        return {"value": "late"}

    # Keep setup I/O out of the short deadline. Only the deliberately blocked
    # attempt should run under it, and the replacement gets the real timeout.
    monkeypatch.setattr(sc, "_read_scope", lambda: tuple(cache))
    with ThreadPoolExecutor(max_workers=1) as callers:
        try:
            with monkeypatch.context() as first:
                first.setattr(sc, "_BUILD_TIMEOUT_S", 0.25)
                first.setattr(sc, "_build_now", slow)
                caller = callers.submit(sc.get_scorecard)
                assert started.wait(2)
                with pytest.raises(sc.ProprScorecardUnavailable, match="took too long"):
                    caller.result(timeout=1.5)
            with pytest.raises(sc.ProprScorecardUnavailable):
                sc.get_scorecard(background=True)
            monkeypatch.setattr(sc, "_build_now", lambda: {"value": "replacement"})
            assert sc.get_scorecard(force=True) == {"value": "replacement"}
        finally:
            release.set()
    workers[0].join(timeout=2)
    assert not workers[0].is_alive()
    assert sc.get_scorecard() == {"value": "replacement"}


def test_expired_background_refresh_reports_stale_data_and_never_commits_a_late_page(
    cache: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, release = threading.Event(), threading.Event()
    prior = {"orders": {}, "trades": {}, "refreshed_at": JOINED}
    db.kv_set(sc.LEDGER_KEY, prior)

    class Slow(FakeVenue):
        def list_orders(self, limit: int | None = None) -> list:
            started.set()
            release.wait(3)
            return [{"id": "late"}]

    monkeypatch.setattr(sc, "_build_now", lambda: {"generated_at": JOINED})
    assert sc.get_scorecard() == {"generated_at": JOINED}
    monkeypatch.setattr(sc, "_build_now", lambda: sc.refresh_venue_ledger(Slow([], [])))
    try:
        assert sc.get_scorecard(force=True, background=True)["refreshing"]
        assert started.wait(2)
        job = sc._active[True]
        job.deadline = 0
        stale = sc.get_scorecard(background=True)
        assert stale["generated_at"] == JOINED
        assert stale["ledger_errors"]["refresh"] and not stale.get("refreshing")
    finally:
        release.set()
    with pytest.raises(sc.ProprScorecardUnavailable):
        job.future.result(timeout=2)
    assert db.kv_get(sc.LEDGER_KEY) == prior


def test_retired_workers_keep_their_bounded_slots_without_blocking_the_other_projection(
    cache: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    starts = [threading.Event(), threading.Event()]
    calls = []

    def busy(*, include_track_record: bool = True) -> dict:
        if not include_track_record:
            return {"summary": True}
        calls.append(len(calls))
        if len(calls) <= len(starts):
            starts[len(calls) - 1].set()
        release.wait(3)
        return {"expired": True}

    monkeypatch.setattr(sc, "_build_now", busy)
    jobs = []
    try:
        for started in starts:
            assert sc.get_scorecard(background=True) == {"pending": True}
            assert started.wait(2)
            jobs.append(sc._active[True])
            sc.invalidate_scorecard()
        for _ in range(6):
            with pytest.raises(sc.ProprScorecardUnavailable):
                sc.get_scorecard(background=True, force=True)
        assert sc.get_scorecard(include_track_record=False) == {"summary": True}
        assert len(calls) == 2
    finally:
        release.set()
    for job in jobs:
        with pytest.raises(sc.ProprScorecardUnavailable):
            job.future.result(timeout=2)


def test_scope_failure_is_a_sanitized_retryable_error_even_with_cached_data(
    cache: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    def failed_scope() -> tuple:
        raise sqlite3.OperationalError("fixture-sensitive-database-path")

    monkeypatch.setattr(sc, "_build_now", lambda: {"ready": True})
    assert sc.get_scorecard()["ready"]
    monkeypatch.setattr(sc, "_scope", failed_scope)
    for background in (True, False):
        with pytest.raises(sc.ProprScorecardUnavailable) as exc:
            sc.get_scorecard(background=background)
        assert "fixture-sensitive" not in str(exc.value)


def test_ledger_contention_fails_promptly_without_overwriting_history(
    cache: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    prior = {"orders": {}, "trades": {"first": {"id": "first"}}, "refreshed_at": JOINED}
    db.kv_set(sc.LEDGER_KEY, prior)
    venue = FakeVenue([{"id": "new"}], [])
    monkeypatch.setattr(sc, "_build_now", lambda: sc.refresh_venue_ledger(venue))
    with db.get_db_immediate():
        assert sc.get_scorecard(background=True) == {"pending": True}
        future = sc._active[True].future
        with pytest.raises(sc.ProprScorecardUnavailable):
            future.result(timeout=2)
    assert db.kv_get(sc.LEDGER_KEY) == prior


def test_expiry_during_ledger_update_rolls_back_the_whole_write(
    cache: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    prior = {"orders": {}, "trades": {}, "refreshed_at": JOINED}
    db.kv_set(sc.LEDGER_KEY, prior)

    def expire(key: str, value: dict) -> None:
        db.kv_set(key, value)
        sc._worker.job.deadline = 0

    monkeypatch.setattr(sc, "kv_set", expire)
    venue = FakeVenue([{"id": "new"}], [])
    monkeypatch.setattr(sc, "_build_now", lambda: sc.refresh_venue_ledger(venue))
    with pytest.raises(sc.ProprScorecardUnavailable):
        sc.get_scorecard()
    assert db.kv_get(sc.LEDGER_KEY) == prior


@pytest.mark.parametrize("outcome", ["unavailable", "changed", "verified"])
def test_real_builder_requires_current_authenticated_identity_before_any_history_read(
    cache: list, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    from forven.control_plane import propr_overview
    from forven.exchange import propr

    cache[0] = (b"fixture", "", "")
    reads: list[str] = []

    def verify(adapter: object) -> tuple | None:
        assert adapter is propr
        assert getattr(db._KV_READ_LOCAL, "connection", None) is None
        reads.append("verify")
        if outcome == "unavailable":
            return None
        result = (b"fixture", "account-one", "first")
        cache[0] = result if outcome == "verified" else (b"fixture", "account-two", "second")
        return result

    monkeypatch.setattr(propr_overview, "ensure_overview_identity", verify)
    monkeypatch.setattr(propr, "list_trades", lambda limit: reads.append("trades") or [])
    monkeypatch.setattr(propr, "list_orders", lambda limit: reads.append("orders") or [])
    monkeypatch.setattr(propr, "raw_positions", lambda: reads.append("positions") or [])
    if outcome == "verified":
        value = sc.get_scorecard(include_track_record=False)
        assert value["generated_at"] and value["ledger_refreshed_at"] and not value["ledger_errors"]
        assert reads == ["verify", "trades", "orders", "positions"]
        assert sc.get_scorecard(include_track_record=False) == value
        assert reads.count("verify") == 1
    else:
        with pytest.raises(sc.ProprScorecardUnavailable):
            sc.get_scorecard(include_track_record=False)
        assert reads == ["verify"]
        assert db.kv_get(sc.LEDGER_KEY) is None


def test_propr_transport_errors_are_not_reflected_in_the_scorecard(forven_db: Path) -> None:
    from forven.exchange.propr import ProprApiError

    class Rejected(FakeVenue):
        def list_orders(self, limit: int | None = None) -> list:
            raise ProprApiError(429, "synthetic-secret-key /private/fixture")

        def raw_positions(self) -> list:
            raise ProprApiError(401, "synthetic-secret-key /private/fixture")

    value = sc.build_scorecard(Rejected([], []), roster={}, state={}, starting_balance=None, equity=None)
    assert set(value["ledger_errors"]) == {"orders", "positions"}
    assert "synthetic-secret" not in json.dumps(value) and "private/fixture" not in json.dumps(value)
    assert "retry" in value["ledger_errors"]["orders"].lower()
    assert "key" in value["ledger_errors"]["positions"].lower()


def test_a_failed_forced_read_is_not_mistaken_for_a_fresh_cache_after_cooldown(
    cache: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sc, "_build_now", lambda: {"value": "original"})
    assert sc.get_scorecard() == {"value": "original"}

    def unavailable() -> dict:
        raise OSError("cannot read")

    monkeypatch.setattr(sc, "_build_now", unavailable)
    with pytest.raises(sc.ProprScorecardUnavailable):
        sc.get_scorecard(force=True)
    assert sc.get_scorecard(background=True)["ledger_errors"]["refresh"]
    monkeypatch.setattr(sc, "_RETRY_S", 0)
    monkeypatch.setattr(sc, "_build_now", lambda: {"value": "retried"})
    assert sc.get_scorecard(background=True) == {"value": "original", "refreshing": True}
    assert sc.get_scorecard(force=True) == {"value": "retried"}


def test_worker_start_failure_releases_slots_and_sanitizes_errors(
    cache: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failed_start(thread: threading.Thread) -> None:
        raise RuntimeError("private-start-failure")

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", failed_start)
        for _ in range(4):
            with pytest.raises(sc.ProprScorecardUnavailable) as exc:
                sc.get_scorecard(background=True, force=True)
            assert "private-start" not in str(exc.value)
            assert not sc._active
    monkeypatch.setattr(sc, "_build_now", lambda: {"ready": True})
    assert sc.get_scorecard(force=True) == {"ready": True}


@pytest.mark.parametrize("corrupt", [None, [], {"trades": []}, {"orders": ""}])
def test_wrong_ledger_types_cannot_be_overwritten_on_refresh(
    cache: list, monkeypatch: pytest.MonkeyPatch, corrupt: object,
) -> None:
    db.kv_set(sc.LEDGER_KEY, corrupt)
    venue = FakeVenue([{"id": "new"}], [])
    monkeypatch.setattr(sc, "_build_now", lambda: sc.refresh_venue_ledger(venue))
    with pytest.raises(sc.ProprScorecardUnavailable):
        sc.get_scorecard()
    assert db.kv_get(sc.LEDGER_KEY, "missing") == corrupt
