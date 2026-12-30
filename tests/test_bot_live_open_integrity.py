"""No exchange request may precede registration or masquerade as a confirmed entry."""
from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from forven import db, regime, scanner
from forven.api_domains import bot_factory as domain
from forven.bot_factory import live_exec
from forven.exchange import books, risk
from forven.portfolio import binding
from forven.scanner import _execute_direct
from tests.test_bot_replay_evidence import _forward_record, _record


@pytest.fixture()
def armed(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict, Mock]:
    bot_id = db.create_bot({"name": "Replay", "model": "test-model", "stop_loss_pct": 2.0})
    _forward_record(bot_id)
    _record(bot_id)
    config = domain.api_go_live(bot_id, "GO LIVE", 500.0)
    monkeypatch.setattr(books, "books_enabled", lambda: False)
    monkeypatch.setattr(risk, "can_open", lambda *a, **kw: (True, 0.0, "ok"))
    monkeypatch.setattr(risk, "check_live_portfolio_budget", lambda *a, **kw: (True, "ok"))
    monkeypatch.setattr(risk, "check_live_strategy_ceiling", lambda *a, **kw: (True, "ok"))
    monkeypatch.setattr(regime, "check_direction_regime_gate", lambda *a, **kw: (True, "ok"))
    monkeypatch.setattr(scanner, "_get_real_account_equity", lambda: 1000.0)
    # Stub only the order boundary and notification delivery. The real SQLite
    # intent, fill persistence, risk slot and failed-intent cleanup still run.
    send = Mock(return_value={"fill_price_unknown": True})
    monkeypatch.setattr(scanner, "_execute_direct", send)
    monkeypatch.setattr(
        scanner, "_report_execution_failure",
        lambda sid, action, tid, reason: scanner._fail_unfilled_open_trade(tid, reason)
        if action == "open" else None,
    )
    return config, send


def _attempt(bot: dict, **order: object) -> tuple[dict | None, str]:
    default = {"ticker": "BTC/USDT", "direction": "long", "qty": 1, "ref_price": 100.0}
    return live_exec.open_live(bot, **(default | order))


@pytest.mark.parametrize("field,value", [
    ("qty", float("nan")), ("qty", float("inf")), ("qty", True),
    ("ref_price", float("nan")), ("ref_price", float("inf")), ("direction", "unknown"),
])
def test_invalid_order_never_reaches_execution(armed: tuple[dict, Mock], field: str, value: object) -> None:
    bot, send = armed
    position, message = _attempt(bot, **{field: value})
    assert position is None and "blocked" in message
    send.assert_not_called()


@pytest.mark.parametrize("field,value", [
    ("capital_allocation", float("inf")), ("capital_allocation", 0), ("max_position_pct", -10),
    ("max_position_pct", float("nan")), ("stop_loss_pct", float("nan")), ("stop_loss_pct", 100),
    ("stop_loss_pct", 0.000000001), ("execution_mode", "paper"),
])
def test_malformed_risk_settings_are_never_replaced_with_defaults(
    armed: tuple[dict, Mock], field: str, value: object,
) -> None:
    bot, send = armed
    position, message = _attempt({**bot, field: value})
    assert position is None and "blocked" in message
    send.assert_not_called()


@pytest.mark.parametrize("gate", ["regime", "routing", "equity", "ceiling"])
def test_unavailable_or_invalid_budget_evidence_blocks_only_new_orders(
    armed: tuple[dict, Mock], monkeypatch: pytest.MonkeyPatch, gate: str,
) -> None:
    bot, send = armed
    if gate == "regime":
        monkeypatch.setattr(regime, "check_direction_regime_gate", Mock(side_effect=RuntimeError))
    elif gate == "routing":
        monkeypatch.setattr(books, "books_enabled", Mock(side_effect=RuntimeError))
    elif gate == "ceiling":
        monkeypatch.setattr(risk, "get_live_notional_ceilings", lambda: {f"bot:{bot['id']}": {"ceiling_usd": 0}})
    else:
        monkeypatch.setattr(scanner, "_get_real_account_equity", lambda: float("nan"))
    position, message = _attempt(bot)
    assert position is None and "blocked" in message
    send.assert_not_called()
    assert domain.api_go_paper(bot["id"])["execution_mode"] == "paper"


def test_registration_failure_cannot_submit_or_leave_a_phantom_position(
    armed: tuple[dict, Mock], monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, send = armed
    monkeypatch.setattr(risk, "register", Mock(side_effect=RuntimeError("registration failed")))
    position, message = _attempt(bot)
    send.assert_not_called()
    assert position is None and "risk" in message
    assert db.get_open_bot_positions(bot["id"]) == []
    with db.get_db() as conn:
        record = conn.execute("SELECT status, fill_entry_price FROM trades WHERE execution_type='live'").fetchone()
        assert record["status"] == "FAILED"
        assert record["fill_entry_price"] is None
        assert conn.execute("SELECT COUNT(*) FROM portfolio_positions").fetchone()[0] == 0


@pytest.mark.parametrize("receipt", [None, {"fill_price_unknown": True}, {"fill_persistence_failed": True}, "timeout"])
def test_unknown_entry_is_reserved_for_reconciliation_and_never_resubmitted(
    armed: tuple[dict, Mock], receipt: object,
) -> None:
    bot, send = armed
    if receipt == "timeout":
        send.side_effect = TimeoutError("Unknown order outcome")
    else:
        send.return_value = receipt
    position, message = _attempt(bot)
    assert position is None and "reconcil" in message.lower()
    [row] = db.get_open_bot_positions(bot["id"])
    assert row["pending_open_reconcile"] is True
    with db.get_db() as conn:
        trade = conn.execute("SELECT * FROM trades WHERE id = ?", (row["trade_id"],)).fetchone()
        assert trade["fill_entry_price"] is None
        assert json.loads(trade["signal_data"])["pending_open_reconcile"] is True
        assert conn.execute("SELECT COUNT(*) FROM portfolio_positions").fetchone()[0] == 1
    # Startup risk reconciliation must not drop an ambiguous intent just
    # because the transport failed before returning an order ID.
    risk.sync_from_trades()
    with db.get_db() as conn:
        recovered = conn.execute("SELECT trade_id, asset, direction, execution_type FROM portfolio_positions").fetchall()
    assert [tuple(item) for item in recovered] == [(row["trade_id"], "BTC", "long", "live")]
    position, message = _attempt(bot, ticker="ETH/USDT")
    assert position is None and "reconcil" in message.lower()
    assert send.call_count == 1


def test_only_persisted_partial_fill_is_returned(armed: tuple[dict, Mock]) -> None:
    bot, send = armed

    def fill(action: str, trade_id: str, *args: object, **kwargs: object) -> dict:
        assert action == "open" and kwargs["stop_loss"] == 98.0
        with db.get_db() as conn:
            trade = conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()
            assert trade["fill_entry_price"] is None
            assert trade["signal_entry_price"] == 100.0
            assert conn.execute("SELECT COUNT(*) FROM portfolio_positions").fetchone()[0] == 1
        assert scanner._persist_live_entry_fill(
            trade_id, 100.1, signal_price=100.0, exchange_order_id="test-order", filled_size=0.6, mark_price=100.0,
        )
        return {"entry_price": 100.1, "filled_size": 0.6}

    send.side_effect = fill
    position, message = _attempt(bot)
    assert "LIVE-OPEN" in message
    assert (position["entry_price"], position["qty"]) == (100.1, 0.6)
    assert not db.get_open_bot_positions(bot["id"])[0]["pending_open_reconcile"]


@pytest.mark.parametrize("failure", ["halt", "leverage", "timeout"])
def test_real_scanner_distinguishes_a_preflight_refusal_from_uncertain_submission(
    armed: tuple[dict, Mock], monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    bot, send = armed
    send.side_effect = _execute_direct
    monkeypatch.setattr("forven.sim.clock.is_sim_active", lambda: False)
    monkeypatch.setattr("forven.live_netting.active_for", lambda _: False)
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: True)
    monkeypatch.setattr(scanner, "_resolve_trade_vault_address", lambda tid, strict: None)
    monkeypatch.setattr(risk, "is_trading_allowed", lambda: (failure != "halt", "kill switch"))
    leverage = Mock(return_value={"error": "leverage refused"} if failure == "leverage" else {})
    market = Mock(side_effect=TimeoutError("response unavailable"))
    monkeypatch.setattr("forven.exchange.hyperliquid.set_leverage", leverage)
    monkeypatch.setattr("forven.exchange.hyperliquid.market_order", market)

    position, message = _attempt(bot)
    assert position is None
    with db.get_db() as conn:
        status = conn.execute("SELECT status FROM trades WHERE execution_type = 'live'").fetchone()[0]
        slots = conn.execute("SELECT COUNT(*) FROM portfolio_positions").fetchone()[0]
    if failure == "timeout":
        market.assert_called_once()
        assert "reconcil" in message.lower() and (status, slots) == ("OPEN", 1)
        assert db.get_open_bot_positions(bot["id"])[0]["pending_open_reconcile"]
    else:
        market.assert_not_called()
        assert "blocked" in message and (status, slots) == ("FAILED", 0)
        assert not db.get_open_bot_positions(bot["id"])


@pytest.mark.parametrize(("qty", "size_pct", "expected"), [
    (0.3000009, None, 0.3),
    (99, None, 1.0),
    (99, 25, 0.25),
    (0.2, 25, 0.2),
    (0.001, 100, None),
    (1, True, None),
    (1, 0, None),
    (1, float("nan"), None),
    (1, 101, None),
])
def test_live_sizing_never_enlarges_a_request_or_exceeds_wallet_limits(
    armed: tuple[dict, Mock], qty: float, size_pct: object, expected: float | None,
) -> None:
    bot, send = armed
    extra = {} if size_pct is None else {"size_pct": size_pct}
    _attempt(bot, qty=qty, **extra)
    if expected is None:
        send.assert_not_called()
        assert not db.get_open_bot_positions(bot["id"])
        return
    send.assert_called_once()
    assert send.call_args.args[5] == expected
    assert db.get_open_bot_positions(bot["id"])[0]["qty"] == expected


def test_sizing_request_survives_the_internal_order_broker(
    armed: tuple[dict, Mock], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.bot_factory import manager, runner

    config, send = armed
    bot_id = config["id"]
    token = manager.issue_bot_token(bot_id, "test")
    monkeypatch.setattr(manager, "bot_process_is_live", Mock(return_value=True))

    def broker(op: str, _direct: object, **kwargs: object) -> list:
        return domain.api_bot_live(bot_id, token, op, kwargs)["result"]

    monkeypatch.setattr(runner.bot_writes, "live", broker)
    bot = runner.BotRunner(bot_id, parent_pid=1)
    bot._config = config
    bot._execute_open_routed(
        ticker="BTC/USDT", action="BUY", qty=10, market_price=100, levels={"size_pct": 25}, reasoning="test",
    )
    assert send.call_args.args[5] == 0.25


def test_stale_runner_cannot_bypass_stored_position_limit(
    armed: tuple[dict, Mock], monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, send = armed
    monkeypatch.setattr(db, "get_open_bot_positions", Mock(return_value=[{"ticker": "ETH/USDT"}]))
    pos, message = _attempt({**config, "max_concurrent_positions": 1})
    assert pos is None and "position limit" in message
    send.assert_not_called()


def test_paper_test_mode_blocks_live_submission_but_never_prevents_disarming(armed: tuple[dict, Mock]) -> None:
    bot, send = armed
    db.kv_set("forven:settings", {"paper_test_mode_enabled": True})
    position, message = _attempt(bot)
    assert position is None and "paper test" in message.lower()
    send.assert_not_called()
    assert db.get_open_bot_positions(bot["id"]) == []
    assert domain.api_go_paper(bot["id"])["execution_mode"] == "paper"


def test_enabling_test_mode_after_submission_preserves_uncertain_live_exposure(armed: tuple[dict, Mock]) -> None:
    bot, send = armed

    def ambiguous(*args: object, **kwargs: object) -> dict:
        db.kv_set("forven:settings", {"paper_test_mode_enabled": True})
        raise TimeoutError("request accepted but response lost")

    send.side_effect = ambiguous
    position, message = _attempt(bot)
    assert position is None and "reconcil" in message.lower()
    [row] = db.get_open_bot_positions(bot["id"])
    assert row["pending_open_reconcile"] is True
    risk.sync_from_trades()
    with db.get_db() as conn:
        assert conn.execute("SELECT trade_id FROM portfolio_positions").fetchone()[0] == row["trade_id"]
    assert _attempt(bot)[0] is None
    send.assert_called_once()


def test_mode_changed_before_reservation_never_creates_a_live_intent(
    armed: tuple[dict, Mock], monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, send = armed
    # Inject before the writer lock. Trade creation now runs inside the binding transaction.
    original = binding.bind

    def changed(*args: object, **kwargs: object) -> str:
        db.kv_set("forven:settings", {"paper_test_mode_enabled": True})
        return original(*args, **kwargs)

    monkeypatch.setattr(binding, "bind", changed)
    position, message = _attempt(bot)
    assert position is None and "paper test" in message.lower()
    send.assert_not_called()
    assert db.get_open_bot_positions(bot["id"]) == []


def test_broker_cannot_open_a_bot_switched_to_a_paper_only_type_before_the_writer_lock(
    armed: tuple[dict, Mock], monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, send = armed
    # Inject before the writer lock. Trade creation now runs inside the binding transaction.
    original = binding.bind

    def changed(*args: object, **kwargs: object) -> str:
        with db.get_db() as conn:
            conn.execute("UPDATE bot_configs SET bot_type='grid' WHERE id=?", (bot["id"],))
        return original(*args, **kwargs)

    monkeypatch.setattr(binding, "bind", changed)
    position, message = _attempt(bot)
    assert position is None and "paper only" in message
    send.assert_not_called()
    assert db.get_open_bot_positions(bot["id"]) == []
    assert domain.api_go_paper(bot["id"])["execution_mode"] == "paper"


def test_rule_bot_refuses_new_entries_but_keeps_protective_close_during_paper_test(
    armed: tuple[dict, Mock],
) -> None:
    bot, send = armed
    rule = {**bot, "bot_type": "signal"}
    position, message = _attempt(rule)
    assert position is None and "paper only" in message
    send.assert_not_called()
    trade_id = db.execute_bot_trade(
        bot["id"], "BTC/USDT", "long", .25, price=100, asset="BTC", execution_type="live",
    )
    db.kv_set("forven:settings", {"paper_test_mode_enabled": True})
    send.return_value = {"_close_reconcile_state": "pending"}
    result = live_exec.close_live(
        rule, position={"trade_id": trade_id, "current_price": float("inf")}, reason="protective_stop",
    )
    assert result["state"] == "pending"
    send.assert_called_once()
    assert send.call_args.args[:2] == ("close", trade_id)
    assert send.call_args.args[-1] == 100.0
    assert db.get_open_bot_positions(bot["id"])[0]["trade_id"] == trade_id


@pytest.mark.parametrize("fail_after_insert", [False, True])
def test_position_and_trade_are_committed_together(
    armed: tuple[dict, Mock],
    monkeypatch: pytest.MonkeyPatch,
    fail_after_insert: bool,
) -> None:
    bot, send = armed
    original = risk.register
    inspected = []

    def register(trade_id: str, *args: object, **kwargs: object) -> None:
        original(trade_id, *args, **kwargs)
        with db.get_db() as reader:
            assert not reader.execute("SELECT id FROM trades WHERE id=?", (trade_id,)).fetchone()
            assert not reader.execute(
                "SELECT trade_id FROM portfolio_positions WHERE trade_id=?", (trade_id,)
            ).fetchone()
        inspected.append(trade_id)
        if fail_after_insert:
            raise RuntimeError("registration did not finish")

    monkeypatch.setattr(risk, "register", register)
    _attempt(bot)
    [tid] = inspected
    with db.get_db() as reader:
        row = reader.execute(
            "SELECT t.status,p.trade_id FROM trades t LEFT JOIN portfolio_positions p ON p.trade_id=t.id WHERE t.id=?",
            (tid,),
        ).fetchone()
    assert tuple(row) == (("FAILED", None) if fail_after_insert else ("OPEN", tid))
    assert send.call_count == int(not fail_after_insert)


@pytest.mark.parametrize(
    "decimals,quantity,expected", [(1, 1, 0.9), (2, 0.339, 0.33), (0, 1, None), (None, 1, None)]
)
def test_mainnet_bot_reserves_exact_lots_at_the_valuation_bound(
    armed: tuple[dict, Mock],
    monkeypatch: pytest.MonkeyPatch,
    decimals: int | None,
    quantity: float,
    expected: float | None,
) -> None:
    from forven.exchange import hyperliquid as hl

    bot, send = armed
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: False)
    monkeypatch.setattr(hl, "_get_sz_decimals", lambda url: {} if decimals is None else {"BTC": decimals})
    _attempt(bot, qty=quantity, request_id="approval", requested_ms=time.time_ns() // 1_000_000)
    if expected is None:
        send.assert_not_called()
        assert not db.get_open_bot_positions(bot["id"])
    else:
        send.assert_called_once()
        assert send.call_args.args[5] == expected
        assert db.get_open_bot_positions(bot["id"])[0]["qty"] == expected


@pytest.mark.parametrize("request_id,delay_ms", [(None, 0), (" ", 0), ("fresh", -60_000), ("old", 120_000)])
def test_mainnet_bot_rejects_missing_or_stale_broker_identity(
    armed: tuple[dict, Mock],
    monkeypatch: pytest.MonkeyPatch,
    request_id: str | None,
    delay_ms: int,
) -> None:
    bot, send = armed
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: False)
    result, reason = _attempt(bot, request_id=request_id, requested_ms=time.time_ns() // 1_000_000 - delay_ms)
    assert result is None and "stale bot request" in reason
    send.assert_not_called()
    assert not db.get_open_bot_positions(bot["id"])
