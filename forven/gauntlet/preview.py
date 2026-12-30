"""Selection dates shared by pre-registration research and the Gauntlet."""

from __future__ import annotations

import importlib
from datetime import datetime, timedelta, timezone

from forven.gauntlet.history import ResearchCalendar, _bar, plan_research_calendar
from forven.transition_evidence import evidence_timestamp


def unsupported_quote_reason(symbol: object) -> str | None:
    """The automatic optimizer still discards explicit crypto quote currencies."""
    from forven.symbol_mapping import AssetClass, detect_asset_class
    from forven.symbols import normalize_symbol

    market = normalize_symbol(str(symbol or "")).symbol
    _, separator, quote = market.partition("/")
    if not separator or quote == "USDT" or detect_asset_class(market) == AssetClass.FOREX:
        return None
    return (
        f"Automatic validation cannot verify the requested quote currency for {market}. "
        "Review the dataset before scoring this strategy."
    )


def selection_calendar(
    symbol: str, timeframe: str, *, created_at: str | None = None, settings: dict | None = None,
    screen_days: int | None = None, include_sweep: bool = False,
    stage_days: dict[str, int] | None = None,
) -> ResearchCalendar:
    """Plan the screen before observing performance or applying a requested preview length."""
    # The settings loader depends on the API. Keep it out of the planner's import graph.
    provider = importlib.import_module("forven.gauntlet.settings")
    inputs, first_bars = provider.selection_inputs(
        symbol, timeframe, created_at=created_at or datetime.now(timezone.utc).isoformat(),
        settings=settings, screen_days=screen_days, include_sweep=include_sweep, stage_days=stage_days,
    )
    calendar = plan_research_calendar(timeframe=timeframe, first_bar=first_bars[timeframe], **inputs)
    for tf, raw in first_bars.items():
        first = evidence_timestamp(raw)
        if tf == timeframe or not first:
            continue
        other = plan_research_calendar(timeframe=tf, first_bar=first, **inputs)
        # A market too young for even 420 selection bars on another interval
        # cannot be admitted there. Do not let it erase the usable history.
        if first + 420 * _bar(tf) <= other.validation_not_before < calendar.validation_not_before:
            calendar = other
    return calendar


def generation_calendar(
    symbol: str, timeframe: str, *, created_at: str | None = None, settings: dict | None = None,
    screen_days: int | None = None, stage_days: dict[str, int] | None = None,
) -> ResearchCalendar:
    """Allow interval comparisons only before the earliest viable confirmation reserve."""
    if issue := unsupported_quote_reason(symbol):
        raise ValueError(issue)
    calendar = selection_calendar(
        symbol, timeframe, created_at=created_at, settings=settings, screen_days=screen_days, include_sweep=True,
        stage_days=stage_days,
    )
    # Clamp previews inside a paired creation task to the earliest confirmation
    # boundary across all assigned markets so a younger peer (e.g. SUI) cannot
    # advance the shared creation_selection_end past the target market's screen.
    try:
        from forven.strategy_creation import active_creation_pair_symbols

        peers = active_creation_pair_symbols(symbol)
    except Exception:
        peers = ()
    for peer in peers:
        if unsupported_quote_reason(peer):
            continue
        try:
            peer_cal = selection_calendar(
                peer, timeframe, created_at=created_at, settings=settings, screen_days=screen_days,
                include_sweep=True, stage_days=stage_days,
            )
        except Exception:
            continue
        if peer_cal.validation_not_before < calendar.validation_not_before:
            calendar = peer_cal
    return calendar


def preview_window(
    symbol: str, timeframe: str, *, created_at: str | None, screen_days: int,
    max_bars: int, bars: object = None, start_date: object = None, end_date: object = None,
) -> dict[str, str | int]:
    """Intersect requested inclusive candle opens with the generation period.

    An explicit bar count cannot widen a dated request. The engine swaps
    reversed dates, so reject an empty intersection before invoking it.
    """
    calendar = generation_calendar(symbol, timeframe, created_at=created_at, screen_days=screen_days)
    step = _bar(timeframe)
    end = calendar.validation_not_before - step
    if end_date not in (None, ""):
        requested = evidence_timestamp(end_date)
        if not requested:
            raise ValueError("Invalid preview end date")
        end = min(end, requested)
    start = None
    if start_date not in (None, ""):
        start = evidence_timestamp(start_date)
        if not start or start > end:
            raise ValueError(f"Preview needs an earlier start. The last permitted bar opens at {end.isoformat()}.")
    if bars is not None or start is None:
        if bars is None:
            bars = min(max_bars, timedelta(days=screen_days) // step)
        count = int(str(bars))
        if count <= 0:
            raise ValueError("Preview bars must be a positive integer")
        floor = end - (count - 1) * step
        start = max(start, floor) if start else floor
    return {
        "start_date": start.astimezone(timezone.utc).isoformat(),
        "end_date": end.astimezone(timezone.utc).isoformat(),
        "bars": (end - start) // step + 1,
    }


def verify_preview_end(result: dict, end_date: object) -> datetime:
    """Check the upper bound and return the latest open actually covered by the preview."""
    limit = evidence_timestamp(end_date)
    last = evidence_timestamp(result.get("end_date"))
    if not limit or not last or last > limit:
        raise ValueError("Cannot verify that this preview ends before independent confirmation")
    metrics = result.get("metrics") or {}
    for section in (metrics, metrics.get("in_sample"), metrics.get("out_of_sample"), metrics.get("combined")):
        if isinstance(section, dict) and section.get("end_date") is not None:
            date = evidence_timestamp(section["end_date"])
            if not date or date > limit:
                raise ValueError("Preview metrics exceed their permitted dates")
            last = max(last, date)
    return last
