"""Historical sizing, strict preflights and separate account/attribution checks."""

from __future__ import annotations

import ast
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from forven import scanner
from forven.db import get_db
from forven.portfolio import guards
from forven.portfolio.accounting import (
    Balance,
    CashEvent,
    audit_closes,
    reconcile,
    sizing_impact,
)
from forven.strategies.paper_reconcile import ReconcileAction
from tests.test_live_attribution import NOW, _insert_strategy, _insert_trade
from tests.test_sizing_handoff import _live_capture


def test_wallet_marks_fills_carry_and_flows_are_independent() -> None:
    first = Balance("fake", "A", 1000, D("500"), D(2), D(0), True)
    other = replace(first, wallet="B")
    end = replace(first, at_ms=2000, equity=D("535"), unrealized=D(3), carry=D(1))
    second = replace(other, at_ms=2000, equity=D("509"))
    fill = CashEvent("fake", "A", 1000, "fill", "realized", D("4"))
    transfer = replace(fill, kind="transfer", amount=D("-9"), transfer_id="internal")
    events = [
        fill,
        fill,
        transfer,
        replace(transfer, wallet="B", amount=D(9)),
        replace(fill, kind="fees", amount=D("-1.5")),
        replace(fill, kind="rebates", amount=D(".5")),
        replace(fill, kind="funding", amount=D("-1")),
        replace(fill, kind="external", amount=D(40)),
    ]

    def report(rows: list[CashEvent], *, complete: bool = True) -> dict:
        return reconcile(
            [first, other],
            [end, second],
            rows,
            precision=D(".01"),
            history_complete=complete,
        )

    result = report(events)
    assert result["events"] == 7 and result["reconciled"]
    assert result["wallet_net_usd"] == result["explained_usd"] == "4"
    assert report(events, complete=False)["residual_usd"] is None
    assert not report(events[:-1])["reconciled"]
    assert report(events[:3])["reasons"] == ["transfer_unmatched"]
    with pytest.raises(ValueError, match="conflicting_event"):
        report([*events, replace(fill, amount=D(5))])
    for bad in (
        replace(fill, at_ms=2000),
        replace(fill, network="other"),
        replace(fill, wallet="C"),
    ):
        with pytest.raises(ValueError, match="event_scope"):
            report([bad])


def test_read_only_audit_keeps_missing_costs_and_inactive_strategies(
    forven_db: object,
) -> None:
    with get_db() as conn:
        _insert_strategy(conn, "S1", stage="paper")
        _insert_trade(
            conn,
            "A",
            "S1",
            extra_signal_data={"probation": {"size_pct": 25}, "sizing_stop_price": 990},
        )
        _insert_trade(
            conn,
            "B",
            "S1",
            extra_signal_data={"netting_account": "opaque", "netting": True},
        )
        _insert_trade(conn, "C", "S1", closed_at=NOW.isoformat())
        _insert_trade(conn, "D", "S1", execution_type="paper")
        original = conn.total_changes
        result = audit_closes(conn, NOW - timedelta(days=2), NOW)
        assert conn.total_changes == original
        assert result["closes"] == result["positive"] == 2
        assert result["verified"] == 0 and result["verified_usd"] is None
        assert result["unknown"] == result["modeled"] == 1
        assert result["risk_usd"] is None and result["missing_risk"] == 1
        assert result["desk_usd"] == "20"
        assert not result["attribution_complete"]
        assert {t["stage"] for t in result["trades"]} == {"unknown", "probation"}
        assert {t["reason"] for t in result["trades"]} == {None, "receipt_missing"}
        assert "opaque" not in str(result)


def test_sanitized_historical_increase_is_counted_once() -> None:
    row = {
        "size": 0.02,
        "fill_entry_price": 693,
        "signal_data": {
            "sizing_stop_price": 640,
            "sizing_reference_price": 693,
            "sizing_submitted_units": 0.02,
            "probation": {"probation_units": 0.00245, "size_pct": 25},
        },
    }
    result = sizing_impact([row, {}, {**row, "size": 0.01}])
    assert result == {
        "comparable": 1,
        "missing": 2,
        "increased": 1,
        "above_full": 1,
        "below_minimum": 1,
        "requested_mean_usd": "0.12985",
        "filled_mean_usd": "1.06",
    }


@pytest.mark.parametrize("fraction,reason", [(0.03999, "below_minimum"), (0.04, None)])
def test_real_scanner_skips_under_minimum_before_register(
    forven_db: object,
    monkeypatch: pytest.MonkeyPatch,
    fraction: float,
    reason: str | None,
) -> None:
    calls = _live_capture(monkeypatch, equity=1000)
    monkeypatch.setattr(
        "forven.probation.entry_permission", lambda sid: (None, 0.25, {"size_pct": 25})
    )
    action = ReconcileAction(
        "open",
        "long",
        "t",
        position={"entry_price": 100.0, "size_fraction": fraction, "stop_price": 99.0},
    )
    message = scanner._kernel_open_live_trade(
        "SIZE", {"asset": "ETH"}, action, sizing_equity=1000, leverage=1
    )
    if reason:
        assert reason in message and not calls
        with get_db() as conn:
            assert not conn.execute("SELECT 1 FROM trades").fetchall()
    else:
        assert calls[0]["size"] == 0.1


def test_empty_and_failed_reads_diverge(
    forven_db: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forven.db import get_db_best_effort

    assert guards.entry_hold(get_db_best_effort) is None
    assert guards.row_hold([{}]) == "book_incomplete"
    row = dict(
        id="T1", direction="short", asset="ETH", strategy_id="S1", size=1, entry_price=1
    )
    assert guards.row_hold([row]) == "protection_unknown"
    assert (
        guards.row_hold([row | {"signal_data": {"pending_close_reconcile": True}}])
        == "reconciliation_pending"
    )

    def fail(*args: object) -> None:
        raise OSError("disk failure")

    monkeypatch.setattr(guards, "open_rows", fail)
    assert guards.entry_hold(get_db_best_effort) == "book_unavailable"
    from tests.test_live_risk_clamp import _call_open

    with pytest.raises(scanner.LiveOpenRefused, match="book_unavailable"):
        _call_open(monkeypatch, size=1)


def test_entry_and_exception_inventory() -> None:
    """Classify direct order writers. New call sites need a dispatch or maintenance test."""
    root = Path(__file__).resolve().parents[1] / "forven"
    actual: set[str] = set()
    for path in root.rglob("*.py"):
        if {"custom", "imported"} & set(path.parts):
            continue
        source = path.read_text(encoding="utf-8")
        if (
            "market_order" not in source
            and "_execute_direct" not in source
            and "_maintenance_order" not in source
        ):
            continue
        tree = ast.parse(source)
        owners = {
            child: node
            for node in ast.walk(tree)
            for child in ast.iter_child_nodes(node)
        }
        for call in (
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.Name, ast.Attribute))
        ):
            name = getattr(call, "attr", getattr(call, "id", ""))
            if name not in {
                "_execute_direct",
                "market_order",
                "_market_order",
                "_maintenance_order",
            }:
                continue
            owner = owners[call]
            while not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                owner = owners[owner]
            actual.add(f"{path.relative_to(root).as_posix()}:{owner.name}")
    assert actual == {
        "scanner.py:_execute_direct",
        "scanner.py:execute_trade_intent",
        "scanner.py:_open_via_execution",
        "scanner.py:_kernel_open_live_trade",
        "scanner.py:_kernel_close_live_trade",
        "scanner.py:_close_via_execution",
        "api_domains/paper_control.py:_live_open",
        "bot_factory/live_exec.py:open_live",
        "bot_factory/live_exec.py:close_live",
        "live_netting.py:market_order",
        "live_netting.py:_close_locked",
        "live_netting.py:_carry_close",
        "live_netting.py:_settle_carry",
        "live_netting.py:_repair_leg",
        "live_netting.py:_maintenance_order",
        "propr_mirror.py:_mirror_open",
        "trading_smoke.py:market_order",
        "trading_smoke.py:_run_active_order_smoke",
        "testnet_harness.py:leg_open",
    }
