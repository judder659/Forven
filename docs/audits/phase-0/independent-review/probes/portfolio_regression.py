"""Verify paper evidence and incumbent scanner sizing with only a local recording SDK."""

import shutil
import socket
from datetime import datetime, timezone
from typing import Any, NoReturn
from unittest.mock import Mock

import pytest

from forven import policy, scanner
from forven.config import repo_results_dir
from forven.db import get_db, kv_get, kv_set
from forven.exchange import hyperliquid as hl
from forven.gauntlet.portfolio_fit import paper_comparison_current
from forven.portfolio import pool_access as access
from forven.strategies import registry
from forven.strategies.builtin.rsi_momentum import RSIMomentumStrategy
from forven.strategies.execution_contract import execution_binding
from forven.strategies.paper_reconcile import ReconcileAction
from tests.live_authorization import authorize_full_size
from tests.test_execution_hardening import setup_account
from tests.test_portfolio_fit_evidence import _admit, _comparison_workflow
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


def test_substitution_cannot_clear_enforced_paper_comparison() -> None:
    _comparison_workflow()
    _admit("C", asset="SOL")
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.avg_trade_pct',.003)")
    cfg = policy.load_pipeline_config()
    before = policy.paper_evidence_status("A", cfg)
    assert before.blocker and before.blocker[1] == "redundant_correlated_twin"
    root = repo_results_dir()
    shutil.copyfile(root / "approved-B_equity.json", root / "approved-C_equity.json")
    after = policy.paper_evidence_status("A", cfg)
    with get_db() as conn:
        current = paper_comparison_current(conn, "A", after.receipt)
    assert after.blocker and not current, (after.portfolio["verdict"], after.portfolio["max_peer_corr"], current)


def _retained(sid: str, asset: str, sign: int = 1) -> dict[str, Any]:
    """Synthetic retained cohort as in test_execution_hardening, with real execution bindings."""
    _admit(sid, asset=asset, sign=sign)
    authorize_full_size(sid)
    with get_db() as conn:
        conn.execute("UPDATE strategy_probation SET bypassed_json='[]' WHERE strategy_id=?", (sid,))
        row = dict(conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone())
        event = conn.execute(
            """INSERT INTO strategy_events(strategy_id,from_state,to_state,actor,created_at)
            VALUES(?,'paper','live_graduated','api',?)""", (sid, row["stage_changed_at"]),
        ).lastrowid
        contract, error = execution_binding(row, read_conn=conn)
        assert not error and contract
        grants = access.kv(conn, access.APPROVALS)
        grants[sid] = {
            "scope": access.account(conn), "version": access.version(row),
            "stage_at": row["stage_changed_at"], "contract": access.identity(contract),
            "event": event, "kind": "retained", "size_pct": 100, "proof": "test",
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
        conn.execute("UPDATE portfolio_positions SET asset=? WHERE trade_id='peer'", (asset,))
    state = kv_get("daemon_state")
    state["last_prices"][asset] = 100
    wallet = state["exchange_account"]
    wallet.update(totalNtlPos=100, totalMarginUsed=50)
    wallet["entry_wallets"]["main"].update(totalNtlPos=100, totalMarginUsed=50)
    kv_set("daemon_state", state)


@pytest.mark.usefixtures("liquid_market")
@pytest.mark.parametrize("case", [
    "empty", "same", "opposite", "wrong_curve", "wrong_asset", "wrong_result",
    "lower_share_during_quote", "new_fill_during_quote", "lost_curve_during_quote", "unowned", "rate_limited",
])
def test_final_sdk_size(venue: Mock, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    setup_account()
    contract = _retained("S1", "BTC")
    root = repo_results_dir()
    if case not in {"empty", "lower_share_during_quote", "new_fill_during_quote"}:
        _retained("S2", "ETH", sign=1 if case in {"same", "wrong_curve"} else -1)
        _peer("SOL" if case == "wrong_asset" else "ETH",
              "earlier-S2" if case == "wrong_result" else "approved-S2")
        if case == "unowned":
            state = kv_get("daemon_state")
            wallet = state["exchange_account"]
            wallet.update(totalNtlPos=200, totalMarginUsed=100)
            wallet["entry_wallets"]["main"].update(totalNtlPos=200, totalMarginUsed=100)
            state["last_prices"]["SOL"] = 100
            state["exchange_positions"] = {
                asset + ":long": {"asset": asset, "direction": "long", "entry_price": 100.,
                                   "mark_price": 100., "size": 1., "unrealized_pnl": 0}
                for asset in ("SOL","ETH")
            }
            kv_set("daemon_state", state)
        if case == "wrong_curve":
            _admit("unrelated", asset="SOL", sign=-1)
            shutil.copyfile(root / "approved-unrelated_equity.json", root / "approved-S2_equity.json")

    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: False)
    monkeypatch.setattr("forven.market_data.fetch_hyperliquid_funding_rate", lambda asset: 0)
    monkeypatch.setattr(scanner, "_notify_live_open_blocked", lambda *args, **kwargs: None)
    venue.update_leverage.return_value = {"status": "ok"}
    if case == "same":
        venue.bulk_orders.return_value["response"]["data"]["statuses"][0]["filled"]["totalSz"] = "0.666"
    if case == "rate_limited":
        class Limited(RuntimeError):
            status_code = 429

        def rate_limit(*args: object, **kwargs: object) -> dict[str, Any]:
            if venue.bulk_orders.call_count == 1:
                kv_set("forven:settings", {"live_allocator": "pool", "live_pool_sizing_share_pct": 10})
                raise Limited()
            return venue.bulk_orders.return_value

        monkeypatch.setattr(hl, "_HL_RATELIMIT_BASE_BACKOFF_SECONDS", 0)
        venue.bulk_orders.side_effect = rate_limit
    observations: list[str] = []

    def quote(testnet: bool) -> dict[str, float]:
        assert not testnet and venue.update_leverage.called
        if not observations:
            if case == "lower_share_during_quote":
                kv_set("forven:settings", {"live_allocator": "pool", "live_pool_sizing_share_pct": 10})
            elif case == "new_fill_during_quote":
                _peer()
            elif case == "lost_curve_during_quote":
                (root / "approved-S2_equity.json").unlink()
        observations.append(case)
        return {"BTC": 100.0}

    monkeypatch.setattr(hl, "get_all_mids", quote)
    action = ReconcileAction("open", "long", datetime.now(timezone.utc).isoformat(), position={
        "entry_price": 100.0, "size_fraction": .02, "stop_price": 97.0, "entry_bar": 10,
    })
    result = scanner._kernel_open_live_trade("S1", {
        "asset": "BTC", "params": {}, "timeframe": "1d", "execution_contract": contract,
    }, action, sizing_equity=2000, leverage=2.)
    sizes = [call.args[0][0]["sz"] for call in venue.bulk_orders.call_args_list]
    # Neutral = $10k x 20% share x 2% allocation x 2 leverage / $100 = 0.8 units.
    if case in {"empty", "same", "opposite"}:
        assert sizes == ([.666] if case == "same" else [1.0]), result
    elif case == "rate_limited":
        assert sizes == [1.0], (sizes, result)
    elif case.endswith("_during_quote"):
        assert observations == [case], result
        assert not sizes, (sizes, result)
    else:
        assert not sizes or max(sizes) <= .8, (sizes, result)
