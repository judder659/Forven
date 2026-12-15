"""Replay: run a bot over past candles to see how it would have traded.

The loop is pure. Callers pass the candles,
a ``decide`` coroutine (rules in code, or a model call with a cache and a
call limit) and a ``check`` for the risk limits. Each bar:

1. orders decided at the previous close fill at this bar's open, with fees
   and slippage;
2. open lots hit their stop or target inside this bar (the stop is assumed
   to come first when a bar touches both);
3. equity is marked at the close, and the drawdown limit is checked;
4. the bot decides on candles up to and including this bar.

Funding uses the same daily rate as paper. AI cost is omitted. Fees and slippage have a floor,
so a bot set to trade for free in paper still pays something here.
"""

from __future__ import annotations

import asyncio
import math
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

import pandas as pd

from forven.bot_factory import performance

# Hyperliquid's base taker fee and a modest slippage, in basis points.
MIN_FEE_BPS = 4.5
MIN_SLIPPAGE_BPS = 2.0
RECENT_CANDLES = 10
_OPEN = {"BUY", "SHORT"}
_CLOSE = {"SELL", "COVER"}


@dataclass
class ReplayStep:
    """What the bot decided at one close."""

    trades: list[dict] = field(default_factory=list)
    reasoning: str = ""
    # A model was asked for this decision (answered fresh or from the cache).
    called: bool = False
    cached: bool = False
    # Set to end the replay early, e.g. "AI call limit reached".
    stop: str | None = None


Decide = Callable[[datetime, dict, list[dict], float, dict], Awaitable[ReplayStep]]
Check = Callable[[dict, list[dict], dict, float], tuple[dict | None, str]]


def _allow(trade: dict, positions: list[dict], snapshot: dict, realized: float) -> tuple[dict | None, str]:
    return trade, "allowed"


def _num(value: object, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _iso(at: datetime) -> str:
    return at.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _snapshot_candle(ts: pd.Timestamp, row: dict | pd.Series) -> dict:
    return {
        "timestamp": _iso(ts.to_pydatetime()),
        "open": round(float(row["open"]), 8), "high": round(float(row["high"]), 8),
        "low": round(float(row["low"]), 8), "close": round(float(row["close"]), 8),
        "volume": round(float(row.get("volume", 0) or 0), 4),
    }


def _candles(frame: pd.DataFrame) -> list[dict]:
    return [_snapshot_candle(ts, row) for ts, row in frame.tail(RECENT_CANDLES).iterrows()]


class _PairWindow:
    """Visit each candle once, keeping the last ten observations for decisions."""

    def __init__(self, frame: pd.DataFrame, start: pd.Timestamp) -> None:
        self.index = frame.index
        self.next = int(self.index.searchsorted(start)) if len(self.index) else 0
        self.columns = {key: frame[key].to_numpy(copy=False) for key in ("open", "high", "low", "close", "volume")
                        if key in frame}
        self.recent = deque(_candles(frame.iloc[:self.next]), maxlen=RECENT_CANDLES)
        self.price = float(self.columns["close"][self.next - 1]) if self.next else None

    def advance(self, ts: pd.Timestamp) -> dict | None:
        # The timeline is the sorted union. No bar at this timestamp means
        # no fill for this pair, while its earlier observations remain visible.
        if self.next >= len(self.index) or self.index[self.next] != ts:
            return None
        bar = {key: float(values[self.next]) for key, values in self.columns.items()}
        self.next += 1
        self.price = bar["close"]
        self.recent.append(_snapshot_candle(ts, bar))
        return bar

    def snapshot(self) -> dict:
        # A model or indicator can annotate a snapshot. Those edits must
        # never affect the next decision, a second pair or the source frame.
        return {"current_price": self.price, "recent_candles": [row.copy() for row in self.recent]}


def build_snapshot(frames: dict[str, pd.DataFrame], upto: pd.Timestamp) -> tuple[dict, dict[str, pd.DataFrame]]:
    """The market snapshot a bot would have seen at the close of ``upto``,
    and the candles behind it (for extra inputs)."""
    pairs: dict[str, dict] = {}
    seen: dict[str, pd.DataFrame] = {}
    for pair, frame in frames.items():
        past = frame.loc[:upto]
        if past.empty:
            continue
        seen[pair] = past
        pairs[pair] = {"current_price": float(past["close"].iloc[-1]), "recent_candles": _candles(past)}
    return {"timestamp": _iso(upto.to_pydatetime()), "pairs": pairs}, seen


@dataclass
class _Book:
    capital: float
    fee_rate: float
    slip_rate: float
    positions: list[dict] = field(default_factory=list)
    closed: list[dict] = field(default_factory=list)
    realized: float = 0.0
    funding_usd: float = 0.0
    counter: int = 0

    def accrue(self, elapsed_seconds: float, rate: float) -> None:
        for lot in self.positions:
            cost = performance.funding_cost(lot, elapsed_seconds, rate)
            lot["funding_usd"] += cost
            self.funding_usd += cost
            self.realized -= cost

    def equity(self, marks: dict[str, float]) -> float:
        value = self.capital + self.realized
        for p in self.positions:
            price = marks.get(p["ticker"], p["entry_price"])
            sign = 1 if p["direction"] == "long" else -1
            value += sign * (price - p["entry_price"]) * p["qty"] - p["entry_fee_usd"]
        return value

    def open(self, trade: dict, price: float, at: datetime, config: dict) -> dict | None:
        qty = _num(trade.get("qty"))
        if qty <= 0 or price <= 0:
            return None
        direction = "long" if trade["action"] == "BUY" else "short"
        fill = price * (1 + self.slip_rate if direction == "long" else 1 - self.slip_rate)
        stop_pct = trade.get("stop_loss_pct", config.get("stop_loss_pct"))
        target_pct = trade.get("take_profit_pct", config.get("take_profit_pct"))
        sign = 1 if direction == "long" else -1
        self.counter += 1
        lot = {
            "trade_id": f"R{self.counter}", "ticker": trade["ticker"], "direction": direction,
            "qty": qty, "entry_price": fill, "opened_at": _iso(at),
            "entry_fee_usd": fill * qty * self.fee_rate, "funding_usd": 0.0,
            "stop_loss_price": fill * (1 - sign * _num(stop_pct) / 100) if _num(stop_pct) > 0 else None,
            "take_profit_price": fill * (1 + sign * _num(target_pct) / 100) if _num(target_pct) > 0 else None,
            "reasoning": trade.get("reasoning") or "",
        }
        self.positions.append(lot)
        return lot

    def close(self, lot: dict, price: float, at: datetime, why: str, *, slip: bool = True) -> dict:
        sign = 1 if lot["direction"] == "long" else -1
        fill = price * (1 - sign * self.slip_rate) if slip else price
        exit_fee = fill * lot["qty"] * self.fee_rate
        fees = lot["entry_fee_usd"] + exit_fee
        pnl = sign * (fill - lot["entry_price"]) * lot["qty"] - fees
        # Accrual has already changed realized cash and the drawdown check.
        self.realized += pnl
        pnl -= lot["funding_usd"]
        self.positions.remove(lot)
        record = {
            "trade_id": lot["trade_id"], "ticker": lot["ticker"], "direction": lot["direction"],
            "qty": round(lot["qty"], 8), "entry_price": round(lot["entry_price"], 8),
            "exit_price": round(fill, 8), "opened_at": lot["opened_at"], "closed_at": _iso(at),
            "pnl_usd": round(pnl, 4), "fees_usd": round(fees, 4), "status": "CLOSED",
            "funding_usd": round(lot["funding_usd"], 4), "exit_reason": why, "reasoning": lot["reasoning"],
        }
        self.closed.append(record)
        return record

    def find(self, trade: dict) -> dict | None:
        direction = "long" if trade["action"] == "SELL" else "short"
        for lot in self.positions:
            if (lot["ticker"] == trade.get("ticker") and lot["direction"] == direction
                    and (not trade.get("trade_id") or lot["trade_id"] == trade["trade_id"])):
                return lot
        return None


def _exit_in_bar(lot: dict, bar: dict) -> tuple[float, str] | None:
    """Where a lot's stop or target filled inside the bar, if either did. A bar
    that opens past a level fills at the open (a gap), not at the level."""
    stop, target = lot.get("stop_loss_price"), lot.get("take_profit_price")
    o, h, low = float(bar["open"]), float(bar["high"]), float(bar["low"])
    if lot["direction"] == "long":
        if stop and low <= stop:
            return min(o, stop), "stop"
        if target and h >= target:
            return max(o, target), "target"
    else:
        if stop and h >= stop:
            return max(o, stop), "stop"
        if target and low <= target:
            return min(o, target), "target"
    return None


def _timeline(frames: dict[str, pd.DataFrame]) -> pd.DatetimeIndex:
    index = pd.DatetimeIndex([])
    for frame in frames.values():
        index = index.union(frame.index)
    return index.sort_values()


async def run_replay(
    config: dict,
    frames: dict[str, pd.DataFrame],
    decide: Decide,
    *,
    start: pd.Timestamp,
    check: Check = _allow,
    benchmark: list[tuple[datetime, float]] | None = None,
    benchmark_symbol: str = "BTC/USDT",
) -> dict:
    """Replay ``config`` over ``frames`` (pair → candles with a UTC
    DatetimeIndex) from ``start``. Bars before ``start`` are history the bot
    can read but not trade."""
    capital = _num(config.get("capital_allocation"), 0.0)
    book = _Book(
        capital=capital,
        fee_rate=max(_num(config.get("taker_fee_bps")), MIN_FEE_BPS) / 10_000,
        slip_rate=max(_num(config.get("slippage_bps")), MIN_SLIPPAGE_BPS) / 10_000,
    )
    max_dd = _num(config.get("max_drawdown_pct"), 0.0)
    funding_rate = performance.finite_metric(config.get("funding_rate_bps_per_day", 0.0))
    if funding_rate is None:
        raise ValueError("Choose a finite daily funding rate in Bot Factory and run the replay again.")
    state: dict = {}
    pending: list[dict] = []
    curve: list[dict] = []
    peak = capital
    decisions = calls = cached = refused = 0
    ended: str | None = None
    timeline = _timeline(frames)
    windows = {pair: _PairWindow(frame, start) for pair, frame in frames.items()}
    last_at: datetime | None = None
    marks: dict[str, float] = {}

    first = int(timeline.searchsorted(start)) if len(timeline) else 0
    for index, ts in enumerate(timeline[first:]):
        # Rule decisions are synchronous despite their coroutine interface.
        # Yield periodically so a long replay cannot starve the API or shutdown.
        if index and index % 16 == 0:
            await asyncio.sleep(0)
        at = ts.to_pydatetime()
        bars = {pair: bar for pair, window in windows.items() if (bar := window.advance(ts)) is not None}

        # Accrue only the elapsed interval held, before filling orders
        # submitted at the previous close. Do not charge the entry twice.
        if last_at is not None and funding_rate:
            book.accrue((at - last_at).total_seconds(), funding_rate)
        for trade in pending:
            bar = bars.get(trade.get("ticker"))
            if bar is None:
                refused += 1
                continue
            price = float(bar["open"])
            if trade["action"] in _OPEN:
                # A gap or an earlier fill in this batch can exhaust the
                # limit. The current bar's high, low and close are unknown.
                quote = {"pairs": {trade["ticker"]: {"current_price": price}}}
                allowed, _reason = check(trade, book.positions, quote, book.realized)
                if allowed is None or book.open(allowed, price, at, config) is None:
                    refused += 1
            else:
                lot = book.find(trade)
                if lot is not None:
                    book.close(lot, price, at, "bot")
                else:
                    refused += 1
        pending = []

        for lot in list(book.positions):
            bar = bars.get(lot["ticker"])
            hit = _exit_in_bar(lot, bar) if bar is not None else None
            if hit:
                book.close(lot, hit[0], at, hit[1], slip=hit[1] == "stop")

        marks.update({pair: float(bar["close"]) for pair, bar in bars.items()})
        equity = book.equity(marks)
        curve.append({"timestamp": _iso(at), "equity": round(equity, 4)})
        last_at = at
        peak = max(peak, equity)
        if max_dd > 0 and peak > 0 and (peak - equity) / peak * 100 >= max_dd:
            for lot in list(book.positions):
                book.close(lot, marks.get(lot["ticker"], lot["entry_price"]), at, "drawdown limit")
            curve[-1]["equity"] = round(book.equity(marks), 4)
            ended = f"The bot hit its {max_dd:g}% drawdown limit and would have paused."
            break

        snapshot = {
            "timestamp": curve[-1]["timestamp"],
            "pairs": {pair: window.snapshot() for pair, window in windows.items() if window.price is not None},
        }
        open_view = [dict(p) for p in book.positions]
        step = await decide(at, snapshot, open_view, book.realized, state)
        decisions += 1
        calls += int(step.called)
        cached += int(step.cached)
        for trade in step.trades:
            action = str(trade.get("action") or "").upper()
            if action not in _OPEN | _CLOSE:
                continue
            trade = {**trade, "action": action}
            allowed, _reason = check(trade, open_view, snapshot, book.realized)
            if allowed is None:
                refused += 1
                continue
            pending.append(allowed)
        if step.stop:
            ended = step.stop
            break

    if last_at is not None:
        for lot in list(book.positions):
            book.close(lot, marks.get(lot["ticker"], lot["entry_price"]), last_at, "end of replay")
        if curve:
            curve[-1]["equity"] = round(book.equity(marks), 4)

    bench = performance.benchmark_curve(benchmark or [], curve, capital) if benchmark else None
    summary = performance.summarize(
        starting_capital=capital, ledger=book.closed, curve=curve, benchmark=bench,
        ai_cost_usd=0.0, benchmark_symbol=benchmark_symbol,
    )
    # AI cost is left out: most installs reach models through a subscription
    # login, where a call costs nothing extra.
    for key in ("ai_cost_usd", "pnl_after_ai_usd", "ai_cost_pct_of_pnl"):
        summary.pop(key, None)
    summary.update({
        "decisions": decisions, "ai_calls": calls, "ai_cached": cached, "refused": refused,
        "fee_bps": round(book.fee_rate * 10_000, 4), "slippage_bps": round(book.slip_rate * 10_000, 4),
        "funding_usd": round(book.funding_usd, 4), "funding_rate_bps_per_day": funding_rate,
        "ended_early": ended,
    })
    return {
        "summary": summary,
        "curve": curve,
        "benchmark": bench,
        "trades": book.closed,
        "start": curve[0]["timestamp"] if curve else None,
        "end": curve[-1]["timestamp"] if curve else None,
    }
