"""What a manual backtest uses for each setting the page leaves blank.

The Manual Backtest page sends only the settings the operator changes, so the
engine's own resolution applies to the rest. This reports those values so the
page can show them, and the research-holdout cutoff that backtest windows stop at.
"""

from __future__ import annotations

from typing import Any


def _positive_float(value: object, default: float) -> float:
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _non_negative_float(value: object, default: float) -> float:
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 0 else default


def _example_window(cutoff: Any) -> dict[str, str | None]:
    """Choose a reproducible window without fetching data or moving a holdout."""
    import pandas as pd

    from forven import data, sample_data

    source = "local"
    try:
        first, last = data._stored_series_bounds("BTC-USDT", "1h")
        if first is None or last is None:
            if any(p.exists() for p in (data.parquet_path("BTC-USDT", "1h"), data.tail_path("BTC-USDT", "1h"))):
                return {"source": "unreadable"}
            sample = sample_data.btc_sample()
            if sample is None:
                return {"source": "missing"}
            source = "bundled"
            _, first, last = data._footer_bounds(sample)
        if first is None or last is None:
            return {"source": "unreadable"}
        latest = min(pd.Timestamp(last, unit="ms", tz="UTC"), pd.Timestamp.now(tz="UTC"))
        if cutoff is not None:
            latest = min(latest, cutoff - pd.Timedelta(microseconds=1))
        end = latest.floor("D")
        earliest = pd.Timestamp(first, unit="ms", tz="UTC") + pd.Timedelta(hours=210)
        start = max(end - pd.DateOffset(months=3), earliest.ceil("D"))
        if end - start < pd.Timedelta(days=30):
            return {"source": "insufficient"}
        return {"source": source, "start_date": str(start.date()), "end_date": str(end.date())}
    except (OSError, ValueError, RuntimeError, OverflowError):
        return {"source": "unreadable"}


def install_example_data() -> dict[str, Any]:
    """Explicit operator action for an empty BTC 1h library. No network calls."""
    from fastapi import HTTPException

    from forven import data, sample_data

    sample = sample_data.btc_sample()
    if sample is None:
        raise HTTPException(status_code=404, detail="The example is missing. Get BTC/USDT 1h candles from Data.")
    try:
        with data._get_dataset_lock("BTC-USDT", "1h"):
            installed = sample_data.seed_if_absent(
                sample, data.parquet_path("BTC-USDT", "1h"), sample_data.BTC_SAMPLE_SHA256,
            )
    except (OSError, ValueError) as exc:
        raise HTTPException(
            status_code=503,
            detail="Could not verify or save the example. Check the data folder permissions or fetch candles from Data.",
        ) from exc
    if not installed:
        raise HTTPException(
            status_code=409, detail="The BTC/USDT 1h library is already in use. Reload to check its history.",
        )
    data._invalidate_catalog_cache()
    return manual_backtest_defaults(example=True)


def manual_backtest_defaults(*, example: bool = False) -> dict[str, Any]:
    """The engine defaults behind a blank field, plus the holdout cutoff.

    Mirrors ``backtest.backtest_strategy`` (costs, capital, funding) and
    ``api_core.post_backtest_submit`` (leverage, default window).
    """
    from forven.api_core import DEFAULT_BACKTEST_DURATION_DAYS, get_settings
    from forven.research_contract import research_read_cutoff

    settings = get_settings()
    try:
        duration_days = int(settings.get("backtest_duration_days") or DEFAULT_BACKTEST_DURATION_DAYS)
    except (TypeError, ValueError):
        duration_days = DEFAULT_BACKTEST_DURATION_DAYS
    cutoff = research_read_cutoff()
    return {
        "fee_bps": _non_negative_float(settings.get("backtest_fee_bps", 4.5), 4.5),
        "slippage_bps": _non_negative_float(settings.get("backtest_slippage_bps", 2.0), 2.0),
        "initial_capital": 10000.0,
        "leverage": _positive_float(settings.get("default_leverage", 1.0), 1.0),
        "duration_days": max(duration_days, 1),
        "include_funding": bool(settings.get("backtest_include_funding", True)),
        # Research reads stop here; a window reaching past it is shifted back to
        # end at the cutoff, keeping its length (forven/research_holdout.py).
        "holdout_cutoff": cutoff.isoformat() if cutoff is not None else None,
        **({"example": _example_window(cutoff)} if example else {}),
    }
