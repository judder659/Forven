"""Signed execution costs and passive instrumentation of existing order I/O.

Only timestamped two-sided books count as quotes. A reference from an older bar,
a cached price, or an IOC collar cannot replace a missing benchmark.
"""

from __future__ import annotations

import time
import threading
from collections import OrderedDict
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, localcontext
from typing import Literal

from forven.portfolio.models import Amount, Frozen, Key, Millis, Number, Positive, Quote
from forven.portfolio.sizing import ZERO, decimal, fmt, positive


class Fill(Frozen):
    fill_id: Key
    at_ms: Millis
    received_ms: Millis
    price: Positive
    units: Positive
    fee_usd: Amount
    rebate_usd: Amount = ZERO


class Execution(Frozen):
    side: Literal["buy", "sell"]
    phase: Literal["entry", "exit"]
    approved: Positive
    decision_mid: Positive | None
    arrival_mid: Positive | None
    horizon_mid: Positive | None
    fills: tuple[Fill, ...]
    terminal: bool
    markout_mid: Positive | None = None
    fixed_fees_usd: Number = ZERO


def shortfall(order: Execution) -> dict[str, str | None]:
    """Positive shortfall is a cost. Signed markout is favorable when positive."""
    seen: dict[str, Fill] = {}
    for fill in order.fills:
        prior = seen.setdefault(fill.fill_id, fill)
        if prior.model_dump(exclude={"received_ms"}) != fill.model_dump(
            exclude={"received_ms"}
        ):
            raise ValueError("fill_conflict")
    qty = sum((f.units for f in seen.values()), ZERO)
    missed = order.approved - qty
    if missed < 0:
        raise ValueError("overfill")
    s = 1 if order.side == "buy" else -1
    d, a, h = order.decision_mid, order.arrival_mid, order.horizon_mid
    fees = sum((f.fee_usd - f.rebate_usd for f in seen.values()), order.fixed_fees_usd)
    spent = sum((f.price * f.units for f in seen.values()), ZERO)
    delay = s * qty * (a - d) if d and a else None if qty else ZERO
    execution = s * (spent - qty * a) if a else None if qty else ZERO
    unfilled = s * missed * (h - d) if h and d else None if missed else ZERO
    total = None
    if (
        order.terminal
        and d
        and delay is not None
        and execution is not None
        and unfilled is not None
    ):
        total = delay + execution + unfilled + fees
    return {
        k: fmt(v) if v is not None else None
        for k, v in {
            "filled_units": qty,
            "unfilled_units": missed if order.terminal else None,
            "delay_usd": delay,
            "fill_usd": execution,
            "fees_usd": fees,
            "unfilled_usd": unfilled if order.terminal else None,
            "shortfall_usd": total,
            "shortfall_bps": 10000 * total / (order.approved * d)
            if total is not None and d
            else None,
            "markout_usd": s * (order.markout_mid * qty - spent)
            if qty and order.markout_mid
            else None,
        }.items()
    }


def percentile(values: Iterable[Decimal], pct: int) -> Decimal | None:
    """Nearest rank, computed without converting decimal inputs to binary floats."""
    ordered = sorted(values)
    return ordered[max(0, (len(ordered) * pct + 99) // 100 - 1)] if ordered else None


_book: ContextVar[dict | None] = ContextVar("execution_arrival", default=None)


@contextmanager
def arrival() -> Iterator[dict]:
    receipt: dict = {}
    token = _book.set(receipt)
    try:
        yield receipt
    finally:
        _book.reset(token)


# Reuse public books already read by the liquidity guard. No extra HTTP calls.
# The cache never grants order authority. Only this order's own response may
# be used to pass the final freshness check.
MAX_BOOK_AGE_MS = 2000
_MAX_BOOKS = 256
_lock = threading.Lock()
_recent: OrderedDict[str, tuple[Quote, int]] = OrderedDict()


def _fresh(quote: Quote, received_ns: int, now_ms: int) -> bool:
    return (
        quote.at_ms <= quote.received_ms <= now_ms <= quote.at_ms + MAX_BOOK_AGE_MS
        and 0 <= time.monotonic_ns() - received_ns <= MAX_BOOK_AGE_MS * 1_000_000
        and quote.actionable
    )


def latest_quote(network: str, asset: str, known_ms: int) -> dict | None:
    """As-of evidence only. A later read can never repair an earlier benchmark."""
    if network != "mainnet":
        return None
    with _lock:
        item = _recent.get(asset)
    if item and _fresh(*item, known_ms):
        return item[0].model_dump(mode="json")
    return None


def price_hold(
    book: Quote,
    *,
    buy: bool,
    limit: Decimal,
    stop: Decimal,
    upper: Decimal,
    target: Decimal | None,
) -> str | None:
    """Use the entry side for the IOC, and the liquidation side for the stop."""
    if not book.actionable:
        return "arrival_unavailable"
    entering, closing = (book.ask, book.bid) if buy else (book.bid, book.ask)
    sign = 1 if buy else -1
    if sign * (entering - limit) > 0:
        return "arrival_outside_limit"
    if max(book.mid, entering) > upper:
        return "valuation_bound_exceeded"
    if sign * (closing - stop) <= 0:
        return "stop_crossed"
    if target is not None and sign * (entering - target) >= 0:
        return "target_crossed"
    return None


def require_arrival(observed: dict, asset: str, now_ms: int) -> Quote:
    quote = observed.get("_verified")
    if (
        observed.get("_asset") != asset
        or not isinstance(quote, Quote)
        or not _fresh(quote, observed["_received_ns"], now_ms)
    ):
        raise ValueError("arrival_quote_unavailable")
    return quote


def record_book(
    bid: dict, ask: dict, event_time: object, *, asset: str | None = None
) -> None:
    """Called on an existing public mainnet L2 read. Keep no account information."""
    target = _book.get()
    if target is not None and target.get("_asset", asset) != asset:
        target = None  # An unrelated market read can only update the display cache.
    if target is not None:
        # A spread recheck supersedes the first read even if it cannot be parsed.
        for key in ("_verified", "_received_ns", "arrival_quote"):
            target.pop(key, None)
    try:
        now, received_ns = time.time_ns() // 1_000_000, time.monotonic_ns()
        quote = Quote(
            at_ms=event_time,
            received_ms=now,
            bid=bid["px"],
            ask=ask["px"],
            bid_units=bid["sz"],
            ask_units=ask["sz"],
        )
        if target is not None:
            target["arrival_quote"] = quote.model_dump(mode="json")
        if not asset or not _fresh(quote, received_ns, now):
            return
        if target is not None:
            target.update(_asset=asset, _verified=quote, _received_ns=received_ns)
        with _lock:
            if asset not in _recent or quote.at_ms >= _recent[asset][0].at_ms:
                _recent[asset] = quote, received_ns
                _recent.move_to_end(asset)
                if len(_recent) > _MAX_BOOKS:
                    _recent.popitem(last=False)
    except (KeyError, ValueError, TypeError):
        return


def clean_receipt(raw: object) -> dict | None:
    """No free-text errors, credentials, account addresses, or untrusted extra fields."""
    if not isinstance(raw, Mapping):
        return None
    out: dict = {}
    for key in (
        "submitted_ms",
        "ack_ms",
        "duration_us",
        "quote_age_ms",
        "protection_verified_ms",
        "exit_trigger_ms",
        "exit_requested_ms",
        "fill_ms",
        "clock_uncertainty_ms",
        "attempts",
    ):
        if type(raw.get(key)) is int and 0 <= raw[key] < 2**53:
            out[key] = raw[key]
    for key in ("first_quote", "decision_quote", "arrival_quote"):
        if raw.get(key) is not None:
            try:
                out[key] = Quote.model_validate(raw[key]).model_dump(mode="json")
            except (ValueError, TypeError):
                pass
    for key in ("limit", "submitted_units", "fill_price", "filled_units", "order_mid"):
        try:
            out[key] = fmt(positive(raw.get(key)))
        except ValueError:
            pass
    return out or None


def receipt(
    book: dict,
    submitted_ms: int,
    started_ns: int,
    limit: float,
    units: float,
    mid: float,
    price: float | None,
    filled: float | None,
    *,
    attempts: int = 1,
) -> dict | None:
    """Capture local submit/response times. An acknowledgement is not a venue fill time."""
    quote = book.get("arrival_quote")
    return clean_receipt(
        {
            "arrival_quote": quote,
            "quote_age_ms": submitted_ms - quote["at_ms"] if quote else None,
            "submitted_ms": submitted_ms,
            "ack_ms": time.time_ns() // 1_000_000,
            "duration_us": (time.monotonic_ns() - started_ns) // 1000,
            "attempts": attempts,
            "limit": limit,
            "submitted_units": units,
            "order_mid": mid,
            "fill_price": price,
            "filled_units": filled,
        }
    )


def simulated_execution(decision: dict, events: list[dict]) -> dict[str, str | None]:
    """Summarize a published simulation without changing its original decision.

    A terminal report must agree with every entry fill. A decision with no
    arrival evidence is distinct from a submitted order that received zero.
    """
    unknown = {"state": "unknown", "filled_units": None, "fill_price": None}
    no_order = {**unknown, "state": "no_order"}
    entries = [
        e
        for e in events
        if e["kind"] in {"arrival", "refused", "expired", "fill", "terminal"}
    ]
    try:
        approved = decimal(decision["approved_units"])
        if decision["outcome"] in {"skipped", "held"}:
            return no_order if not entries and approved == ZERO else unknown
        if (
            decision["outcome"] != "proposed"
            or approved <= ZERO
            or len(entries) < 2
            or entries[0]["kind"] not in {"arrival", "refused", "expired"}
            or entries[-1]["kind"] != "terminal"
            or any(e["kind"] != "fill" for e in entries[1:-1])
        ):
            return unknown
        state = entries[0]["kind"]
        terminal = entries[-1]["payload"]
        submitted = decimal(entries[0]["payload"]["submitted_units"])
        if submitted != (ZERO if state == "expired" else approved):
            return unknown
        with localcontext() as ctx:
            ctx.prec = 96
            units = value = ZERO
            for event in entries[1:-1]:
                qty = positive(event["payload"]["units"])
                units += qty
                value += qty * positive(event["payload"]["price"])
            if (
                units > submitted
                or units != decimal(terminal["units"])
                or approved - units != decimal(terminal["remainder"])
                or (units and state != "arrival")
            ):
                return unknown
            if state == "expired":
                return no_order
            if not units:
                return {
                    "state": "refused" if state == "refused" else "unfilled",
                    "filled_units": "0",
                    "fill_price": None,
                }
            return {
                "state": "filled" if units == approved else "partial",
                "filled_units": fmt(units),
                "fill_price": fmt(value / units),
            }
    except (KeyError, ValueError, TypeError, ArithmeticError):
        return unknown


def benchmarks(
    decision: dict,
    intent: dict | None,
    snapshot: dict,
    events: list[dict],
    *,
    live: bool,
    order: dict | None,
    max_age_ms: int = MAX_BOOK_AGE_MS,
) -> dict:
    """Show only the price evidence actually available at each stage, with signed costs.

    A later fill does not repair the decision benchmark. Live observations lack
    venue-complete fees and an independently measured end horizon, so they never
    claim to have measured all-in shortfall.
    """
    intent = intent or {}
    order = order or {}
    known = decision.get("known_ms") if live else intent.get("known_ms")
    decided = decision.get("decision_ms") if live else snapshot.get("as_of_ms")
    submitted = order.get("submitted_ms")
    first = decision.get("first_quote") if live else intent.get("first_quote")
    at_decision = decision.get("decision_quote")
    arrival_book = order.get("arrival_quote")
    filled, price = order.get("filled_units"), order.get("fill_price")
    result = {}
    if not live:
        at_decision = next(
            (
                m.get("quote")
                for m in snapshot.get("markets", ())
                if m["asset"] == decision["asset"]
            ),
            None,
        )
        for event in events:
            payload = event["payload"]
            if event["kind"] in {"arrival", "refused", "expired"}:
                at_decision = payload.get("decision_quote", at_decision)
                arrival_book, submitted = (
                    payload.get("arrival_quote"),
                    event["received_ms"],
                )
            elif event["kind"] == "shortfall":
                result = payload
            elif event["kind"] == "fill":
                filled, price = payload.get("units"), payload.get("price")

    rows = []
    mids = {}
    for stage, at, raw in (
        ("signal", known, first),
        ("decision", decided, at_decision),
        ("arrival", submitted, arrival_book),
    ):
        current = None
        try:
            quote = Quote.model_validate(raw)
            if (
                type(at) is int
                and quote.received_ms <= at
                and 0 <= at - quote.at_ms <= max_age_ms
                and quote.actionable
            ):
                current = {
                    **quote.model_dump(mode="json"),
                    "mid": fmt(quote.mid),
                    "age_ms": at - quote.at_ms,
                }
                mids[stage] = quote.mid
        except (ValueError, TypeError):
            pass
        rows.append(
            {"stage": stage, "at_ms": at if type(at) is int else None, "quote": current}
        )
    metrics = {
        k: result.get(k)
        for k in (
            "delay_usd",
            "fill_usd",
            "fees_usd",
            "unfilled_usd",
            "shortfall_usd",
            "markout_usd",
        )
    }
    if live and "arrival" in mids and decision.get("side") in {"long", "short"}:
        try:
            qty, fill = positive(filled), positive(price)
            signed_qty = qty if decision["side"] == "long" else -qty
            metrics["fill_usd"] = fmt(signed_qty * (fill - mids["arrival"]))
            if "decision" in mids:
                metrics["delay_usd"] = fmt(
                    signed_qty * (mids["arrival"] - mids["decision"])
                )
        except ValueError:
            pass
    return {"stages": rows, "costs": metrics}
