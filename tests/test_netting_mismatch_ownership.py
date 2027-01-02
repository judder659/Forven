"""An operator's net-position snapshot cannot settle another worker's exit."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import Mock

import pytest

from forven import live_netting as netting, scanner, trade_state
from forven.db import get_db, get_db_immediate, kv_set
from forven.exchange import hyperliquid as hl
from forven.portfolio import maker_close
from tests.test_pool_owner import RecordingClose, _kernel_close, _read_marker, recording_close  # noqa: F401

_ACTIVE_FOR = netting.active_for


@pytest.fixture
def netted(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> tuple[RecordingClose, dict[str, float]]:
    recorder = recording_close
    wallet = {"BTC": 2.0}

    def acquire(testnet: bool, *, vault_address: str | None = None) -> tuple[RecordingClose, RecordingClose, str]:
        assert not testnet and vault_address is None
        return recorder, recorder, recorder.routed

    kv_set(netting.SETTINGS_KV_KEY, {"live_netting_enabled": True})
    netting._invalidate_enabled()
    monkeypatch.setattr(netting, "_last_order_at", {})
    monkeypatch.setattr(netting, "_filled_closes", {})
    monkeypatch.setattr(netting, "active_for", _ACTIVE_FOR)
    monkeypatch.setattr(netting, "_testnet", lambda: False)
    monkeypatch.setattr(netting, "exchange_positions", lambda testnet: dict(wallet))
    monkeypatch.setattr(hl, "_exchange_for_trading", acquire)
    monkeypatch.setattr(hl, "get_open_orders", lambda testnet: [])
    monkeypatch.setattr(scanner, "_resolve_trade_vault_address", lambda *args, **kwargs: None)
    monkeypatch.setattr(scanner, "_report_execution_failure", lambda *args, **kwargs: None)
    with get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=json_set(signal_data, '$.netting', 1) WHERE id='M1'")
    netting._record_mismatch("BTC", 2.0, 0.0)
    return recorder, wallet


def _reserve_ioc() -> dict:
    with get_db_immediate() as conn:
        return maker_close.reserve(
            conn, "M1", account="fixture", asset="BTC", buy=False, units=2.0, requested=2.0,
            client_id="new-owner", phase="ioc",
        )


def _record_repairs(monkeypatch: pytest.MonkeyPatch) -> Mock:
    repair = Mock(return_value={"filled_size": 2.0})
    monkeypatch.setattr(hl, "close_position", repair)
    monkeypatch.setattr(netting, "_maintenance_order", repair)
    monkeypatch.setattr(netting, "refresh_disaster_stop", Mock())
    return repair


def _assert_held() -> None:
    row, _ = _read_marker()
    assert row["status"] == "OPEN" and row["exit_price"] is None
    assert "BTC" in netting.mismatches()
    with get_db() as conn:
        assert conn.execute("SELECT 1 FROM portfolio_positions WHERE trade_id='M1'").fetchone()


@pytest.mark.parametrize("action,held", [("close_books", 0.0), ("trade_to_books", 0.0), ("trade_to_books", 4.0)])
def test_manual_repair_cannot_consume_a_lost_maker_reply(
    netted: tuple[RecordingClose, dict[str, float]], monkeypatch: pytest.MonkeyPatch, action: str, held: float,
) -> None:
    recorder, wallet = netted
    recorder.submission_error = TimeoutError("lost ALO reply")
    _kernel_close(_read_marker()[0], "signal")
    prior = _read_marker(age=True)[1]["pending_maker_close"]
    assert prior["phase"] == "maker"
    wallet["BTC"] = held
    repair = _record_repairs(monkeypatch)
    with pytest.raises(ValueError, match="unconfirmed|pending|reconcile"):
        netting.resolve_mismatch("BTC", action)
    repair.assert_not_called()
    _assert_held()
    assert _read_marker()[1]["pending_maker_close"] == prior


@pytest.mark.parametrize("action", ["close_books", "trade_to_books"])
@pytest.mark.parametrize("owner", ["lease", "ioc"])
def test_manual_repair_rechecks_ownership_after_venue_reads(
    netted: tuple[RecordingClose, dict[str, float]], monkeypatch: pytest.MonkeyPatch, action: str, owner: str,
) -> None:
    _, wallet = netted
    wallet["BTC"] = 0.0
    repair = _record_repairs(monkeypatch)

    def raced_mids(testnet: bool) -> dict[str, float]:
        if owner == "lease":
            assert netting._claim_close("M1") is None
        else:
            _reserve_ioc()
        return {"BTC": 100.0}

    monkeypatch.setattr(hl, "get_all_mids", raced_mids)
    with pytest.raises(ValueError, match="unconfirmed|pending|reconcile|changed"):
        netting.resolve_mismatch("BTC", action)
    repair.assert_not_called()
    _assert_held()
    if owner == "ioc":
        assert _read_marker()[1]["pending_maker_close"]["client_id"] == "new-owner"
    else:
        assert netting._claim_close("M1") is not None


@pytest.mark.parametrize("missing_stop", [False, True])
def test_manual_mark_rechecks_the_snapshot_inside_the_settlement_transaction(
    netted: tuple[RecordingClose, dict[str, float]], monkeypatch: pytest.MonkeyPatch, missing_stop: bool,
) -> None:
    _, wallet = netted
    wallet["BTC"] = 0.0
    if missing_stop:
        with get_db() as conn:
            conn.execute("INSERT INTO live_netting_stops(coin,oid,direction,size,price) VALUES('BTC','123','long',2,80)")
    batch = trade_state.trade_close_batch

    @contextmanager
    def late_claim() -> Iterator[trade_state.TradeCloseBatch]:
        _reserve_ioc()
        with batch() as transaction:
            yield transaction

    monkeypatch.setattr(trade_state, "trade_close_batch", late_claim)
    with pytest.raises(ValueError, match="unconfirmed|pending|reconcile|changed"):
        netting.resolve_mismatch("BTC", "close_books")
    _assert_held()
    assert _read_marker()[1]["pending_maker_close"]["client_id"] == "new-owner"
    if missing_stop:
        assert netting._tracked_stops()["BTC"]["oid"] == "123"


@pytest.mark.parametrize("action", ["close_books", "trade_to_books"])
def test_a_nested_receipt_alone_still_owns_the_lot_when_the_wallet_matches(
    netted: tuple[RecordingClose, dict[str, float]], monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    claim = _reserve_ioc()
    with get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=json_remove(signal_data, '$.pending_close_reconcile') WHERE id='M1'")
    repair = _record_repairs(monkeypatch)
    with pytest.raises(ValueError, match="unconfirmed|pending|reconcile"):
        netting.resolve_mismatch("BTC", action)
    repair.assert_not_called()
    _assert_held()
    assert _read_marker()[1]["pending_maker_close"] == claim


@pytest.mark.parametrize("action", ["close_books", "trade_to_books"])
def test_unreadable_close_state_cannot_authorize_a_manual_repair(
    netted: tuple[RecordingClose, dict[str, float]], monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    _, wallet = netted
    wallet["BTC"] = 0.0
    repair = _record_repairs(monkeypatch)
    with get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=? WHERE id='M1'", ('{"pending_maker_close":',))
    with pytest.raises(ValueError, match="unconfirmed"):
        netting.resolve_mismatch("BTC", action)
    repair.assert_not_called()
    with get_db() as conn:
        row = conn.execute("SELECT status, signal_data FROM trades WHERE id='M1'").fetchone()
        assert tuple(row) == ("OPEN", '{"pending_maker_close":')


def test_operator_mark_rolls_back_the_whole_book_before_releasing_risk(
    netted: tuple[RecordingClose, dict[str, float]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, wallet = netted
    wallet["BTC"] = 0.0
    netting._set_carry("BTC", 0.25)
    repair = _record_repairs(monkeypatch)
    with get_db() as conn:
        conn.execute("""INSERT INTO trades(id,strategy,strategy_id,asset,direction,size,entry_price,
                        fill_entry_price,status,execution_type,signal_data,opened_at)
                        VALUES('M2','S2','S2','BTC','long',1,90,90,'OPEN','live','{}','2024-01-01')""")
    original = trade_state.close_trade_record
    writes = []

    def conflict_on_second(trade_id: str, **kwargs: Any) -> dict | None:
        writes.append(trade_id)
        return original(trade_id, **kwargs) if len(writes) == 1 else None

    monkeypatch.setattr(trade_state, "close_trade_record", conflict_on_second)
    with pytest.raises(ValueError, match="changed"):
        netting.resolve_mismatch("BTC", "close_books")
    repair.assert_not_called()
    assert sorted(writes) == ["M1", "M2"]
    assert len(netting.open_rows("BTC")) == 2 and netting.carry("BTC") == 0.25
    _assert_held()


@pytest.mark.parametrize("held", [-1.0, 3.0])
def test_repair_stops_if_another_close_owns_the_row_after_a_reduction(
    netted: tuple[RecordingClose, dict[str, float]], monkeypatch: pytest.MonkeyPatch, held: float,
) -> None:
    recorder, wallet = netted
    wallet["BTC"] = held
    repair = _record_repairs(monkeypatch)

    def reduction(
        asset: str, size: float, side: str, *, testnet: bool, repair_check: Callable[[str, bool], None],
        idempotency_key: str,
    ) -> dict:
        assert asset == "BTC" and size == 1.0 and idempotency_key
        repair_check(recorder.routed, testnet)
        _reserve_ioc()
        return {"filled_size": size}

    monkeypatch.setattr(hl, "close_position", reduction)
    with pytest.raises(ValueError, match="unconfirmed|pending|reconcile|changed"):
        netting.resolve_mismatch("BTC", "trade_to_books")
    repair.assert_not_called()
    _assert_held()
    assert _read_marker()[1]["pending_maker_close"]["client_id"] == "new-owner"


@pytest.mark.parametrize("reason,source", [("kill_switch", None), (None, "kill_switch_close")])
def test_emergency_hold_without_a_maker_receipt_cannot_expire(
    netted: tuple[RecordingClose, dict[str, float]], reason: str | None, source: str | None,
) -> None:
    result = trade_state.mark_trade_pending_close_reconcile(
        "M1", close_reason=reason, close_price_source=source, requested_at="2024-01-01T00:00:00+00:00",
    )
    assert result and result["updated"]
    previous = _read_marker()[1]
    assert "pending_maker_close" not in previous and previous["pending_close_reconcile"]
    netting._clear_stale_pending_closes(netting.open_rows("BTC"))
    assert _read_marker()[1] == previous
