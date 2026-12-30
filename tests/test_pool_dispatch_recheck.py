"""Verify paper evidence and incumbent scanner sizing with only a local recording SDK."""

import json
import shutil
import socket
from datetime import datetime, timezone
from typing import Any, NoReturn
from unittest.mock import Mock

import pytest

from forven import scanner
from forven.config import repo_results_dir
from forven.db import get_db, kv_get, kv_set
from forven.exchange import hyperliquid as hl
from forven.portfolio import pool_access as access
from forven.strategies import registry
from forven.strategies.builtin.rsi_momentum import RSIMomentumStrategy
from forven.strategies.execution_contract import execution_binding
from forven.strategies.paper_reconcile import ReconcileAction
from tests.live_authorization import authorize_full_size
from tests.test_execution_hardening import setup_account
from tests.test_portfolio_fit_evidence import _admit
from tests.test_portfolio_order_bounds import venue as venue
from tests.test_scanner_pool_sizing import _add_peer


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch, forven_db: object) -> None:
    def deny(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("Unexpected network call")

    for attr in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, attr, deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    registry.discover(include_custom=False)
    monkeypatch.setitem(registry._TYPE_MAP, "rsi_momentum", RSIMomentumStrategy)


def _retained(sid: str, asset: str, sign: int = 1) -> dict[str, Any]:
    """Synthetic retained cohort as in test_execution_hardening, with real execution bindings."""
    _admit(sid, asset=asset, sign=sign)
    authorize_full_size(sid)
    with get_db() as conn:
        conn.execute(
            "UPDATE strategy_probation SET bypassed_json='[]' WHERE strategy_id=?",
            (sid,),
        )
        row = dict(
            conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone()
        )
        event = conn.execute(
            """INSERT INTO strategy_events(strategy_id,from_state,to_state,actor,created_at)
            VALUES(?,'paper','live_graduated','api',?)""",
            (sid, row["stage_changed_at"]),
        ).lastrowid
        contract, error = execution_binding(row, read_conn=conn)
        assert not error and contract
        grants = access.kv(conn, access.APPROVALS)
        grants[sid] = {
            "scope": access.account(conn),
            "version": access.version(row),
            "stage_at": row["stage_changed_at"],
            "contract": access.identity(contract),
            "event": event,
            "kind": "retained",
            "size_pct": 100,
            "proof": "test",
        }
        access.write(conn, access.APPROVALS, grants)
        assert access.permission(conn, sid) == (None, 1.0, None)
        return contract


def _peer(asset: str = "ETH", result: str = "approved-S2") -> None:
    _add_peer("S2")
    with get_db() as conn:
        conn.execute(
            """UPDATE trades SET asset=?, leverage=2, signal_data=json_set(signal_data,
               '$.validation_result_id',?,'$.validation_timeframe','1d') WHERE id='peer'""",
            (asset, result),
        )
        conn.execute(
            "UPDATE portfolio_positions SET asset=? WHERE trade_id='peer'", (asset,)
        )
    state = kv_get("daemon_state")
    state["last_prices"][asset] = 100
    wallet = state["exchange_account"]
    wallet.update(totalNtlPos=100, totalMarginUsed=50)
    wallet["entry_wallets"]["main"].update(totalNtlPos=100, totalMarginUsed=50)
    kv_set("daemon_state", state)


def test_checked_positions_distinguishes_verified_value_and_route() -> None:
    from forven.portfolio.confirmation import scope_id
    from forven.shared_pool import checked_positions

    account = {"network": "testnet", "account_scope": "fixture", "totalNtlPos": 100}
    state: dict[str, Any] = {"exchange_account": account}
    position = {
        "asset": "ETH", "direction": "long", "size": 1, "entry_price": 91, "mark_price": 100,
    }
    row = {**position, "book": "main", "fill_entry_price": 91, "signal_data": "{}"}
    amounts = {"ETH:long": "1"}
    assert checked_positions(state, [row], netted=False) == (amounts, False)
    state["exchange_positions"] = {"ETH:long": position}
    assert checked_positions(state, [row], netted=False) == (amounts, True)
    position["mark_price"] = 90
    assert checked_positions(state, [row], netted=False) == (amounts, False)
    position["mark_price"] = 100
    for changed in (
        {"portfolio_network": "mainnet"},
        {"pool_open_corr_sizing": {"wallet": "someone-else"}},
        {"pool_open_corr_sizing": {"book": "other"}},
    ):
        with pytest.raises(ValueError, match="peer_wallet_changed"):
            checked_positions(state, [{**row, "signal_data": json.dumps(changed)}], netted=False)
    account["network"] = "mainnet"
    signed = {**row, "claimed_units": 1, "authorized_scope": scope_id("fixture"), "shared_order": 0}
    assert checked_positions(state, [signed], netted=False) == (amounts, True)
    with pytest.raises(ValueError, match="peer_wallet_changed"):
        checked_positions(state, [signed], netted=True)
    for scope in ("another", "", None):
        account["account_scope"] = scope
        with pytest.raises(ValueError, match="peer_wallet_changed"):
            checked_positions(state, [signed], netted=False)


@pytest.mark.usefixtures("liquid_market")
@pytest.mark.parametrize(
    "case",
    [
        "empty",
        "same",
        "opposite",
        "wrong_curve",
        "wrong_asset",
        "wrong_result",
        "lower_share_during_quote",
        "new_fill_during_quote",
        "lost_curve_during_quote",
        "unowned",
        "rate_limited",
        "same_after_429",
        "extra_position_during_quote",
        "unmatched_notional",
        "changed_at_signer",
    ],
)
def test_final_sdk_size(
    venue: Mock, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    setup_account()
    contract = _retained("S1", "BTC")
    root = repo_results_dir()
    if case not in {"empty", "lower_share_during_quote", "new_fill_during_quote"}:
        _retained("S2", "ETH", sign=1 if case in {"same", "wrong_curve"} else -1)
        _peer(
            "SOL" if case == "wrong_asset" else "ETH",
            "earlier-S2" if case == "wrong_result" else "approved-S2",
        )
        if case == "unowned":
            state = kv_get("daemon_state")
            wallet = state["exchange_account"]
            wallet.update(totalNtlPos=200, totalMarginUsed=100)
            wallet["entry_wallets"]["main"].update(totalNtlPos=200, totalMarginUsed=100)
            state["last_prices"]["SOL"] = 100
            state["exchange_positions"] = {
                asset + ":long": {
                    "asset": asset,
                    "direction": "long",
                    "entry_price": 100.0,
                    "mark_price": 100.0,
                    "size": 1.0,
                    "unrealized_pnl": 0,
                }
                for asset in ("SOL", "ETH")
            }
            kv_set("daemon_state", state)
        if case == "unmatched_notional":
            state = kv_get("daemon_state")
            state["exchange_account"]["totalNtlPos"] = 200
            state["exchange_account"]["entry_wallets"]["main"]["totalNtlPos"] = 200
            kv_set("daemon_state", state)
        if case == "wrong_curve":
            _admit("unrelated", asset="SOL", sign=-1)
            shutil.copyfile(
                root / "approved-unrelated_equity.json",
                root / "approved-S2_equity.json",
            )

    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: False)
    monkeypatch.setattr(
        "forven.market_data.fetch_hyperliquid_funding_rate", lambda asset: 0
    )
    monkeypatch.setattr(
        scanner, "_notify_live_open_blocked", lambda *args, **kwargs: None
    )
    venue.update_leverage.return_value = {"status": "ok"}
    if case == "same":
        venue.bulk_orders.return_value["response"]["data"]["statuses"][0]["filled"][
            "totalSz"
        ] = "0.666"
    if case in {"rate_limited", "same_after_429"}:

        class Limited(RuntimeError):
            status_code = 429

        def rate_limit(*args: object, **kwargs: object) -> dict[str, Any]:
            if venue.bulk_orders.call_count == 1:
                if case == "rate_limited":
                    kv_set(
                        "forven:settings",
                        {"live_allocator": "pool", "live_pool_sizing_share_pct": 10},
                    )
                raise Limited()
            return venue.bulk_orders.return_value

        monkeypatch.setattr(hl, "_HL_RATELIMIT_BASE_BACKOFF_SECONDS", 0)
        venue.bulk_orders.side_effect = rate_limit
    observations: list[str] = []

    def quote(testnet: bool) -> dict[str, float]:
        assert not testnet and venue.update_leverage.called
        if not observations:
            if case == "lower_share_during_quote":
                kv_set(
                    "forven:settings",
                    {"live_allocator": "pool", "live_pool_sizing_share_pct": 10},
                )
            elif case == "new_fill_during_quote":
                _peer()
            elif case == "extra_position_during_quote":
                state = kv_get("daemon_state")
                state["exchange_positions"] = {
                    f"{asset}:long": {"asset": asset, "direction": "long", "size": 1}
                    for asset in ("ETH", "SOL")
                }
                kv_set("daemon_state", state)
            elif case == "changed_at_signer":

                def change_limits() -> None:
                    kv_set(
                        "forven:settings",
                        {"live_allocator": "pool", "live_pool_sizing_share_pct": 10},
                    )

                monkeypatch.setattr(hl, "_install_monotonic_nonce", change_limits)
            elif case == "lost_curve_during_quote":
                (root / "approved-S2_equity.json").unlink()
        observations.append(case)
        return {"BTC": 100.0}

    monkeypatch.setattr(hl, "get_all_mids", quote)
    action = ReconcileAction(
        "open",
        "long",
        datetime.now(timezone.utc).isoformat(),
        position={
            "entry_price": 100.0,
            "size_fraction": 0.02,
            "stop_price": 97.0,
            "entry_bar": 10,
        },
    )
    result = scanner._kernel_open_live_trade(
        "S1",
        {
            "asset": "BTC",
            "params": {},
            "timeframe": "1d",
            "execution_contract": contract,
        },
        action,
        sizing_equity=2000,
        leverage=2.0,
    )
    sizes = [call.args[0][0]["sz"] for call in venue.bulk_orders.call_args_list]
    # Neutral = $10k x 20% share x 2% allocation x 2 leverage / $100 = 0.8 units.
    if case in {"empty", "same", "opposite"}:
        assert sizes == ([0.666] if case == "same" else [1.0]), result
    elif case == "rate_limited":
        assert sizes == [1.0], (sizes, result)
    elif case == "same_after_429":
        assert sizes == [1.0, 1.0] and "FAILED" not in result, (sizes, result)
    elif case.endswith("_during_quote") or case == "changed_at_signer":
        assert observations == [case], result
        assert not sizes, (sizes, result)
    else:
        assert not sizes or max(sizes) <= 0.8, (sizes, result)


@pytest.mark.usefixtures("liquid_market")
@pytest.mark.parametrize(
    "case",
    [
        "matching",
        "matching_empty",
        "own_wrong_asset",
        "own_wrong_result",
        "own_wrong_frame",
        "own_wrong_curve",
        "wrong_price",
        "leftover_notional",
        "partial_history",
        "reserve_orphan",
        "peer_wrong_account",
        "peer_wrong_price",
        "peer_wrong_reservation_price",
        "peer_wrong_reservation_risk",
        "intent_reservation_risk",
        "intent_reservation_missing",
        "intent_timeframe",
        "intent_price",
        "intent_curve_lost",
        "unproven_risk",
        "rejected_429",
        "peer_replaced_quote",
        "reservation_change_quote",
        "wallet_change_quote",
        "account_lost_quote",
    ],
)
def test_sizing_uses_matching_evidence_and_priced_inventory(
    venue: Mock, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    setup_account()
    contract = _retained("S1", "SOL" if case == "own_wrong_asset" else "BTC")
    if case == "own_wrong_result":
        contract = {**contract, "result_id": "unrelated-prior"}
    if case == "own_wrong_frame":
        contract = {**contract, "timeframe": "1h"}
    if case == "own_wrong_curve":
        (repo_results_dir() / "approved-S1_equity.json").write_text("[]")
    if case not in {"matching_empty", "own_wrong_curve"}:
        _retained("S2", "ETH", sign=1 if case == "partial_history" else -1)
        _peer()
        state = kv_get("daemon_state")
        state["exchange_positions"] = {
            "ETH:long": {
                "asset": "ETH",
                "direction": "long",
                "size": 1.0,
                "entry_price": 100.0,
                "mark_price": 100.0,
                "unrealized_pnl": 0,
            }
        }
        if case in {"leftover_notional", "partial_history"}:
            state["exchange_account"].update(totalNtlPos=200, totalMarginUsed=100)
            state["exchange_account"]["entry_wallets"]["main"].update(
                totalNtlPos=200, totalMarginUsed=100
            )
        if case == "partial_history":
            _add_peer("S3", "other")
            with get_db() as conn:
                conn.execute(
                    "UPDATE trades SET asset='SOL',leverage=2 WHERE id='other'"
                )
                conn.execute(
                    "UPDATE portfolio_positions SET asset='SOL' WHERE trade_id='other'"
                )
            state["last_prices"]["SOL"] = 100
            state["exchange_positions"]["SOL:long"] = {
                **state["exchange_positions"]["ETH:long"],
                "asset": "SOL",
            }
        if case == "wrong_price":
            state["exchange_positions"]["ETH:long"]["entry_price"] = 10.0
        if case == "peer_wrong_price":
            state["exchange_positions"]["ETH:long"]["mark_price"] = 10.0
        if case == "peer_wrong_account":
            with get_db() as conn:
                conn.execute(
                    "UPDATE trades SET signal_data=json_set(signal_data,'$.netting_account','other') WHERE id='peer'"
                )
        if case == "peer_wrong_reservation_price":
            with get_db() as conn:
                conn.execute(
                    "UPDATE portfolio_positions SET entry_price=250 WHERE trade_id='peer'"
                )
        if case == "peer_wrong_reservation_risk":
            with get_db() as conn:
                conn.execute(
                    "UPDATE portfolio_positions SET risk_pct=0.001 WHERE trade_id='peer'"
                )
        if case == "unproven_risk":
            with get_db() as conn:
                conn.execute("UPDATE trades SET risk_pct=NULL WHERE id='peer'")
        if case == "reserve_orphan":
            with get_db() as conn:
                conn.execute("DELETE FROM portfolio_positions WHERE trade_id='peer'")
        kv_set("daemon_state", state)
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: False)
    monkeypatch.setattr(
        "forven.market_data.fetch_hyperliquid_funding_rate", lambda asset: 0
    )
    monkeypatch.setattr(scanner, "_notify_live_open_blocked", lambda *a, **kw: None)
    venue.update_leverage.return_value = {"status": "ok"}
    if case == "rejected_429":

        class Denied(RuntimeError):
            status_code = 429

        monkeypatch.setattr(hl, "_HL_RATELIMIT_BASE_BACKOFF_SECONDS", 0)
        venue.bulk_orders.side_effect = Denied("HTTP 429")
    if case == "partial_history":
        venue.bulk_orders.return_value["response"]["data"]["statuses"][0]["filled"][
            "totalSz"
        ] = "0.666"

    def quote(testnet: bool) -> dict[str, float]:
        if case == "intent_curve_lost":
            (repo_results_dir() / "approved-S1_equity.json").unlink()
        if case in {
            "intent_reservation_risk",
            "intent_reservation_missing",
            "intent_timeframe",
            "intent_price",
        }:
            statement = {
                "intent_reservation_risk": "UPDATE portfolio_positions SET risk_pct=.2 WHERE strategy_id='S1'",
                "intent_reservation_missing": "DELETE FROM portfolio_positions WHERE strategy_id='S1'",
                "intent_timeframe": "UPDATE trades SET timeframe='15m' WHERE strategy_id='S1'",
                "intent_price": "UPDATE portfolio_positions SET entry_price=10 WHERE strategy_id='S1'",
            }[case]
            with get_db() as conn:
                assert conn.execute(statement).rowcount == 1
        if case == "peer_replaced_quote":
            with get_db() as conn:
                conn.execute(
                    "UPDATE trades SET signal_data=json_set(signal_data,'$.validation_result_id','different') WHERE id='peer'"
                )
        if case == "reservation_change_quote":
            with get_db() as conn:
                conn.execute(
                    "UPDATE portfolio_positions SET risk_pct=.2 WHERE trade_id='peer'"
                )
        if case == "wallet_change_quote":
            monkeypatch.setattr(hl, "_configured_main_wallet", lambda: "book-b")
        if case == "account_lost_quote":
            s = kv_get("daemon_state")
            s["exchange_account"]["account_scope"] = "wrong"
            kv_set("daemon_state", s)
        return {"BTC": 100.0}

    monkeypatch.setattr(hl, "get_all_mids", quote)
    action = ReconcileAction(
        "open",
        "long",
        datetime.now(timezone.utc).isoformat(),
        position={
            "entry_price": 100.0,
            "size_fraction": 0.02,
            "stop_price": 97.0,
            "entry_bar": 10,
        },
    )
    result = scanner._kernel_open_live_trade(
        "S1",
        {
            "asset": "BTC",
            "params": {},
            "timeframe": "1d",
            "execution_contract": contract,
        },
        action,
        sizing_equity=2000,
        leverage=2.0,
    )
    sizes = [call.args[0][0]["sz"] for call in venue.bulk_orders.call_args_list]
    with get_db() as conn:
        lot = conn.execute(
            "SELECT status,signal_data FROM trades WHERE strategy_id='S1'"
        ).fetchone()
    summary = (
        {}
        if not lot
        else {
            "status": lot["status"],
            "pending": json.loads(lot["signal_data"]).get("pending_open_reconcile"),
            "validation": json.loads(lot["signal_data"]).get("validation_result_id"),
        }
    )
    if case.startswith("matching"):
        assert sizes == [1.0], (sizes, result, summary)
    elif case == "partial_history":
        assert sizes == [0.666], (sizes, result, summary)
    elif case == "rejected_429":
        assert sizes == [1.0, 1.0, 1.0] and summary["status"] != "OPEN", (
            sizes,
            result,
            summary,
        )
    elif case.startswith("intent_") or case.endswith("_quote"):
        assert venue.update_leverage.called and not sizes, (case, result, summary)
    else:
        assert not sizes or max(sizes) <= 0.8, (sizes, result, summary)
