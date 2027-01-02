"""Real scanner sizing and local registration, deterministic testnet account and fake adapter."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from forven import scanner, shared_pool
from forven.daemon import account_scope as real_account_scope
from forven.db import get_db, kv_get, kv_set
from forven.scanner import _execute_direct as dispatch
from forven.strategies.paper_reconcile import ReconcileAction
from tests.live_authorization import authorize_full_size


@pytest.fixture
def sent(forven_db: Path, monkeypatch: pytest.MonkeyPatch, liquid_market: None) -> list[dict[str, Any]]:
    authorize_full_size("S1")
    kv_set("forven:settings", {"live_allocator": "pool"})
    now = time.time()
    kv_set("daemon_state", {
        "running": True, "account_equity": 1000, "exchange_positions_synced_at": now,
        "exchange_account": {"network": "testnet", "account_scope": "fixture-account",
                             "source": "exchange", "synced_at": now, "accountValue": 1000,
                             "exposure_verified": True, "totalNtlPos": 0},
    })
    monkeypatch.setattr("forven.daemon.account_scope", lambda *a, **kw: "fixture-account")
    monkeypatch.setattr("forven.exchange.books.books_enabled", lambda: False)
    monkeypatch.setattr("forven.live_netting.active_for", lambda *a, **kw: False)
    monkeypatch.setattr("forven.exchange.risk.can_open", lambda *a, **kw: (True, 0.01, "ok"))
    monkeypatch.setattr("forven.exchange.risk.check_live_portfolio_budget", lambda *a, **kw: (True, "ok"))
    monkeypatch.setattr("forven.exchange.risk.check_live_strategy_ceiling", lambda *a, **kw: (True, "ok"))
    monkeypatch.setattr("forven.exchange.hyperliquid.round_to_tick", lambda value, *a: value)
    monkeypatch.setattr("forven.probation.entry_permission", lambda *a, **kw: (None, .5, {"size_pct": 50}))
    monkeypatch.setattr(shared_pool, "check_adverse_funding", lambda *a, **kw: (True, None))
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: True)
    monkeypatch.setattr(scanner, "_live_size_step", lambda *a: .001)
    monkeypatch.setattr(scanner, "get_risk_status", lambda: {"limits": {"max_risk_per_trade": .02}})
    monkeypatch.setattr(scanner, "_notify_live_open_blocked", lambda *a, **kw: None)
    calls: list[dict[str, Any]] = []

    def fake(action: str, tid: str, sid: str, asset: str, side: str,
             units: float, price: float, **kwargs: object) -> dict:
        with get_db() as conn:
            entry = conn.execute("SELECT * FROM trades WHERE id=?", (tid,)).fetchone()
            assert conn.execute("SELECT 1 FROM portfolio_positions WHERE trade_id=?", (tid,)).fetchone()
        calls.append({"id": tid, "amount": units, "book": entry["book"], "signal": json.loads(entry["signal_data"])})
        return {}

    monkeypatch.setattr(scanner, "_execute_direct", fake)
    return calls


def _open(*, side: str = "long", slice_usd: float = 200, fraction: float = .5) -> str:
    action = ReconcileAction("open", side, "2024-01-01T00:00:00+00:00", position={
        "entry_price": 100.0, "size_fraction": fraction, "stop_price": 97.0 if side == "long" else 103.0,
        "target_price": 105.0 if side == "long" else 95.0, "entry_bar": 10,
    })
    return scanner._kernel_open_live_trade("S1", {"asset": "BTC", "params": {}}, action,
                                           sizing_equity=slice_usd, leverage=2.0) or ""


def _add_peer(sid: str | None, trade_id: str = "peer") -> None:
    with get_db() as conn:
        conn.execute(
            """INSERT INTO trades (id,strategy,strategy_id,asset,direction,size,status,execution_type,
                                  fill_entry_price,entry_price,leverage,risk_pct,signal_data)
               VALUES (?,'untrusted-label',?,'ETH','long',1,'OPEN','live',100,100,1,.01,'{"stop_loss":99}')""",
            (trade_id, sid),
        )
        conn.execute("""INSERT INTO portfolio_positions(trade_id,asset,direction,strategy,strategy_id,
                         risk_pct,entry_price,execution_type)
                         VALUES (?,'ETH','long','untrusted-label',?,.01,100,'live')""", (trade_id, sid))


@pytest.mark.parametrize("case", [
    "partial", "missing_candidate", "stale_peer", "replaced_before_dispatch", "replaced_during_leverage",
    "reservation_during_leverage", "settings_during_leverage",
])
def test_accepted_projection_to_final_size(
    sent: list[dict], monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from forven.config import repo_results_dir
    from forven.exchange import hyperliquid as hl
    from forven.strategies import registry
    from forven.strategies.builtin.rsi_momentum import RSIMomentumStrategy
    from tests.test_portfolio_fit_evidence import _admit, _ledger

    registry.discover(include_custom=False)
    monkeypatch.setitem(registry._TYPE_MAP, "rsi_momentum", RSIMomentumStrategy)
    if case != "missing_candidate":
        _admit("S1", asset="BTC")
    _admit("S2")
    authorize_full_size("S2")
    with get_db() as conn:
        conn.executemany(
            """INSERT INTO strategy_events(strategy_id,from_state,to_state,actor,details_json)
               VALUES (?,'paper','live_graduated','api','{}')""", [("S1",), ("S2",)],
        )
    _add_peer("S2")
    _add_peer("S3", "unknown-history")
    if case == "stale_peer":
        with get_db() as conn:
            conn.execute("UPDATE backtest_results SET deleted_at='2026-01-01' WHERE strategy_id='S2'")
    elif case == "replaced_before_dispatch":
        bind = scanner.bind_position

        def swap(*args: Any, **kwargs: Any) -> str:
            trade_id = bind(*args, **kwargs)
            (repo_results_dir() / "approved-S2_equity.json").write_text(json.dumps(_ledger(60, sign=-1)))
            return trade_id

        monkeypatch.setattr(scanner, "bind_position", swap)
        assert "BLOCKED" in _open() and not sent
        return
    # Exercise the real scanner through leverage and order handoff. Only
    # the two external actions are faked, including exchange lot rounding.
    quantities: list[float] = []
    observe = scanner._execute_direct

    def real_execution(*args: Any, **kwargs: Any) -> dict:
        observe(*args, **kwargs)
        return dispatch(*args, **kwargs)

    def leverage(asset: str, amount: int, **kwargs: Any) -> dict:
        assert asset == "BTC" and amount == 2 and kwargs["testnet"] is True
        if case == "replaced_during_leverage":
            (repo_results_dir() / "approved-S2_equity.json").write_text(json.dumps(_ledger(60, sign=-1)))
        elif case == "reservation_during_leverage":
            _add_peer("S4", "later")
        elif case == "settings_during_leverage":
            kv_set("forven:settings", {"live_allocator": "pool", "live_pool_sizing_share_pct": 12})
        return {"status": "ok"}

    def order(**kwargs: Any) -> dict:
        assert kwargs["testnet"] is True and kwargs["stop_loss_price"] == 97
        qty = hl.quantize_size(kwargs["asset"], kwargs["size"], hl.constants.TESTNET_API_URL)
        quantities.append(qty)
        return {"entry_price": 100.01, "filled_size": qty, "entry_order_id": "fixture-order",
                "stop_order_id": "fixture-stop", "take_profit_order_id": "fixture-tp"}

    monkeypatch.setattr(scanner, "_execute_direct", real_execution)
    monkeypatch.setattr("forven.exchange.risk.is_trading_allowed", lambda: (True, "ok"))
    monkeypatch.setattr(hl, "_get_sz_decimals", lambda url: {"BTC": 3})
    monkeypatch.setattr(hl, "set_leverage", leverage)
    monkeypatch.setattr(hl, "market_order", order)
    result = _open()
    if case.endswith("_during_leverage"):
        assert "BLOCKED" in result and not quantities and len(sent) == 1
        with get_db() as conn:
            assert conn.execute("SELECT status FROM trades WHERE id=?", (sent[0]["id"],)).fetchone()[0] == "FAILED"
            assert not conn.execute("SELECT 1 FROM portfolio_positions WHERE trade_id=?", (sent[0]["id"],)).fetchone()
        return
    assert ("x0.833" if case == "partial" else "x1.0") in result
    assert len(sent) == 1
    meta = sent[0]["signal"]["pool_open_corr_sizing"]
    assert meta["open_peers_total"] == 2 and meta["open_peers_matched"] == int(case == "partial")
    if case == "partial":
        assert meta["result_ids"] == {"S1": "approved-S1", "S2": "approved-S2"}
        assert meta["reason"] == "partial_peer_coverage" and meta["multiplier"] == .8333
        assert sent[0]["amount"] == pytest.approx(.8333) and quantities == [.833]
    else:
        assert meta["multiplier"] == 1 and sent[0]["amount"] == 1 and quantities == [1]
    with get_db() as conn:
        row = conn.execute("SELECT * FROM trades WHERE id=?", (sent[0]["id"],)).fetchone()
    assert row["size"] == quantities[0] and row["fill_entry_price"] == 100.01
    assert json.loads(row["signal_data"])["exchange_stop_order_id"] == "fixture-stop"


@pytest.mark.usefixtures("sent")
@pytest.mark.parametrize("changed", [False, True], ids=["original_wallet", "replacement_wallet"])
def test_testnet_pool_exit_keeps_scanner_entry_wallet(
    monkeypatch: pytest.MonkeyPatch, changed: bool,
) -> None:
    """A non-netted testnet lot has a sizing receipt but no strict mainnet preflight."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    from forven.exchange import hyperliquid as hl
    from forven.portfolio.book import scope_view

    def offline(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Unexpected network call")

    monkeypatch.setattr("socket.socket.connect", offline)
    monkeypatch.setattr("socket.create_connection", offline)
    monkeypatch.setattr("forven.daemon.account_scope", real_account_scope)
    monkeypatch.setattr("forven.exchange.books.active_book_addresses", lambda: [])
    wallet = "book-a"
    venue = Mock(base_url="https://fixture.invalid")
    monkeypatch.setattr(hl, "_configured_main_wallet", lambda: wallet)
    monkeypatch.setattr(hl, "resolve_configured_testnet", lambda *a, **kw: True)
    monkeypatch.setattr(hl, "_exchange_for_trading", lambda *a, **kw: (venue, venue, wallet))
    monkeypatch.setattr(hl, "_install_monotonic_nonce", lambda: None)
    monkeypatch.setattr(hl, "hl_trade_breaker", Mock(can_execute=lambda: True))
    monkeypatch.setattr(hl, "get_all_mids", lambda testnet: {"BTC": 100})
    monkeypatch.setattr(hl, "_get_sz_decimals", lambda url: {"BTC": 3})
    monkeypatch.setattr(scanner, "_report_execution_failure", lambda *a, **kw: None)
    monkeypatch.setattr(scanner, "_execute_direct", dispatch)
    monkeypatch.setattr("forven.exchange.risk.is_trading_allowed", lambda: (True, "ok"))
    monkeypatch.setattr(hl, "set_leverage", lambda *a, **kw: {"status": "ok"})
    monkeypatch.setattr(hl, "market_order", lambda **kw: {
        "entry_price": 100.01, "filled_size": kw["size"], "entry_order_id": "123",
        "stop_order_id": "124", "take_profit_order_id": "125",
    })
    monkeypatch.setattr("forven.trade_state._notify_live_trade_closed", lambda *a, **kw: None)
    retired: list[str] = []
    monkeypatch.setattr(scanner, "cancel_reduce_only_orders_for_asset", lambda *a, **kw: retired.append(wallet))
    state = kv_get("daemon_state")
    state["exchange_account"]["account_scope"] = real_account_scope(True)
    kv_set("daemon_state", state)
    assert "x1.0" in _open()
    with get_db() as conn:
        row = dict(conn.execute("SELECT * FROM trades WHERE strategy_id='S1' AND status='OPEN'").fetchone())
    assert row["fill_entry_price"] == 100.01
    plan = json.loads(row["signal_data"])["pool_open_corr_sizing"]
    assert plan["wallet"] == scope_view("testnet", real_account_scope(True))["wallet"]
    if changed:
        wallet = "book-b"
        assert plan["wallet"] != scope_view("testnet", real_account_scope(True))["wallet"]
    attempts: list[tuple[str, str, bool, float, bool]] = []

    def submit(asset: str, buy: bool, size: float, *args: Any, **kwargs: Any) -> dict:
        attempts.append((wallet, asset, buy, size, kwargs["reduce_only"]))
        fill = {"oid": 126, "avgPx": "101", "totalSz": str(size), "cloid": str(kwargs["cloid"])}
        return {"status": "ok", "response": {"data": {"statuses": [{"filled": fill}]}}}

    venue.order.side_effect = submit
    action = SimpleNamespace(recorded={"_row": row}, trade={"exit_reason": "stop_loss", "exit_price": 101})
    scanner._kernel_close_live_trade("S1", {"asset": "BTC"}, action)
    with get_db() as conn:
        status = conn.execute("SELECT status FROM trades WHERE id=?", (row["id"],)).fetchone()[0]
        reserved = conn.execute("SELECT 1 FROM portfolio_positions WHERE trade_id=?", (row["id"],)).fetchone()
    if changed:
        assert not attempts and not retired and status == "OPEN" and reserved
    else:
        assert attempts == [("book-a", "BTC", False, 1.0, True)]
        assert retired == ["book-a"] and status == "CLOSED" and not reserved


def test_sizing_generation_ignores_only_its_exact_confirmed_preflight(sent: list[dict]) -> None:
    from forven.portfolio.guards import generation, sizing_generation

    _add_peer("S2")
    with get_db() as conn:
        conn.execute("""INSERT INTO trades(id,strategy,strategy_id,asset,direction,size,entry_price,status,execution_type)
                        VALUES('mine','S1','S1','BTC','long',1,100,'OPEN','live')""")
        initial = generation(conn, "S1")
        conn.execute("""INSERT INTO portfolio_strict_preflights
                        VALUES('mine','my-attempt','my-terms',2,0,10,11,'1','100','101','97','4')""")
        conn.execute("INSERT INTO portfolio_strict_intents VALUES('intent','mine',NULL)")
        conn.execute("""INSERT INTO portfolio_strict_context
                        VALUES('mine','scope','account','scanner','S1','BTC','long',NULL,0,'decision',10)""")

        def current() -> str:
            return sizing_generation(conn, "S1", "mine", "my-attempt", "my-terms")

        assert generation(conn, "S1") != initial and current() == initial
        for statement in (
            "UPDATE trades SET size=2 WHERE id='peer'",
            "UPDATE trades SET size=2 WHERE id='mine'",
            "UPDATE portfolio_positions SET risk_pct=.99 WHERE trade_id='peer'",
            "INSERT INTO portfolio_strict_preflights VALUES('peer','other','x',1,0,1,2,'1','99','101','97','5')",
        ):
            conn.execute("SAVEPOINT drift")
            conn.execute(statement)
            assert current() != initial
            conn.execute("ROLLBACK TO drift")
            conn.execute("RELEASE drift")
        for statement in (
            "UPDATE portfolio_strict_preflights SET attempt='other'",
            "UPDATE portfolio_strict_preflights SET terms='different'",
            "UPDATE portfolio_strict_preflights SET confirmed_ms=NULL",
            "UPDATE portfolio_strict_intents SET refused_ms=50",
            "UPDATE portfolio_strict_context SET source='manual'",
            "UPDATE trades SET fill_entry_price=100 WHERE id='mine'",
            "INSERT INTO portfolio_strict_submissions VALUES('mine','a','c',NULL,1,'BTC','long','1','100','97','4')",
        ):
            conn.execute("SAVEPOINT drift")
            conn.execute(statement)
            with pytest.raises(ValueError, match="sizing_preflight_changed"):
                current()
            conn.execute("ROLLBACK TO drift")
            conn.execute("RELEASE drift")
    assert not sent


@pytest.mark.parametrize("case", ["empty", "missing_history", "tighter_slice"])
def test_receipt_and_stage_applied_once(sent: list[dict], case: str) -> None:
    if case == "missing_history":
        _add_peer("S2")
    assert "pending reconciliation" in _open(slice_usd=150 if case == "tighter_slice" else 200)
    assert len(sent) == 1
    receipt = sent[0]["signal"]
    sizing = receipt["pool_open_corr_sizing"]
    assert sizing["network"] == "testnet" and sizing["book"] == "main"
    assert sizing["generation"] and sizing["policy_revision"]
    assert sizing["open_peers_total"] == int(case == "missing_history")
    assert sizing["open_peers_matched"] == 0
    # This fixture has no verified candidate result, even on an empty account.
    basis = {"empty": 200, "missing_history": 200, "tighter_slice": 150}[case]
    assert sizing["basis_usd"] == receipt["kernel_equity_at_entry"] == basis
    assert sent[0]["amount"] == receipt["sizing_submitted_units"] == pytest.approx(basis / 200)


@pytest.mark.parametrize("case", ["stale", "unverified", "unknown_owner", "wrong_network", "route", "missing_wallet"])
def test_ambiguous_state_blocks_without_orders(sent: list[dict], case: str) -> None:
    state = kv_get("daemon_state")
    if case == "unknown_owner":
        _add_peer(None)
    elif case == "missing_wallet":
        state.pop("exchange_account")
    else:
        state["exchange_account"].update({
            "stale": {"synced_at": 1}, "unverified": {"exposure_verified": False},
            "wrong_network": {"network": "mainnet"}, "route": {"account_scope": "changed"},
        }[case])
    kv_set("daemon_state", state)
    assert "BLOCKED" in _open()
    assert not sent


@pytest.mark.parametrize("case", ["fill", "settings", "scope"])
def test_intervening_change_holds_before_registration(
    sent: list[dict], case: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def race(*args: object, **kwargs: object) -> tuple[bool, str]:
        if case == "fill":
            _add_peer("another")
        elif case == "settings":
            kv_set("forven:settings", {"live_allocator": "pool", "live_pool_sizing_share_pct": 10})
        else:
            state = kv_get("daemon_state")
            state["exchange_account"]["account_scope"] = "new"
            kv_set("daemon_state", state)
        return True, "ok"

    monkeypatch.setattr("forven.exchange.risk.check_live_strategy_ceiling", race)
    assert "BLOCKED" in _open()
    with get_db() as conn:
        assert not conn.execute("SELECT 1 FROM trades WHERE strategy_id='S1'").fetchone()
    assert not sent


@pytest.mark.parametrize("side", ["long", "short"])
def test_routed_balance_is_authoritative(sent: list[dict], side: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.exchange import books

    values = {"long": 800, "short": 200}
    state = kv_get("daemon_state")
    state["exchange_account"].update(source="books_only", books=values)
    kv_set("daemon_state", state)
    monkeypatch.setattr(books, "books_enabled", lambda: True)
    monkeypatch.setattr(books, "resolve_open_book", lambda direction: (direction, None))
    monkeypatch.setattr(books, "book_address", lambda book: "wallet-" + book)
    monkeypatch.setattr(books, "short_book_available", lambda: False)
    monkeypatch.setattr(scanner, "_book_sizing_equity", values.get)
    monkeypatch.setattr(scanner, "_book_account_equity", lambda address: values[address.split("-")[1]])
    monkeypatch.setattr(scanner, "_live_sizing_slice", lambda eq: (float(shared_pool.sizing_amount(eq)), {}))
    assert "pending reconciliation" in _open(side=side)
    assert len(sent) == 1 and sent[0]["book"] == side
    assert sent[0]["signal"]["pool_open_corr_sizing"]["equity_usd"] == values[side]
    assert sent[0]["amount"] == pytest.approx((160 if side == "long" else 125) / 200)


def test_after_registration_change_vetoes_before_dispatch(
    sent: list[dict], monkeypatch: pytest.MonkeyPatch,
) -> None:
    bind = scanner.bind_position

    def changed(*args: Any, **kwargs: Any) -> str:
        tid = bind(*args, **kwargs)
        _add_peer("new-fill")
        return tid

    monkeypatch.setattr(scanner, "bind_position", changed)
    assert "BLOCKED" in _open() and not sent
    with get_db() as conn:
        assert conn.execute("SELECT status FROM trades WHERE strategy_id='S1'").fetchone()[0] == "FAILED"
        assert not conn.execute("SELECT 1 FROM portfolio_positions WHERE strategy_id='S1'").fetchone()
        assert conn.execute("SELECT 1 FROM portfolio_positions WHERE trade_id='peer'").fetchone()


def test_unknown_order_retains_reservation_on_retry(sent: list[dict], monkeypatch: pytest.MonkeyPatch) -> None:
    fake = scanner._execute_direct

    def timeout(*args: Any, **kwargs: Any) -> None:
        fake(*args, **kwargs)
        raise TimeoutError

    monkeypatch.setattr(scanner, "_execute_direct", timeout)
    assert "pending reconciliation" in _open()
    assert "BLOCKED" in _open() and len(sent) == 1
    with get_db() as conn:
        row = conn.execute("""SELECT t.signal_data FROM trades t JOIN portfolio_positions p ON p.trade_id=t.id
                               WHERE t.status='OPEN' AND t.strategy_id='S1'""").fetchone()
        assert json.loads(row[0])["pending_open_reconcile"] is True


def test_partial_receipt_is_reconciled_even_if_settings_change(
    sent: list[dict], monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = scanner._execute_direct

    def filled(*args: Any, **kwargs: Any) -> None:
        fake(*args, **kwargs)
        kv_set("forven:settings", {"live_allocator": "slots"})
        with get_db() as conn:
            conn.execute("""UPDATE trades SET size=.5, fill_entry_price=100.1,
                            signal_data=json_set(signal_data,'$.entry_finalization_state','finalized_direct')
                            WHERE id=?""", (sent[0]["id"],))

    monkeypatch.setattr(scanner, "_execute_direct", filled)
    assert "x0.5" in _open()
    assert len(sent) == 1 and sent[0]["amount"] == 1.0
    with get_db() as conn:
        assert conn.execute("SELECT entry_price FROM portfolio_positions").fetchone()[0] == 100.1


@pytest.mark.parametrize("fault", ["min_size", "ceiling", "lock", "balance"])
def test_independent_controls_still_hold(
    sent: list[dict], monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    if fault == "balance":
        monkeypatch.setattr("forven.exchange.books.books_enabled", lambda: True)
        monkeypatch.setattr("forven.exchange.books.resolve_open_book", lambda direction: (direction, None))
        monkeypatch.setattr("forven.exchange.books.book_address", lambda book: "route")
        monkeypatch.setattr(scanner, "_book_sizing_equity", lambda book: None)
    elif fault == "ceiling":
        monkeypatch.setattr("forven.exchange.risk.check_live_strategy_ceiling", lambda *a: (False, "operator ceiling"))
    elif fault == "lock":
        monkeypatch.setattr("forven.probation.entry_permission", lambda *a: ("paused", 0, None))
    message = _open(fraction=.001 if fault == "min_size" else .5)
    assert message.startswith(("SKIPPED", "BLOCKED")) and not sent
