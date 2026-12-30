"""Lost acknowledgements, contradictory receipts, halts, and wallet changes at dispatch.

All exchange methods use the socket-blocked recording client from test_pool_owner.
"""

from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException
import pytest

from forven import live_netting as netting, scanner
from forven.api_domains import paper_control, trading
from forven.db import get_db, kv_set
from forven.exchange import hyperliquid as hl, risk
from forven.trade_state import mark_trade_pending_close_reconcile
from tests.test_order_reconciliation_guards import (
    RecordingClose,
    recording_close as recording_close,
    shared_wallet as shared_wallet,
    direct as direct,
    adjustment as adjustment,
    _strict_entry,
    _wallet_snapshot,
    _read_marker,
    _kernel_close,
    _fill,
    _terminal,
    _bind_wallet,
    _repair,
    RateLimited,
)

Adjustment = tuple[RecordingClose, dict[str, float]]


@pytest.mark.parametrize("mode", ["same", "reroute", "sync", "stale_size", "flat", "emergency"])
def test_legacy_partial_receipt_owns_the_residual_after_restart(
    direct: RecordingClose, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    """An old profile may have no strict entry, but its first receipt proves the exit route."""
    from forven.exchange.entry_guard import account_tag

    sent = _wallet_snapshot(direct, monkeypatch, size=1, price=90)
    _kernel_close(_read_marker()[0], "stop_loss")
    _read_marker(age=True)
    direct.status = _terminal("canceled", 1)
    direct.status["order"]["order"]["cloid"] = sent[0]
    assert scanner.sweep_pending_close_reconcile()["resolved_count"] == 1
    row, data = _read_marker()
    assert row["status"] == "OPEN" and row["size"] == 1
    assert data["last_maker_close"]["account"] == account_tag(direct.routed)
    if mode not in ("same", "stale_size"):
        direct.routed = "book-b"
    if mode in ("same", "reroute"):
        _kernel_close(row, "stop_loss")
        assert len(sent) == (2 if mode == "same" else 1)
    elif mode == "emergency":
        attempts: list[float] = []

        def flatten(asset: str, buy: bool, size: float, *args: Any, **kwargs: Any) -> dict:
            assert not buy and kwargs["reduce_only"]
            attempts.append(size)
            return _fill(size, coin=asset, side="A", reduceOnly=True)

        monkeypatch.setattr(hl, "get_all_mids", lambda testnet: {"BTC": 100})
        monkeypatch.setattr("forven.exchange.books.active_book_addresses", lambda: [])
        monkeypatch.setattr(direct, "order", flatten)
        result = risk.close_all_positions()
        assert attempts == [1] and any(r.get("close_pending") for r in result)
    else:
        if mode == "flat":
            monkeypatch.setattr(hl, "get_positions", lambda **kw: {"positions": []})
            monkeypatch.setattr(hl, "get_open_orders", lambda **kw: [])
            monkeypatch.setattr(hl, "get_user_fills", lambda *a, **kw: [])
        else:
            _wallet_snapshot(direct, monkeypatch, size=2, price=120)
        for _ in range(3):
            result = risk.reconcile_exchange_positions(testnet=False)
            assert not result.get("synced") and any(
                item["type"] == "lot_reconciliation_pending" for item in result["discrepancies"]
            )
    residual, updated = _read_marker()
    assert residual["status"] == "OPEN" and residual["size"] == 1
    assert updated["last_maker_close"] == data["last_maker_close"]
    assert updated["partial_closes"] == data["partial_closes"]


@pytest.mark.parametrize("reason", ["stop_loss", "signal", "recover"])
@pytest.mark.parametrize(
    "case", ["matching", "wrong_user", "wrong_price", "wrong_tif", "cross_limit"]
)
def test_direct_authority(
    direct: RecordingClose, monkeypatch: pytest.MonkeyPatch, reason: str, case: str
) -> None:
    _strict_entry(direct.routed)
    detail = {
        "matching": {},
        "wrong_user": {"user": "book-b"},
        "wrong_price": {"limitPx": "177"},
        "wrong_tif": {"tif": "Gtc"},
        "cross_limit": {"avgPx": "50"},
    }[case]
    attempts = []

    def submit(
        asset: str, buy: bool, size: float, limit: float, terms: dict, **kw: Any
    ) -> dict:
        attempts.append((size, limit, terms["limit"]["tif"]))
        if reason == "recover":
            direct.status = _terminal("filled", 0)
            direct.status["order"]["order"].update(cloid=str(kw["cloid"]), **detail)
            raise TimeoutError("reply lost")
        return _fill(
            size,
            coin=asset,
            side="A",
            reduceOnly=True,
            cloid=str(kw["cloid"]),
            **detail,
        )

    monkeypatch.setattr(direct, "order", submit)
    _kernel_close(_read_marker()[0], reason if reason != "recover" else "stop_loss")
    if reason == "recover":
        _read_marker(age=True)
        scanner.sweep_pending_close_reconcile()
    row, sd = _read_marker()
    expected = case == "matching"
    assert (row["status"] == "CLOSED") == expected, (
        attempts,
        row["status"],
        row["fill_exit_price"],
        direct.calls,
    )
    if not expected:
        assert sd.get("pending_maker_close")


@pytest.mark.parametrize("source", ["kernel", "force", "manual"])
def test_mainnet_entry_testnet_exit(
    direct: RecordingClose, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    _strict_entry(direct.routed)
    monkeypatch.setattr(hl, "resolve_configured_testnet", lambda *a, **kw: True)
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: True)
    monkeypatch.setattr(paper_control, "_live_testnet", lambda: True)
    monkeypatch.setattr(trading, "_resolve_exchange_testnet", lambda: True)
    monkeypatch.setattr(
        hl,
        "_exchange_for_trading",
        lambda testnet, **kw: (direct, direct, direct.routed),
    )
    attempts = []

    def submit(
        asset: str, buy: bool, size: float, limit: float, terms: dict, **kw: Any
    ) -> dict:
        attempts.append((asset, buy, size, limit))
        return _fill(size, coin=asset, side="A", reduceOnly=True)

    monkeypatch.setattr(direct, "order", submit)
    try:
        if source == "force":
            trading.force_close_trade("M1", SimpleNamespace(reason="test"))
        elif source == "manual":
            paper_control._live_close_trade(_read_marker()[0], close_reason="test")
        else:
            _kernel_close(_read_marker()[0], "stop_loss")
    except HTTPException as exc:
        assert exc.status_code in (409, 502)
    row, sd = _read_marker()
    assert not attempts and row["status"] == "OPEN", (
        attempts,
        row["status"],
        row["fill_exit_price"],
        direct.calls,
    )


@pytest.mark.parametrize("mode", ["increase", "reduce"])
def test_confirmed_refusals_release_the_unfilled_repair(
    adjustment: Adjustment, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    rec, snapshot = adjustment
    snapshot["BTC"] = 3 if mode == "increase" else 5
    attempts = []

    def deny(*args: Any, **kwargs: Any) -> dict:
        attempts.append(mode)
        raise RateLimited("HTTP 429")

    monkeypatch.setattr(rec, "order", deny)
    monkeypatch.setattr(rec, "bulk_orders", deny, raising=False)
    try:
        _repair()
    except (HTTPException, RateLimited):
        pass
    assert len(attempts) == 3
    assert not netting._carry_pending("BTC"), attempts


def test_mutated_reduce_retry(
    adjustment: Adjustment, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, snapshot = adjustment
    snapshot["BTC"] = 5
    attempts = []

    def deny(
        asset: str, buy: bool, size: float, price: float, terms: dict, **kwargs: Any
    ) -> dict:
        attempts.append(terms["limit"]["tif"])
        if len(attempts) == 1:
            terms["limit"]["tif"] = "Gtc"
            raise RateLimited("HTTP 429")
        snapshot["BTC"] -= size
        return _fill(size)

    monkeypatch.setattr(rec, "order", deny)
    try:
        _repair()
    except HTTPException:
        pass
    assert attempts == ["Ioc"], attempts


def test_halted_shared_reduction(
    adjustment: Adjustment, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, snapshot = adjustment
    with get_db() as conn:
        conn.execute("UPDATE trades SET direction='short',size=1 WHERE id='M2'")
    snapshot["BTC"] = 1
    kv_set("risk_state", {"kill_switch_active": True})
    attempts = []

    def submit(
        asset: str, buy: bool, size: float, price: float, terms: dict, **kwargs: Any
    ) -> dict:
        assert kwargs["reduce_only"]
        attempts.append(size)
        snapshot["BTC"] -= size
        return _fill(size)

    monkeypatch.setattr(rec, "order", submit)
    monkeypatch.setattr(
        rec, "bulk_orders", lambda *_: pytest.fail("unexpected increase"), raising=False
    )
    result = _kernel_close(_read_marker()[0], "stop_loss")
    assert attempts == [1], (attempts, result, snapshot, _read_marker()[1])
    assert _read_marker()[0]["size"] == 1


def test_repair_reduction_during_halt_retry(
    adjustment: Adjustment, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, snapshot = adjustment
    snapshot["BTC"] = 5
    attempts = []

    def submit(
        asset: str, buy: bool, size: float, price: float, terms: dict, **kwargs: Any
    ) -> dict:
        assert kwargs["reduce_only"]
        attempts.append(size)
        if len(attempts) == 1:
            kv_set("risk_state", {"kill_switch_active": True})
            raise RateLimited()
        snapshot["BTC"] -= size
        return _fill(size)

    monkeypatch.setattr(rec, "order", submit)
    _repair()
    assert attempts == [1, 1] and not netting._carry_pending("BTC")


_real_quantize = hl.quantize_size


@pytest.mark.parametrize("held", [3.0, 5.0, 3.90, 4.10, 3.80, 4.20, 3.88, 4.12])
def test_valid_adjustment_precision(
    adjustment: Adjustment, monkeypatch: pytest.MonkeyPatch, held: float
) -> None:
    rec, snapshot = adjustment
    snapshot["BTC"] = held
    attempts = []
    monkeypatch.setattr(hl, "quantize_size", _real_quantize)
    monkeypatch.setattr(hl, "_get_sz_decimals", lambda url: {"BTC": 5})

    def increase(orders: list[dict]) -> dict:
        q = orders[0]["sz"]
        attempts.append(q)
        snapshot["BTC"] += q
        return _fill(q)

    def reduce(
        asset: str, buy: bool, size: float, price: float, terms: dict, **kwargs: Any
    ) -> dict:
        attempts.append(-size)
        snapshot["BTC"] -= size
        return _fill(size)

    monkeypatch.setattr(rec, "bulk_orders", increase, raising=False)
    monkeypatch.setattr(rec, "order", reduce)
    try:
        result = _repair()
    except HTTPException as exc:
        result = exc.detail
    pending = netting._carry_pending("BTC")
    assert attempts == [round(4.0 - held, 5)] and not pending, (
        held,
        4.0 - held,
        attempts,
        pending,
        result,
    )


@pytest.mark.parametrize("stage", ["pending", "partial", "closed"])
def test_delayed_entry_after_claim(
    direct: RecordingClose, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    _strict_entry(direct.routed)

    def submit(*a: Any, **kw: Any) -> dict:
        if stage == "pending":
            raise TimeoutError("reply lost")
        return _fill(1 if stage == "partial" else 2)

    monkeypatch.setattr(direct, "order", submit)
    _kernel_close(_read_marker()[0], "stop_loss")
    before, signals = _read_marker()
    assert before["status"] == ("CLOSED" if stage == "closed" else "OPEN")
    assert before["size"] == (1 if stage == "partial" else 2)
    accept = scanner._persist_live_entry_fill(
        "M1",
        90 if stage == "partial" else 91,
        signal_price=90,
        exchange_order_id="831",
        filled_size=2,
        mark_price=90,
        attempts=1,
    )
    after, signals = _read_marker()
    assert (
        after["size"] == before["size"]
        and after["fill_entry_price"] == before["fill_entry_price"]
    ), (
        stage,
        accept,
        before["size"],
        after["size"],
        before["fill_entry_price"],
        after["fill_entry_price"],
    )


@pytest.mark.parametrize("held", [0.03, 2.03])
def test_legacy_became_shared_dust_wrong_account(
    adjustment: Adjustment, monkeypatch: pytest.MonkeyPatch, held: float
) -> None:
    rec, snapshot = adjustment
    _strict_entry(rec.routed)
    with get_db() as conn:
        conn.execute("UPDATE trades SET size=.03 WHERE id='M1'")
    snapshot["BTC"] = held
    rec.routed = "book-b"
    monkeypatch.setattr(
        rec, "order", lambda *a, **kw: pytest.fail("replacement wallet reached signer")
    )
    monkeypatch.setattr(
        rec,
        "bulk_orders",
        lambda *a, **kw: pytest.fail("replacement wallet reached signer"),
        raising=False,
    )
    monkeypatch.setattr(netting, "after_fill", lambda *a, **kw: None)
    _kernel_close(_read_marker()[0], "stop_loss")
    row, sd = _read_marker()
    assert row["status"] == "OPEN" and not netting.carry("BTC"), (
        held,
        row["status"],
        netting.carry("BTC"),
        sd.get("netting_account"),
    )


@pytest.mark.parametrize("case", ["same", "client", "units", "owner", "book"])
def test_commit_reloads_repair_claim(
    adjustment: Adjustment, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    rec, snapshot = adjustment
    snapshot["BTC"] = 3

    def submit(orders: list[dict]) -> dict:
        if case != "same":
            with get_db() as conn:
                update = {
                    "client": "client_id='other'",
                    "units": "order_units=-2",
                    "owner": "account='other'",
                    "book": "held_before=2",
                }[case]
                conn.execute(f"UPDATE live_netting_carry_pending SET {update}")
        snapshot["BTC"] = 4
        return _fill(1)

    monkeypatch.setattr(rec, "bulk_orders", submit, raising=False)
    try:
        result = _repair()
    except HTTPException as exc:
        result = exc.detail
    assert netting._carry_pending("BTC") == (case != "same"), (case, result)


def _prepare_emergency(
    snapshot: dict[str, float], monkeypatch: pytest.MonkeyPatch
) -> None:
    _bind_wallet()
    monkeypatch.setattr("forven.exchange.books.active_book_addresses", lambda: [])
    monkeypatch.setattr(
        netting, "exchange_positions", lambda testnet=None: dict(snapshot)
    )
    monkeypatch.setattr(
        hl,
        "get_positions",
        lambda **kw: {"positions": [{"coin": "BTC", "szi": str(snapshot["BTC"])}]},
    )
    monkeypatch.setattr(risk, "log_activity", lambda *a, **kw: None)
    monkeypatch.setattr(risk, "_KILL_SWITCH_CLOSE_INITIAL_BACKOFF_SECONDS", 0)


@pytest.mark.parametrize(
    "case",
    [
        "matched",
        "strategy",
        "sim",
        "moved_between_retries",
        "moved_after_snapshot",
        "lost",
        "moved_while_pricing",
        "moved_before_settlement",
    ],
)
def test_emergency_wallet_drift(
    adjustment: Adjustment, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    rec, snapshot = adjustment
    _prepare_emergency(snapshot, monkeypatch)
    attempts = []
    reads = []

    def positions(**kw: Any) -> dict:
        reads.append(rec.routed)
        if case == "moved_after_snapshot":
            rec.routed = "book-b"
        return {"positions": [{"coin": "BTC", "szi": str(snapshot["BTC"])}]}

    monkeypatch.setattr(hl, "get_positions", positions)

    def quote(testnet: bool) -> dict:
        if case == "moved_while_pricing":
            rec.routed = "book-b"
        return {"BTC": 100.0}

    monkeypatch.setattr(hl, "get_all_mids", quote)

    def flatten(
        asset: str, buy: bool, size: float, price: float, terms: dict, **kw: Any
    ) -> dict:
        attempts.append((rec.routed, size))
        if case == "moved_between_retries" and len(attempts) == 1:
            rec.routed = "book-b"
            raise TimeoutError("lost response")
        if case == "lost":
            raise TimeoutError("order submitted, reply lost")
        if case == "strategy":
            with get_db() as conn:
                conn.execute("UPDATE trades SET strategy_id='new' WHERE id='M2'")
        if case == "sim":
            with get_db() as conn:
                conn.execute("UPDATE trades SET execution_type='paper' WHERE id='M2'")
        snapshot["BTC"] -= size
        return _fill(size, coin=asset, side="A", reduceOnly=True)

    monkeypatch.setattr(rec, "order", flatten)
    if case == "moved_before_settlement":
        from forven import trade_state

        close_batch = trade_state.trade_close_batch

        def changed() -> Any:
            rec.routed = "book-b"
            return close_batch()

        monkeypatch.setattr(trade_state, "trade_close_batch", changed)
    result = risk.close_all_positions()
    with get_db() as conn:
        statuses = [
            tuple(row)
            for row in conn.execute("SELECT id,status FROM trades ORDER BY id")
        ]
    msg = (case, reads, attempts, statuses, [e.get("error") for e in result])
    assert reads == ["book-a"], msg
    assert attempts == (
        []
        if case in {"moved_after_snapshot", "moved_while_pricing"}
        else [("book-a", 4.0)]
    ), msg
    if case == "matched":
        assert statuses == [("M1", "CLOSED"), ("M2", "CLOSED")] and attempts == [
            ("book-a", 4.0)
        ], msg
    else:
        assert statuses == [("M1", "OPEN"), ("M2", "OPEN")] and any(
            e.get("close_pending") for e in result
        ), msg


@pytest.mark.parametrize("case", ["complete", "partial", "unresolved", "mismatched", "pending_entry"])
def test_emergency_accounts_for_every_unit_before_releasing_lots(
    adjustment: Adjustment, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    rec, snapshot = adjustment
    _prepare_emergency(snapshot, monkeypatch)
    snapshot["BTC"] = 4_000_000
    with get_db() as conn:
        conn.execute("UPDATE trades SET size=2000000")
        if case == "mismatched":
            conn.execute("UPDATE trades SET size=size-3 WHERE id='M1'")
        elif case == "pending_entry":
            conn.execute(
                """UPDATE trades SET signal_data=json_set(signal_data,
                       '$.entry_finalization_state','pending_reconciliation') WHERE id='M1'"""
            )
    attempts = []

    def flatten(asset: str, buy: bool, size: float, price: float, terms: dict, **kw: Any) -> dict:
        attempts.append(size)
        assert kw["reduce_only"] and not buy and asset == "BTC"
        if case == "unresolved" and len(attempts) == 2:
            raise TimeoutError("Residual not acknowledged")
        filled = size - 3 if case in ("partial", "unresolved") and len(attempts) == 1 else size
        snapshot["BTC"] -= filled
        return _fill(filled, oid=90 + len(attempts))

    monkeypatch.setattr(rec, "order", flatten)
    result = risk.close_all_positions()
    assert attempts == ([4_000_000, 3] if case in ("partial", "unresolved") else [4_000_000])
    assert snapshot["BTC"] == (3 if case == "unresolved" else 0)
    with get_db() as conn:
        statuses = [row[0] for row in conn.execute("SELECT status FROM trades ORDER BY id")]
    held = case in ("unresolved", "mismatched", "pending_entry")
    assert statuses == (["OPEN", "OPEN"] if held else ["CLOSED", "CLOSED"])
    assert any(item.get("close_pending") for item in result) is held


@pytest.mark.parametrize("case", ["matched", "changed", "claimed", "moved"])
def test_offset_emergency_drift(
    adjustment: Adjustment, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    rec, snapshot = adjustment
    _prepare_emergency(snapshot, monkeypatch)
    snapshot["BTC"] = 0
    with get_db() as conn:
        conn.execute("UPDATE trades SET direction='short' WHERE id='M2'")
    read_positions = netting.exchange_positions
    reads = []

    def race(*a: Any, **kw: Any) -> dict:
        reads.append(rec.routed)
        result = read_positions(*a, **kw)
        if case == "changed":
            with get_db() as conn:
                conn.execute("UPDATE trades SET size=3 WHERE id='M2'")
        if case == "claimed":
            mark_trade_pending_close_reconcile("M2", close_reason="manual")
        if case == "moved":
            rec.routed = "book-b"
        return result

    monkeypatch.setattr(netting, "exchange_positions", race)
    result = netting.close_offset_rows_after_flatten(prices={"BTC": 100})
    assert reads == ["book-a"]
    with get_db() as conn:
        statuses = [
            tuple(row)
            for row in conn.execute("SELECT id,status FROM trades ORDER BY id")
        ]
    if case == "matched":
        assert statuses == [("M1", "CLOSED"), ("M2", "CLOSED")], (
            case,
            result,
            statuses,
        )
    else:
        assert statuses == [("M1", "OPEN"), ("M2", "OPEN")], (case, result, statuses)


@pytest.mark.parametrize(
    "case",
    ["filled", "lost", "wrong_user", "new_owner", "new_opening", "network_changed"],
)
@pytest.mark.parametrize("testnet", [True, False], ids=["testnet", "mainnet"])
def test_exit_receipt_belongs_to_the_original_lot(
    direct: RecordingClose,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    testnet: bool,
) -> None:
    """A timeout, restart or stale callback cannot consume another version of this lot."""
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: testnet)
    monkeypatch.setattr(hl, "resolve_configured_testnet", lambda *a, **kw: testnet)
    monkeypatch.setattr(
        hl, "_exchange_for_trading", lambda *a, **kw: (direct, direct, direct.routed)
    )
    submitted: list[str] = []

    def submit(
        asset: str, buy: bool, size: float, price: float, terms: dict, **kwargs: Any
    ) -> dict:
        assert (
            not buy and kwargs["reduce_only"] is True and terms["limit"]["tif"] == "Ioc"
        )
        submitted.append(str(kwargs["cloid"]))
        claim = _read_marker()[1]["pending_maker_close"]
        assert claim["client_id"] == submitted[0]
        assert claim["network"] == ("testnet" if testnet else "mainnet")
        if case in {"new_owner", "new_opening"}:
            field = "strategy_id" if case == "new_owner" else "opened_at"
            with get_db() as conn:
                conn.execute(f"UPDATE trades SET {field}='changed' WHERE id='M1'")
        if case in {"lost", "network_changed"}:
            raise TimeoutError("order 429 missing acknowledgement")
        return _fill(
            size,
            user="other" if case == "wrong_user" else direct.routed,
            cloid=submitted[0],
        )

    monkeypatch.setattr(direct, "order", submit)
    _kernel_close(_read_marker()[0], "stop_loss")
    assert len(submitted) == 1
    if case != "filled":
        row, state = _read_marker(age=True)
        assert (
            row["status"] == "OPEN"
            and state["pending_maker_close"]["client_id"] == submitted[0]
        )
        _kernel_close(row, "stop_loss")
        direct.status = _terminal("filled", 0)
        direct.status["order"]["order"]["cloid"] = submitted[0]
        if case == "wrong_user":
            direct.status["order"]["order"]["user"] = "other"
        if case == "network_changed":
            monkeypatch.setattr(
                scanner, "_resolve_hyperliquid_testnet", lambda: not testnet
            )
            monkeypatch.setattr(
                hl, "resolve_configured_testnet", lambda *a, **kw: not testnet
            )
        scanner.sweep_pending_close_reconcile()
    row, state = _read_marker()
    assert len(submitted) == 1
    if case in {"filled", "lost"}:
        assert row["status"] == "CLOSED" and row["fill_exit_price"] == 101
        assert state["last_maker_close"]["client_id"] == submitted[0]
    else:
        assert (
            row["status"] == "OPEN"
            and state["pending_maker_close"]["client_id"] == submitted[0]
        )
        assert not [call for call in direct.calls if call[0] == "retire"]


@pytest.mark.parametrize("case", ["matching", "moved", "lost_ownership"])
def test_bot_releases_risk_and_protection_only_for_its_own_finalization(
    direct: RecordingClose,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    from forven.bot_factory.live_exec import close_live

    with get_db() as conn:
        conn.execute(
            "UPDATE trades SET strategy_id='bot:B', strategy='bot:B', source='bot:B' WHERE id='M1'"
        )
    submit = direct.order

    def signed(*args: Any, **kwargs: Any) -> dict:
        receipt = submit(*args, **kwargs)
        if case == "moved":
            direct.routed = "book-b"
        return receipt

    monkeypatch.setattr(direct, "order", signed)
    finalize = scanner._close_trade_db

    def closing(*args: Any, **kwargs: Any) -> bool:
        if case == "lost_ownership":
            mark_trade_pending_close_reconcile(
                "M1", close_reason="kill_switch", close_price_source="kill_switch_close"
            )
        return finalize(*args, **kwargs)

    monkeypatch.setattr(scanner, "_close_trade_db", closing)
    result = close_live(
        {"id": "B"},
        position={"trade_id": "M1", "current_price": 100},
        reason="stop_loss",
    )
    retired = [item for item in direct.calls if item[0] == "retire"]
    assert len(retired) == int(case == "matching")
    with get_db() as conn:
        reserved = conn.execute(
            "SELECT 1 FROM portfolio_positions WHERE trade_id='M1'"
        ).fetchone()
    if case == "lost_ownership":
        assert (
            reserved
            and result["state"] == "pending"
            and _read_marker()[0]["status"] == "OPEN"
        )
    else:
        assert (
            not reserved
            and result["state"] == "closed"
            and _read_marker()[0]["status"] == "CLOSED"
        )


@pytest.mark.parametrize("case", ["matching", "during_read", "during_retry"])
def test_cancel_keeps_the_receipt_wallet_through_lookup_and_retry(
    direct: RecordingClose,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    from forven.exchange.entry_guard import account_tag

    monkeypatch.setattr(
        scanner,
        "cancel_reduce_only_orders_for_asset",
        risk.cancel_reduce_only_orders_for_asset,
    )
    monkeypatch.setattr(hl, "_assert_execution_allowed", lambda *a, **kw: None)
    original = direct.routed

    def read(**kwargs: Any) -> list[dict]:
        assert kwargs["expected_wallet"] == (False, account_tag(original))
        if case == "during_read":
            direct.routed = "book-b"
        return [{"coin": "BTC", "oid": 832, "reduceOnly": True}]

    attempts: list[tuple[str, int]] = []

    def cancel(asset: str, oid: int) -> dict:
        attempts.append((direct.routed, oid))
        if case == "during_retry":
            direct.routed = "book-b"
            raise RateLimited()
        return {"status": "ok"}

    monkeypatch.setattr(hl, "get_open_orders", read)
    monkeypatch.setattr(direct, "cancel", cancel)
    _strict_entry(original)
    _kernel_close(_read_marker()[0], "stop_loss")
    assert _read_marker()[0]["status"] == "CLOSED"
    assert attempts == ([] if case == "during_read" else [(original, 832)])
