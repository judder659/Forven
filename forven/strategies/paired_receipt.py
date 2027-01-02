"""Reconcile a declared Rule Engine comparison with its original bars and actual fills.

Both partitions start with fresh capital. Reconstruct eligible entries from
the frozen input, but never run another backtest or fabricate a missing fill.
"""

from __future__ import annotations

import math
from collections.abc import Callable

import numpy as np
import pandas as pd

from forven.strategies import sizing
from forven.strategies.funding import funding_intervals

EntryDecisions = Callable[[pd.DataFrame, dict], dict[str, pd.Series]]

# The scheduled and directed declarations must invalidate the same scoring changes.
RECEIPT_SOURCES = (
    "strategies/paired_receipt.py", "strategies/backtest.py", "strategies/execution_kernel.py",
    "strategies/execution_costs.py", "strategies/execution_contract.py", "strategies/experiment_evidence.py",
    "strategies/sizing.py", "strategies/funding.py", "quick_screen_rule.py", "creation_trials.py",
)


def amounts_match(row: dict, **expected: float) -> bool:
    """The receipt is still in memory, with full precision and separate display fields."""
    return all(type(row[key]) in (float, int) and math.isfinite(value) and row[key] == value
               for key, value in expected.items())


def _verify_exit(trade: dict, frame: pd.DataFrame, distance: float, horizon: int) -> None:
    """Check only the holding interval for this recorded entry and its protective stop."""
    entry = trade["entry_bar"]
    end = entry + trade["bars_held"]
    sign = 1. if trade["direction"] == "long" else -1.
    stop = trade["entry_price"] * (1. - sign * distance)
    adverse = frame["low" if sign == 1 else "high"].to_numpy(copy=False)[entry:end + 1].astype(float, copy=False)
    touched = sign * (adverse - stop) <= 0
    if touched[:-1].any():
        raise ValueError
    opening = frame["open"].iat[end]
    # These entry-only rules have no signal exits. The kernel uses "signal"
    # for its final valuation, which follows any actual opening or stop fills.
    if trade["bars_held"] == horizon:
        reason, at_open, price = "time_stop", True, opening
    elif touched[-1]:
        at_open = end > entry and bool(sign * (opening - stop) <= 0)
        reason, price = "stop_loss", opening if at_open else stop
    elif end == len(frame) - 1:
        reason, at_open, price = "signal", None, frame["close"].iat[end]
    else:
        raise ValueError
    marked = reason == "signal"
    if (trade["exit_reason"] != reason or trade["exit_price"] != price or trade.get("exit_at_open") is not at_open
            or trade.get("open_at_end", False) is not marked or (trade.get("reason") == "open_at_end" and not marked)):
        raise ValueError


def _entry_bars(frame: pd.DataFrame, contract: dict, decisions: EntryDecisions) -> dict[int, list[str]]:
    """A decision on the final bar has no fill in this partition."""
    warmup = contract["warmup"]
    signals = decisions(frame, contract["params"])
    bars: dict[int, list[str]] = {}
    for side in ("long", "short"):
        signal = signals[f"{side}_entries"]
        if not signal.index.equals(frame.index) or not pd.api.types.is_bool_dtype(signal) or signal.isna().any():
            raise ValueError
        for offset in np.flatnonzero(signal.iloc[warmup:-1].to_numpy(dtype=bool)):
            bars.setdefault(warmup + int(offset) + 1, []).append(side)
    return bars


def verify_ledger(
    trades: list[dict], frame: pd.DataFrame, contract: dict, decisions: EntryDecisions,
) -> tuple[float, pd.Timestamp | None]:
    """Price each entry, exit and [entry, exit) funding interval, in kernel settlement order."""
    if not isinstance(trades, list) or len(trades) > 2 * len(frame):
        raise ValueError
    hours = pd.Timedelta(contract["timeframe"]) / pd.Timedelta(hours=1)
    charges, covered = funding_intervals(frame, hours)
    if not covered[:-1].all():
        raise ValueError
    # Derive the two fill costs from the declaration independently of the
    # kernel's drag and finalization functions. Exit notional varies with price.
    leverage = contract["leverage"]
    rate = (contract["fee_bps"] + contract["slippage_bps"]) / 10000. * leverage
    controls = sizing.normalize_execution_controls(contract["params"]["execution_profile"])
    if not controls or controls["sizing_mode"] != "atr" or not controls["time_stop_bars"]:
        raise ValueError
    horizon = controls["time_stop_bars"]
    entries: dict[int, list[dict]] = {}
    exits: dict[int, list[dict]] = {}
    previous = (-1, -1, "")
    for trade in trades:
        side = trade["direction"]
        entry = trade["entry_bar"]
        duration = trade["bars_held"]
        marked = trade.get("open_at_end", False)
        at_open = trade.get("exit_at_open", False)
        if (side not in ("long", "short") or type(entry) is not int or type(duration) is not int
                or type(marked) is not bool or type(at_open) is not bool
                or entry <= contract["warmup"] or not 0 <= duration <= horizon or entry + duration >= len(frame)
                or trade["trade_mode"] != contract["trade_mode"] or trade["position_model"] != "hedged"
                or trade["funding_applied"] is not True or trade["funding_complete"] is not True
                or trade["_funding_from_kernel"] is not True or trade.get("_funding_from_post_walk")):
            raise ValueError
        end = entry + duration
        # Opening exits release capital before allocation. Intrabar stops
        # follow entries and the final close marks any surviving positions.
        order = (end, 2 if marked else 0 if at_open else 1, side)
        opening = float(frame["open"].iat[entry])
        closing = trade["exit_price"]
        size = trade["size_fraction_raw"]
        equity = trade["equity_at_entry"]
        if (order <= previous or trade["entry_time"] != str(frame.index[entry])
                or trade["exit_time"] != str(frame.index[end]) or not 0 < opening < math.inf
                or not 0 < frame["low"].iat[end] <= closing <= frame["high"].iat[end] < math.inf
                or not 0 < size <= 1 or not 0 < equity < math.inf):
            raise ValueError
        previous = order
        sign = 1. if side == "long" else -1.
        carry = -sign * float(np.sum(charges[entry:end])) * leverage
        drag = rate * (1. + closing / opening)
        net = ((closing - opening) / opening * sign * leverage - drag + carry) * size
        if not amounts_match(
            trade, entry_price=opening, exit_price=closing, leverage=leverage,
            size_fraction_raw=size, size_fraction=round(size, 4), equity_at_entry=equity,
            margin_usd=equity * size, size_units=equity * leverage * size / opening,
            entry_drag_pct_raw=rate * size, cost_drag_pct=round(drag * size, 8),
            funding_cost_pct_raw=carry * size, funding_cost_pct=round(carry * size, 6),
            pnl_pct_raw=net, pnl_pct=round(net, 5), pnl_usd=equity * net,
        ):
            raise ValueError
        entries.setdefault(entry, []).append(trade)
        exits.setdefault(end, []).append(trade)
    expected = _entry_bars(frame, contract, decisions)
    if not trades and not expected:
        return 0., None
    return _verify_account(entries, exits, expected, frame, controls, contract)


def _verify_account(
    entries: dict[int, list[dict]], exits: dict[int, list[dict]], expected: dict[int, list[str]],
    frame: pd.DataFrame, controls: dict, contract: dict,
) -> tuple[float, pd.Timestamp | None]:
    """Check shared capital and ATR sizing. Hedged legs may close out of entry order."""
    from forven.strategies.execution_kernel import _compute_atr_series

    atr = _compute_atr_series(frame, controls["atr_period"])
    balance = contract["initial_capital"]
    active: dict[str, dict] = {}
    first_mismatch = None
    # Include every expected opening tick, even when the entire ledger is
    # empty. A quiet bar without a fill or decision cannot change the book.
    for bar in sorted(entries.keys() | exits.keys() | expected.keys()):
        for opening_phase in (True, False):
            for trade in exits.get(bar, ()):
                if trade.get("exit_at_open", False) is opening_phase:
                    if active.pop(trade["direction"]) is not trade:
                        raise ValueError
                    balance = max(0., balance + trade["pnl_usd"])
            if opening_phase and (bar in expected or bar in entries):
                fills = entries.get(bar, [])
                candidates = [side for side in expected.get(bar, ()) if side not in active]
                distance = sizing.entry_stop_dist_pct(
                    controls, entry_price=float(frame["open"].iat[bar]), atr_value=float(atr.iat[bar - 1]),
                )
                if distance is None:
                    raise ValueError
                requested = sizing.size_fraction(
                    controls, distance, leverage=contract["leverage"], initial_capital=contract["initial_capital"],
                    current_equity=balance,
                )
                margin = sum(t["margin_usd"] for t in active.values())
                allocated = sizing.allocate_entry_fractions([requested] * len(candidates), equity=balance, occupied_margin=margin)
                due = {side for side, size in zip(candidates, allocated, strict=True) if size > 0}
                if due != {trade["direction"] for trade in fills} and first_mismatch is None:
                    first_mismatch = frame.index[bar]
                # Report an entry defect separately from corrupt accounting.
                # Continue checking the capital used by the actual fills only.
                if len(fills) != len(candidates):
                    allocated = sizing.allocate_entry_fractions([requested] * len(fills), equity=balance, occupied_margin=margin)
                for trade, size in zip(fills, allocated, strict=True):
                    if (trade["direction"] in active or trade["equity_at_entry"] != balance
                            or trade["size_fraction_raw"] != size):
                        raise ValueError
                    _verify_exit(trade, frame, distance, controls["time_stop_bars"])
                    active[trade["direction"]] = trade
    return round(round(balance, 2) / contract["initial_capital"] - 1., 5), first_mismatch
