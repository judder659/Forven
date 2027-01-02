"""Read the bounded selection window separately from the in-memory study calculations."""

from __future__ import annotations

import pandas as pd

from forven.alpha_studies import readiness


def preflight(symbol: str, timeframe: str, created_at: str | None, warmup: int) -> dict:
    """Inspect only bounded selection bars. Never infer event frequency for unknown code."""
    from forven.gauntlet.history import _bar
    from forven.gauntlet.preview import generation_calendar
    from forven.market_data import local_market_replay
    from forven.strategies.backtest import load_backtest_candles

    end = generation_calendar(
        symbol, timeframe, created_at=created_at
    ).validation_not_before
    step = _bar(timeframe)
    index = pd.date_range(end - (warmup + 500) * step, end, freq=step, inclusive="left")
    with local_market_replay():
        frame = load_backtest_candles(
            symbol,
            timeframe=timeframe,
            start_date=index[0].isoformat(),
            end_date=index[-1].isoformat(),
            as_of=created_at,
            warmup_bars=0,
            offline_example=True,
            enrich_market_data=False,
        )
    if frame.empty or frame.index.max() >= end or not frame.index.is_unique:
        raise ValueError("invalid_selection_window")
    return readiness(frame.reindex(index), warmup)
