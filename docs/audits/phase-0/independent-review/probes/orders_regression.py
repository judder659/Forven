"""Offline close-ownership regressions. Copy into the candidate's isolated tests/ directory.

The repository's recording_close fixture rejects socket connections and unsets
FORVEN_ALLOW_MAINNET. All order handlers are recording doubles. These tests
exercise the authorized operator handler, not HTTP authentication. Like the
shared-wallet tests, synthetic non-reduce adjustments stand in for an armed
signer without granting mainnet permission. Risk state is always the real fixture DB.
"""

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from forven import daemon, live_netting, scanner, system_pause
from forven.api_domains import paper_control, trading
from forven.db import get_db, kv_set
from forven.exchange import hyperliquid as hl, risk
from forven.exchange.entry_guard import account_tag
from forven.routers.live_netting import LiveNettingResolveBody, resolve_live_netting
from tests.test_pool_owner import (
    RecordingClose,
    _kernel_close,
    _read_marker,
    _terminal,
    recording_close as recording_close,
)
from tests.test_shared_close_ownership import shared_wallet as shared_wallet

_REAL_ROUTE = scanner._resolve_trade_vault_address


def _fill(size: float, **overrides: Any) -> dict:
    fields = {"oid": 91, "avgPx": "101", "totalSz": str(size), **overrides}
    return {"status": "ok", "response": {"data": {"statuses": [{"filled": fields}]}}}


@pytest.fixture
def direct(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch
) -> RecordingClose:
    """One open non-netted lot on the master wallet, with real trade routing."""
    rec = recording_close

    def acquire(testnet: bool, *, vault_address: str | None = None) -> tuple:
        assert testnet is False and vault_address is None
        return rec, rec, rec.routed

    monkeypatch.setattr(daemon, "account_scope", lambda testnet: "fixture")
    monkeypatch.setattr(hl, "_exchange_for_trading", acquire)
    monkeypatch.setattr(
        hl, "resolve_configured_testnet", lambda default_testnet=True: False
    )
    monkeypatch.setattr(scanner, "_resolve_trade_vault_address", _REAL_ROUTE)
    monkeypatch.setattr(scanner, "_report_execution_failure", lambda *a, **kw: None)
    monkeypatch.setattr(trading, "_resolve_exchange_testnet", lambda: False)
    monkeypatch.setattr(risk, "_live_netting_on", lambda: False)
    return rec


def _strict_entry(address: str) -> None:
    """Persist the binding fields used by risk._reconcile_claims, without opening any order."""
    owner = account_tag(address)
    with get_db() as conn:
        conn.execute("""INSERT INTO portfolio_strict_preflights
            (trade_id,attempt,terms,leverage,is_cross,claimed_ms,confirmed_ms,units,
             worst_price,upper_price,stop,reserved_usd)
            VALUES ('M1','entry-1','fixture',1,1,1,2,'2','92','92','80','24')""")
        conn.execute(
            """INSERT INTO portfolio_strict_context
            (trade_id,scope_id,account_tag,source,strategy_id,asset,side,book,netted,decision_id,at_ms)
            VALUES ('M1','fixture',?,'scanner','S','BTC','long',NULL,0,NULL,1)""",
            (owner,),
        )
        conn.execute(
            """INSERT INTO portfolio_strict_submissions
            (trade_id,account_tag,client_id,submitted_ms,asset,side,units,price_limit,stop,reserved_usd)
            VALUES ('M1',?,'first-entry',2,'BTC','long','2','92','80','24')""",
            (owner,),
        )
        conn.execute("""INSERT INTO portfolio_strict_acknowledgements
            (trade_id,venue_id,stop_id,received_ms,price,units,evidence)
            VALUES ('M1','831','832',3,'90','2','{}')""")
        conn.execute("""UPDATE trades SET signal_data=json_set(signal_data,
             '$.entry_finalization_state','finalized_direct','$.entry_exchange_order_id','831',
             '$.filled_size',2) WHERE id='M1'""")


@pytest.mark.parametrize("source", ["kernel", "force", "manual"])
@pytest.mark.parametrize(
    "changed", [False, True], ids=["same_wallet", "replacement_wallet"]
)
def test_exit_binds_strict_entry_wallet(
    direct: RecordingClose, source: str, changed: bool
) -> None:
    _strict_entry(direct.routed)
    assert risk._reconcile_claims(False, None)
    if changed:
        direct.routed = "book-b"
        with pytest.raises(ValueError, match="wallet"):
            risk._reconcile_claims(False, None)
    try:
        if source == "force":
            trading.force_close_trade("M1", SimpleNamespace(reason="fixture"))
        elif source == "manual":
            paper_control._live_close_trade(_read_marker()[0], close_reason="manual")
        else:
            _kernel_close(_read_marker()[0], "stop_loss")
    except HTTPException as exc:
        assert changed and exc.status_code in (409, 502)
    row, _ = _read_marker()
    if changed:
        assert not direct.calls, (
            "The replacement wallet must receive no order or cancellation"
        )
        assert row["status"] == "OPEN"
    else:
        assert row["status"] == "CLOSED"
        assert [c[0] for c in direct.calls].count("Ioc") == 1


def _wallet_snapshot(
    rec: RecordingClose, monkeypatch: pytest.MonkeyPatch, size: float, price: float
) -> list[str]:
    """Return the exchange snapshot with matching stop coverage, then lose the IOC reply."""
    sent: list[str] = []
    position = {"coin": "BTC", "szi": str(size), "entryPx": str(price)}
    stop = {
        "coin": "BTC",
        "side": "A",
        "oid": 832,
        "reduceOnly": True,
        "sz": str(size),
        "origSz": str(size),
        "triggerPx": "80",
        "orderType": "Stop Market",
        "isTrigger": True,
        "triggerCondition": "Price below 80",
    }

    def lost(*args: Any, **kwargs: Any) -> dict:
        sent.append(str(kwargs["cloid"]))
        raise TimeoutError("IOC acknowledgement lost")

    monkeypatch.setattr(rec, "order", lost)
    monkeypatch.setattr(hl, "get_positions", lambda **kw: {"positions": [position]})
    monkeypatch.setattr(hl, "get_open_orders", lambda **kw: [stop])
    return sent


def test_legacy_entry_refresh_cannot_erase_a_racing_close(
    direct: RecordingClose, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _wallet_snapshot(direct, monkeypatch, size=2, price=91)
    finalize = risk._finalize_matched_open_trade

    def interleave(conn: Any, trade: dict, position: dict) -> dict | None:
        # The close arrives after the legacy SELECT and before the entry refresh.
        _kernel_close(_read_marker()[0], "stop_loss")
        assert _read_marker()[1]["pending_maker_close"]["client_id"] == sent[0]
        return finalize(conn, trade, position)

    monkeypatch.setattr(risk, "_finalize_matched_open_trade", interleave)
    result = risk.reconcile_exchange_positions(testnet=False)
    _kernel_close(_read_marker()[0], "stop_loss")
    assert len(sent) == 1, (
        f"Reconciler reported synced={result.get('synced')} and a second IOC reached the signer"
    )
    row, data = _read_marker()
    assert row["status"] == "OPEN" and row["fill_entry_price"] == 90
    assert data["pending_maker_close"]["client_id"] == sent[0]


@pytest.mark.parametrize("strict", [False, True], ids=["legacy", "strict"])
def test_stop_metadata_refresh_cannot_erase_a_racing_close(
    direct: RecordingClose, monkeypatch: pytest.MonkeyPatch, strict: bool
) -> None:
    if strict:
        _strict_entry(direct.routed)
    sent = _wallet_snapshot(direct, monkeypatch, size=2, price=90)
    persist, parse = (
        risk._persist_trade_protection_metadata,
        risk.parse_trade_signal_data,
    )

    def interleave(conn: Any, trade_id: str, protection: dict) -> None:
        def after_read(value: object) -> dict:
            # A different worker opens a write transaction after the metadata read.
            scoped.setattr(risk, "parse_trade_signal_data", parse)
            _kernel_close(_read_marker()[0], "stop_loss")
            assert _read_marker()[1]["pending_maker_close"]["client_id"] == sent[0]
            return parse(value)

        with monkeypatch.context() as scoped:
            scoped.setattr(risk, "parse_trade_signal_data", after_read)
            persist(conn, trade_id, protection)

    monkeypatch.setattr(risk, "_persist_trade_protection_metadata", interleave)
    result = risk.reconcile_exchange_positions(testnet=False)
    _kernel_close(_read_marker()[0], "stop_loss")
    assert len(sent) == 1, (
        f"Reconciler reported synced={result.get('synced')} and a second IOC reached the signer"
    )
    assert _read_marker()[1]["pending_maker_close"]["client_id"] == sent[0]


@pytest.mark.parametrize("sync", [False, True], ids=["receipt_first", "wallet_first"])
def test_legacy_partial_exit_waits_for_its_own_receipt(
    direct: RecordingClose, monkeypatch: pytest.MonkeyPatch, sync: bool
) -> None:
    sent = _wallet_snapshot(direct, monkeypatch, size=1, price=90)
    _kernel_close(_read_marker()[0], "stop_loss")
    result = risk.reconcile_exchange_positions(testnet=False) if sync else {}
    row, data = _read_marker(age=True)
    direct.status = _terminal("canceled", 1)
    direct.status["order"]["order"]["cloid"] = sent[0]
    recovery = scanner.sweep_pending_close_reconcile()
    assert recovery["resolved_count"] == 1, (result, recovery["results"])
    assert row["size"] == data["pending_maker_close"]["lot"] == 2
    residual, details = _read_marker()
    assert residual["size"] == 1 and residual["status"] == "OPEN"
    assert len(details["partial_closes"]) == 1 and len(sent) == 1


def _bind_wallet() -> str:
    original = live_netting._stop_account(False)
    assert original
    with get_db() as conn:
        conn.execute(
            "UPDATE trades SET signal_data=json_set(signal_data, '$.netting_account', ?)",
            (original,),
        )

    return original


@pytest.mark.parametrize("case", ["matched", "changed_wallet", "wrong_instrument"])
def test_emergency_flatten_preserves_unrelated_claims(
    recording_close: RecordingClose,
    shared_wallet: dict[str, float],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    rec = recording_close
    original = _bind_wallet()

    def lose_reply(*args: Any, **kwargs: Any) -> dict:
        raise TimeoutError("Original lot close unconfirmed")

    monkeypatch.setattr(rec, "order", lose_reply)
    _kernel_close(_read_marker()[0], "stop_loss")
    claim = _read_marker()[1]["pending_maker_close"]
    assert claim["account"] == account_tag(rec.routed)
    if case == "changed_wallet":
        rec.routed = "book-b"
        assert original != live_netting._stop_account(False)

    # A fresh account-wide emergency reduction remains permitted. Only ownership of
    # its returned receipt and authorization to settle these local lots are in question.
    attempted: list[float] = []

    def flatten(
        coin: str, buy: bool, size: float, price: float, terms: dict, **kwargs: Any
    ) -> dict:
        assert coin == "BTC" and kwargs["reduce_only"] and not buy
        attempted.append(size)
        if case == "wrong_instrument":
            return _fill(size, coin="ETH", side="B", reduceOnly=False)
        shared_wallet[coin] -= size
        return _fill(size, coin="BTC", side="A", reduceOnly=True)

    monkeypatch.setattr("forven.exchange.books.active_book_addresses", lambda: [])
    monkeypatch.setattr(
        live_netting, "exchange_positions", lambda testnet=None: dict(shared_wallet)
    )
    monkeypatch.setattr(
        hl,
        "get_positions",
        lambda **kw: {"positions": [{"coin": "BTC", "szi": str(shared_wallet["BTC"])}]},
    )
    monkeypatch.setattr(rec, "order", flatten)
    monkeypatch.setattr(risk, "log_activity", lambda *a, **kw: None)
    result = risk.close_all_positions()
    row, data = _read_marker()
    assert attempted and attempted[0] == 4
    if case == "matched":
        assert row["status"] == "CLOSED" and data["last_maker_close"] == claim
        assert row["fill_exit_price"] == 101 and data["exit_exchange_order_id"] == "91"
    else:
        assert row["status"] == "OPEN", "Emergency fill settled an unrelated local lot"
        assert (
            data["netting_account"] == original and data["pending_maker_close"] == claim
        )
        assert any(entry.get("close_pending") for entry in result)
        with get_db() as conn:
            assert conn.execute(
                "SELECT 1 FROM portfolio_positions WHERE trade_id='M1'"
            ).fetchone()


@pytest.fixture
def adjustment(
    recording_close: RecordingClose,
    shared_wallet: dict[str, float],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[RecordingClose, dict[str, float]]:
    # Simulate an authorized SDK like tests/test_shared_close_ownership.py.
    # The arming check does not consult risk_state. Supply a liquid synthetic book.
    monkeypatch.setattr(hl, "_assert_execution_allowed", lambda *a, **kw: None)
    monkeypatch.setattr(
        "forven.exchange.liquidity.fetch_asset_ctx",
        lambda asset: {"dayNtlVlm": "500000000"},
    )
    monkeypatch.setattr(
        "forven.exchange.liquidity.fetch_l2_book",
        lambda asset: ([{"px": 99.99, "sz": 1000}], [{"px": 100.01, "sz": 1000}]),
    )
    monkeypatch.setattr(live_netting, "refresh_disaster_stop", lambda *a, **kw: None)
    monkeypatch.setattr(live_netting, "status", lambda: {})
    return recording_close, shared_wallet


def _repair() -> dict:
    return resolve_live_netting(
        LiveNettingResolveBody(coin="BTC", action="trade_to_books")
    )


@pytest.mark.parametrize("reported", [3.0, 5.0], ids=["increase", "reduce"])
def test_manual_repair_waits_for_ambiguous_order(
    adjustment: tuple[RecordingClose, dict[str, float]],
    monkeypatch: pytest.MonkeyPatch,
    reported: float,
) -> None:
    rec, snapshot = adjustment
    snapshot["BTC"] = reported
    live_netting._record_mismatch("BTC", 4, reported)
    live_netting._record_mismatch("BTC", 4, reported)
    attempted: list[tuple[float, str | None]] = []

    def accepted(units: float, client: object | None) -> dict:
        attempted.append((units, str(client) if client else None))
        # Simulated venue applies the order, but its read model hasn't caught up.
        raise TimeoutError("Repair reply lost")

    def reduce(
        coin: str, buy: bool, size: float, price: float, terms: dict, **kwargs: Any
    ) -> dict:
        assert kwargs["reduce_only"] and not buy
        return accepted(-size, kwargs.get("cloid"))

    def increase(orders: list[dict]) -> dict:
        (row,) = orders
        assert row["is_buy"] and not row["reduce_only"]
        return accepted(row["sz"], row["cloid"])

    monkeypatch.setattr(rec, "order", reduce)
    monkeypatch.setattr(rec, "bulk_orders", increase, raising=False)
    for _ in range(2):
        try:
            _repair()
        except HTTPException as exc:
            assert exc.status_code in (409, 502)
    modeled_position = reported + sum(units for units, _ in attempted)
    assert len(attempted) == 1, (
        f"{len(attempted)} repair attempts, modeled balance {modeled_position}, target 4"
    )
    assert modeled_position == live_netting.book_net("BTC") == 4


class RateLimited(Exception):
    status_code = 429


@pytest.mark.parametrize(
    "case", ["active", "kill_switch", "daily_halt", "halt_after_429", "pause", "recovery"]
)
def test_operator_repair_cannot_open_exposure_during_halt(
    adjustment: tuple[RecordingClose, dict[str, float]],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    rec, snapshot = adjustment
    snapshot["BTC"] = 0
    live_netting._record_mismatch("BTC", 4, 0)
    live_netting._record_mismatch("BTC", 4, 0)
    kv_set(
        "risk_state",
        {
            "kill_switch_active": case == "kill_switch",
            "daily_loss_halt": case == "daily_halt",
            "daily_loss_halt_date": risk.get_today().isoformat(),
        },
    )
    if case == "pause":
        system_pause.set_system_paused(True)
    if case == "recovery":
        kv_set("daemon_state", {"recovery_active": True})
    assert risk.is_trading_allowed()[0] is (case in {"active", "halt_after_429"})
    submitted: list[float] = []

    def increase(orders: list[dict]) -> dict:
        (row,) = orders
        assert row["is_buy"] and not row["reduce_only"]
        submitted.append(row["sz"])
        if case == "halt_after_429" and len(submitted) == 1:
            kv_set("risk_state", {"kill_switch_active": True})
            assert not risk.is_trading_allowed()[0]
            raise RateLimited()
        snapshot["BTC"] += row["sz"]
        return _fill(row["sz"])

    monkeypatch.setattr(rec, "bulk_orders", increase, raising=False)
    try:
        _repair()
    except HTTPException as exc:
        assert case != "active" and exc.status_code in (409, 502)
    assert submitted == ([4.0] if case in {"active", "halt_after_429"} else [])
    assert snapshot["BTC"] == (4.0 if case == "active" else 0)


@pytest.mark.parametrize(
    "case",
    ["matched", "confirmed_429", "lost_429", "changed_wallet", "wrong_instrument"],
)
def test_carry_sweep_checks_account_retries_and_receipt(
    adjustment: tuple[RecordingClose, dict[str, float]],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    rec, snapshot = adjustment
    original = _bind_wallet()
    live_netting._set_carry("BTC", 0.12)
    snapshot["BTC"] = 4.12
    attempted: list[str] = []
    if case == "changed_wallet":
        rec.routed = "book-b"
        assert original != live_netting._stop_account(False)

    def record(orders: list[dict]) -> dict:
        (row,) = orders
        assert row["sz"] == 0.12 and not row["reduce_only"] and not row["is_buy"]
        attempted.append(str(row["cloid"]))
        if case == "lost_429":
            raise TimeoutError("order 4290000 response lost")
        if case == "confirmed_429" and len(attempted) == 1:
            raise RateLimited()
        if case == "wrong_instrument":
            return _fill(0.12, coin="ETH", side="B", reduceOnly=True)
        snapshot["BTC"] -= 0.12
        return _fill(0.12, coin="BTC", side="A", reduceOnly=False)

    monkeypatch.setattr(rec, "bulk_orders", record, raising=False)
    monkeypatch.setattr(hl, "get_open_orders", lambda **kw: [])
    daemon._run_live_netting()
    if case == "changed_wallet":
        assert not attempted, "Carry from another wallet reached the signer"
        assert live_netting.carry("BTC") == 0.12
        return
    expected = 2 if case == "confirmed_429" else 1
    assert len(attempted) == expected and len(set(attempted)) == 1, (
        f"{len(attempted)} SDK attempts for {len(set(attempted))} client ID(s)"
    )
    pending = case in {"lost_429", "wrong_instrument"}
    assert live_netting._carry_pending("BTC") is pending
    assert live_netting.carry("BTC") == (0.12 if pending else 0.0)


def test_operator_can_still_reduce_under_halt(
    adjustment: tuple[RecordingClose, dict[str, float]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec, snapshot = adjustment
    snapshot["BTC"] = 5
    live_netting._record_mismatch("BTC", 4, 5)
    live_netting._record_mismatch("BTC", 4, 5)
    kv_set("risk_state", {"kill_switch_active": True})
    assert not risk.is_trading_allowed()[0]
    quantities = []

    def reduce(
        coin: str, buy: bool, size: float, price: float, terms: dict, **kwargs: Any
    ) -> dict:
        assert kwargs["reduce_only"] and not buy and coin == "BTC"
        quantities.append(size)
        snapshot["BTC"] -= size
        return _fill(size, coin="BTC", side="A", reduceOnly=True)

    monkeypatch.setattr(rec, "order", reduce)
    _repair()
    assert snapshot["BTC"] == 4 and quantities == [1.0]
