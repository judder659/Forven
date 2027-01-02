"""One strategy cannot spend another strategy's units after losing a close acknowledgement."""

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from forven import live_netting as netting, scanner
from forven.api_domains import paper_control, trading
from forven.db import get_db, kv_set
from forven.exchange import hyperliquid as hl
from forven.live_netting import active_for
from tests.test_pool_owner import (
    RecordingClose, _kernel_close, _read_marker, _terminal, recording_close as recording_close,
)


@pytest.fixture
def shared_wallet(recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, float]]:
    """Two long lots, a single master wallet and a recording signer with no network access."""
    rec = recording_close
    with get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=json_set(signal_data, '$.netting', 1) WHERE id='M1'")
        conn.execute("""INSERT INTO trades(id,strategy,strategy_id,asset,direction,size,entry_price,
            fill_entry_price,status,execution_type,signal_data,opened_at)
            VALUES('M2','S2','S2','BTC','long',2,90,90,'OPEN','live',
            '{"netting":true,"stop_loss":80}','2024-01-01')""")
    wallet = {"BTC": 4.0}
    monkeypatch.setattr(netting, "_schema_ready", [False])
    monkeypatch.setattr(netting, "_filled_closes", {})
    monkeypatch.setattr(netting, "_last_order_at", {})
    monkeypatch.setattr(netting, "active_for", active_for)
    def positions(testnet: bool, *, expected_wallet: tuple[bool, str] | None = None) -> dict[str, float]:
        if expected_wallet is not None:
            from forven.exchange.entry_guard import account_tag

            assert expected_wallet == (testnet, account_tag(rec.routed))
        return dict(wallet)

    monkeypatch.setattr(netting, "exchange_positions", positions)
    monkeypatch.setattr(scanner, "_resolve_trade_vault_address", lambda *a, **kw: None)
    monkeypatch.setattr(scanner, "_report_execution_failure", lambda *a, **kw: None)
    monkeypatch.setattr(trading, "_resolve_exchange_testnet", lambda: False)
    monkeypatch.setattr(paper_control, "_live_testnet", lambda: False)
    monkeypatch.setattr(hl, "resolve_configured_testnet", lambda default_testnet=True: False)

    def acquire(testnet: bool, *, vault_address: str | None = None) -> tuple[RecordingClose, RecordingClose, str]:
        assert testnet is False and vault_address is None
        return rec, rec, rec.routed

    monkeypatch.setattr(hl, "_exchange_for_trading", acquire)
    kv_set(netting.SETTINGS_KV_KEY, {"live_netting_enabled": True})
    netting._invalidate_enabled()
    try:
        assert netting.active_for(None)
        yield wallet
    finally:
        kv_set(netting.SETTINGS_KV_KEY, {})
        netting._invalidate_enabled()


@pytest.mark.parametrize("source", ["kernel_stop", "force"])
@pytest.mark.parametrize("failure", ["lost", "missing_price"])
def test_shared_close_needs_the_original_receipt(
    recording_close: RecordingClose, shared_wallet: dict[str, float], monkeypatch: pytest.MonkeyPatch,
    source: str, failure: str,
) -> None:
    rec = recording_close
    attempts = []

    def send(asset: str, buy: bool, size: float, price: float, terms: dict, **kwargs: Any) -> dict:
        assert kwargs["reduce_only"] and not buy and terms["limit"]["tif"] == "Ioc"
        attempts.append((str(kwargs.get("cloid") or ""), _read_marker()[1].get("pending_maker_close")))
        shared_wallet[asset] -= size
        if failure == "lost":
            raise TimeoutError("accepted but reply lost")
        return {"status": "ok", "response": {"data": {"statuses": [{"filled": {"oid": 42, "totalSz": "2"}}]}}}

    monkeypatch.setattr(rec, "order", send)
    for _ in range(2):
        if source == "kernel_stop":
            _kernel_close(_read_marker()[0], "stop_loss")
        else:
            trading.force_close_trade("M1", SimpleNamespace(reason="operator"))
        # Expiry of the original short-lived lock is not a terminal order receipt.
        netting._release_close("M1")
    assert (shared_wallet["BTC"], len(attempts)) == (2, 1)
    row, signal = _read_marker(age=True)
    assert row["status"] == "OPEN" and row["fill_exit_price"] is None and row["size"] == 2
    client, claim = attempts[0]
    assert client and claim == signal["pending_maker_close"] and claim["client_id"] == client
    assert signal["pending_close_reconcile"] and claim["units"] == claim["lot"] == 2
    rec.status = _terminal("filled", 0)
    rec.status["order"]["order"]["cloid"] = client
    assert scanner.sweep_pending_close_reconcile()["resolved_count"] == 1
    row, _ = _read_marker()
    assert row["status"] == "CLOSED" and row["fill_exit_price"] == 101
    with get_db() as conn:
        assert conn.execute("SELECT size FROM trades WHERE id='M2' AND status='OPEN'").fetchone()[0] == 2
    assert not [c for c in rec.calls if c[0] == "retire"]
    assert netting.expected_position("BTC") == shared_wallet["BTC"] == 2


def _check_slice() -> None:
    with get_db() as conn:
        children = conn.execute(
            "SELECT id, size FROM trades WHERE status='CLOSED' AND json_extract(signal_data, '$.partial_of')='M1'",
        ).fetchall()
        assert conn.execute("SELECT size FROM trades WHERE id='M2' AND status='OPEN'").fetchone()[0] == 2
    assert len(children) == 1 and children[0]["size"] == 1
    assert _read_marker()[1]["partial_closes"][0]["child_id"] == children[0]["id"]


def test_shared_manual_slice_binds_the_original_lot(
    recording_close: RecordingClose, shared_wallet: dict[str, float], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(paper_control, "_resolve_open_trade", lambda session_id: ({}, _read_marker()[0]))
    monkeypatch.setattr(paper_control, "_refresh", lambda session_id: {})
    paper_control.partial_close_paper_position("session", qty=1)
    row, data = _read_marker()
    assert row["status"] == "OPEN" and row["size"] == 1
    assert data["last_maker_close"]["lot"] == 2 and data["last_maker_close"]["units"] == 1
    _check_slice()
    assert netting.expected_position("BTC") == 3
    assert recording_close.calls == [("Ioc", "BTC", False, 1., True)]


def test_shared_available_reduction_retains_identity_even_for_a_maker_request(
    recording_close: RecordingClose, shared_wallet: dict[str, float], monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared_wallet["BTC"] = 1
    monkeypatch.setattr(netting, "mismatches", lambda **kw: {"BTC": {}})
    _kernel_close(_read_marker()[0], "signal")
    row, data = _read_marker()
    assert row["status"] == "OPEN" and row["size"] == 1
    assert data["last_maker_close"]["lot"] == 2 and data["last_maker_close"]["units"] == 1
    _check_slice()
    assert recording_close.calls == [("Ioc", "BTC", False, 1., True)]


@pytest.mark.parametrize("failure", ["lost", "unknown_price", "confirmed", "rejected"])
def test_adjustment_close_across_zero_checks_one_specific_ioc(
    recording_close: RecordingClose, shared_wallet: dict[str, float], monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """A local long offset by a short needs a non-reduce-only exit on the shared wallet."""
    rec = recording_close
    shared_wallet["BTC"] = 0
    with get_db() as conn:
        conn.execute("UPDATE trades SET direction='short' WHERE id='M2'")
    # Validate the actual scoped netting proof, order construction and signed
    # call path on an offline recording signer. The fake has no account keys.
    monkeypatch.setattr(hl, "_assert_execution_allowed", lambda testnet: None)
    monkeypatch.setattr("forven.exchange.liquidity.check_order_liquidity", lambda *a, **kw: (True, ""))
    attempts = []

    def bulk(orders: list[dict]) -> dict:
        order, = orders
        assert not order["is_buy"] and not order["reduce_only"] and order["sz"] == 2
        assert order["coin"] == "BTC" and order["order_type"] == {"limit": {"tif": "Ioc"}}
        attempts.append((str(order["cloid"]), _read_marker()[1].get("pending_maker_close")))
        if failure == "lost":
            # No proof of rate limiting. The wallet read can lag acceptance.
            raise TimeoutError("receipt for order 429 unavailable")
        status = {"filled": {"oid": 42, "totalSz": "2"}}
        if failure == "confirmed":
            status["filled"]["avgPx"] = "101"
        if failure == "rejected":
            status = {"error": "definitive adjustment refusal"}
        return {"status": "ok", "response": {"data": {"statuses": [status]}}}

    monkeypatch.setattr(rec, "bulk_orders", bulk, raising=False)
    _kernel_close(_read_marker()[0], "stop_loss")
    if failure in {"lost", "unknown_price"}:
        netting._release_close("M1")
        _kernel_close(_read_marker()[0], "stop_loss")
    assert len(attempts) == 1
    client, claim = attempts[0]
    assert claim and claim["client_id"] == client and claim["reduce_only"] is False
    row, data = _read_marker(age=True)
    if failure == "rejected":
        assert row["status"] == "OPEN" and "pending_maker_close" not in data
        assert not data.get("pending_close_reconcile")
        return
    if failure in {"lost", "unknown_price"}:
        assert row["status"] == "OPEN" and data["pending_maker_close"] == claim
        # The right ID with a mismatched order kind must leave the hold intact.
        rec.status = _terminal("filled", 0)
        detail = rec.status["order"]["order"]
        detail["cloid"] = client
        assert scanner.sweep_pending_close_reconcile()["pending_count"] == 1
        detail["reduceOnly"] = False
        assert scanner.sweep_pending_close_reconcile()["resolved_count"] == 1
    row, data = _read_marker()
    assert row["status"] == "CLOSED" and row["fill_exit_price"] == 101
    assert data["last_maker_close"]["client_id"] == client
    assert not [c for c in rec.calls if c[0] == "retire"]
    assert netting.expected_position("BTC") == -2


@pytest.mark.parametrize("held", [3., 5.], ids=["adjustment", "reduction"])
@pytest.mark.parametrize("race", ["competing_close", "wallet_change", "none"])
def test_manual_repair_checks_ownership_after_acquiring_the_signer(
    recording_close: RecordingClose, shared_wallet: dict[str, float], monkeypatch: pytest.MonkeyPatch,
    held: float, race: str,
) -> None:
    from forven.db import get_db_immediate
    from forven.exchange.entry_guard import account_tag
    from forven.portfolio import maker_close

    rec = recording_close
    shared_wallet["BTC"] = held
    acquire = hl._exchange_for_trading
    effects = []

    def race_at_acquisition(*args: Any, **kwargs: Any) -> tuple[RecordingClose, RecordingClose, str]:
        signer = acquire(*args, **kwargs)
        if race == "competing_close":
            with get_db_immediate() as conn:
                maker_close.reserve(
                    conn, "M1", account=account_tag(rec.routed), asset="BTC", buy=False, units=2, requested=2,
                    client_id="earlier-order",
                )
        elif race == "wallet_change":
            rec.routed = "changed"
        return signer

    def send(*args: Any, **kwargs: Any) -> dict:
        effects.append((args, kwargs))
        shared_wallet["BTC"] += 1 if held == 3 else -1
        return {"status": "ok", "response": {"data": {"statuses": [
            {"filled": {"oid": 7, "avgPx": "100", "totalSz": "1"}},
        ]}}}

    monkeypatch.setattr(hl, "_exchange_for_trading", race_at_acquisition)
    monkeypatch.setattr(hl, "_assert_execution_allowed", lambda *a, **kw: None)
    monkeypatch.setattr("forven.exchange.liquidity.check_order_liquidity", lambda *a, **kw: (True, ""))
    monkeypatch.setattr(netting, "refresh_disaster_stop", lambda *a, **kw: None)
    monkeypatch.setattr(rec, "order", send)
    monkeypatch.setattr(rec, "bulk_orders", send, raising=False)
    if race == "none":
        assert netting.resolve_mismatch("BTC", "trade_to_books")["orders"] == 1
        assert len(effects) == 1 and shared_wallet["BTC"] == 4
    else:
        with pytest.raises(ValueError):
            netting.resolve_mismatch("BTC", "trade_to_books")
        assert not effects
        if race == "competing_close":
            assert _read_marker()[1]["pending_maker_close"]["client_id"] == "earlier-order"


@pytest.mark.parametrize("source", ["signal", "stop_loss", "force", "close_books", "trade_to_books"])
def test_recorded_shared_wallet_must_match_before_the_first_close(
    recording_close: RecordingClose, shared_wallet: dict[str, float], source: str,
) -> None:
    with get_db() as conn:
        conn.execute(
            "UPDATE trades SET signal_data=json_set(signal_data, '$.netting_account', ?) WHERE id='M1'",
            (netting._stop_account(False),),
        )
    recording_close.routed = "replacement-account"
    if source in {"close_books", "trade_to_books"}:
        shared_wallet["BTC"] = 0
        with pytest.raises(ValueError, match="original wallet"):
            netting.resolve_mismatch("BTC", source)
    elif source == "force":
        trading.force_close_trade("M1", SimpleNamespace(reason="operator"))
    else:
        _kernel_close(_read_marker()[0], source)
    assert not recording_close.calls
    assert _read_marker()[0]["status"] == "OPEN"


@pytest.mark.parametrize("change", [False, True])
def test_claim_checks_the_recorded_wallet_again_after_acquisition(
    recording_close: RecordingClose, shared_wallet: dict[str, float], monkeypatch: pytest.MonkeyPatch, change: bool,
) -> None:
    with get_db() as conn:
        conn.execute(
            "UPDATE trades SET signal_data=json_set(signal_data, '$.netting_account', ?) WHERE id='M1'",
            (netting._stop_account(False),),
        )
    acquire = hl._exchange_for_trading

    def switch(*args: Any, **kwargs: Any) -> tuple[RecordingClose, RecordingClose, str]:
        if change:
            recording_close.routed = "new-wallet"
        return acquire(*args, **kwargs)

    monkeypatch.setattr(hl, "_exchange_for_trading", switch)
    _kernel_close(_read_marker()[0], "stop_loss")
    row, data = _read_marker()
    if change:
        assert not recording_close.calls
        assert row["status"] == "OPEN" and "pending_maker_close" not in data
    else:
        assert row["status"] == "CLOSED"
        assert data["last_maker_close"]["netting_account"] == netting._stop_account(False)


@pytest.mark.parametrize("source", ["netting_operator", "kernel_converge", "stale_price_map", "scanner_signal",
                                    "maker_close_receipt", "exchange_fill_ledger"])
def test_a_price_and_a_label_are_not_the_pending_orders_receipt(
    recording_close: RecordingClose, source: str,
) -> None:
    from forven.trade_state import close_trade_record

    recording_close.submission_error = TimeoutError("reply lost")
    assert recording_close.close()["execution_mode"] == "maker_unconfirmed"
    row, signal = _read_marker()
    result = close_trade_record(
        "M1", exit_price=100, fill_exit_price=100, close_reason="reconcile_flat",
        close_price_source=source, expected_open_fields={"signal_data": row["signal_data"]},
    )
    assert result is None
    current, details = _read_marker()
    assert current["status"] == "OPEN" and details == signal


@pytest.mark.parametrize("bad", [{"coin": "ETH"}, {"side": "B"}, {"origSz": "3"}, {"reduceOnly": False}])
def test_contradictory_immediate_fill_stays_pending(
    recording_close: RecordingClose, shared_wallet: dict[str, float], monkeypatch: pytest.MonkeyPatch, bad: dict,
) -> None:
    order = recording_close.order

    def wrong_fill(*args: Any, **kwargs: Any) -> dict:
        response = order(*args, **kwargs)
        response["response"]["data"]["statuses"][0]["filled"].update(bad)
        return response

    monkeypatch.setattr(recording_close, "order", wrong_fill)
    _kernel_close(_read_marker()[0], "stop_loss")
    row, data = _read_marker()
    assert row["status"] == "OPEN" and row["fill_exit_price"] is None and data["pending_close_reconcile"]
    assert data["pending_maker_close"]["units"] == 2
    assert recording_close.calls == [("Ioc", "BTC", False, 2., True)]
