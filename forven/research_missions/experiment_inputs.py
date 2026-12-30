"""Local, selection-only inputs for the single directed comparison."""

from __future__ import annotations

import math
from datetime import datetime

import numpy as np
import pandas as pd

from forven.discovery import valid_ohlcv
from forven.market_data import local_market_replay, resolve_market_data_source
from forven.research_missions.models import Blocked
from forven.strategies.execution_contract import EXECUTION_WARMUP
from forven.strategies.funding import funding_intervals
from forven.symbols import normalize_symbol
from forven.work_budget import WorkDeadlineExceeded, check_work_budget

MARKET = "BTC/USDT"
TIMEFRAME = "4h"
STEP = pd.Timedelta(hours=4)
DEMO_BARS = 3000
DEMO_SEED = 20261229


class ExperimentBlocked(Blocked):
    """A bounded public reason for an untested comparison."""


def _local_dates(pin: pd.Timestamp) -> tuple[pd.Timestamp, pd.Timestamp, str | None]:
    from forven.research_contract import research_holdout_settings
    from forven.research_holdout import protected_cutoff
    from forven.strategies.candidate_checks import candidate_window

    # An ambient read override must never open a mission's window. Check the
    # current seal as well as the historical one, before loading any candles.
    settings = research_holdout_settings()
    current = protected_cutoff(settings)
    original = protected_cutoff(settings, now=pin)
    window = candidate_window(MARKET, TIMEFRAME, created_at=pin.isoformat())
    start, end = (pd.Timestamp(window[k]) for k in ("start_date", "end_date"))
    bounds = [date for date in (pin, current, original) if date is not None]
    if end + STEP > min(bounds):
        raise ExperimentBlocked("policy_changed", "The selection period is no longer available for research.")
    return start, end, current.isoformat() if current is not None else None


def resolve_inputs(*, market: str, timeframe: str, source: str, as_of: str) -> dict:
    """Resolve dates and costs without inspecting any performance."""
    from forven.api_core import get_settings

    check_work_budget()
    if market != MARKET or timeframe != TIMEFRAME or source not in ("local", "synthetic"):
        raise ExperimentBlocked("inputs_changed", "This comparison requires local or synthetic BTC/USDT 4h data.")
    try:
        pin = pd.Timestamp(datetime.fromisoformat(as_of)).tz_convert("UTC")
        if source == "local":
            start, end, seal = _local_dates(pin)
        else:
            start = pd.Timestamp("2020-01-01", tz="UTC")
            end, seal = start + (DEMO_BARS - 1) * STEP, None
        if end <= start or start.floor(STEP) != start or end.floor(STEP) != end or end + STEP > pin:
            raise ValueError
        bars = (end - start) // STEP + 1
        settings = get_settings()
        fee = settings.get("backtest_fee_bps", 4.5)
        slippage = settings.get("backtest_slippage_bps", 2.0)
        if not all(type(v) in (int, float) and math.isfinite(v * 2.0) and v >= 0 for v in (fee, slippage)):
            raise ExperimentBlocked("policy_changed", "Correct the backtest fee and slippage settings first.")
        if settings.get("backtest_include_funding", True) is not True:
            raise ExperimentBlocked("policy_changed", "This comparison requires funding costs to be enabled.")
        if settings.get("kernel_intrabar_resolution", False) is not False:
            raise ExperimentBlocked("policy_changed", "This comparison is limited to 4h inputs. Intrabar data is enabled.")
    except (ExperimentBlocked, WorkDeadlineExceeded):
        raise
    except Exception as exc:
        raise ExperimentBlocked("policy_changed", "Could not verify the research dates, cutoff and costs.") from exc
    return {
        "market": market, "timeframe": timeframe, "source": source, "as_of": as_of,
        "start": start.isoformat(), "end": end.isoformat(), "cutoff": (end + STEP).isoformat(),
        "later_start": (start + int(bars * .70) * STEP).isoformat(), "bars": bars, "warmup": EXECUTION_WARMUP,
        "protected_cutoff": seal, "fee_bps": float(fee), "slippage_bps": float(slippage),
        "include_funding": True, "demo_seed": DEMO_SEED if source == "synthetic" else None,
        "funding_source": resolve_market_data_source() if source == "local" else "synthetic",
    }


def _synthetic(index: pd.DatetimeIndex, as_of: str) -> pd.DataFrame:
    """A choppy demo with volume exhaustion. Each step only uses prior observations."""
    rng = np.random.default_rng(DEMO_SEED)
    volume = rng.integers(100, 1000, size=len(index))
    noise = rng.integers(-60, 61, size=len(index))
    price = np.empty(len(index))
    price[0] = 10000
    for i in range(1, len(index)):
        trend = np.sign(price[i - 2] - price[i - 44]) if i >= 44 else 0
        price[i] = price[i - 1] + noise[i] + trend * (-34 if volume[i - 1] > 775 else 13)
    opening = np.r_[price[0], price[:-1]]
    frame = pd.DataFrame({
        "open": opening, "high": np.maximum(opening, price) + 10, "low": np.minimum(opening, price) - 10,
        "close": price, "volume": volume, "funding_rate": .00001,
    }, index=index)
    frame.attrs["forven_candle_source"] = {"symbol": MARKET, "venue": "synthetic", "as_of": as_of}
    return frame


def load_inputs(inputs: dict) -> pd.DataFrame:
    """Pin the exact frame the kernel will receive, including its unscored prefix."""
    from forven.strategies.backtest import load_backtest_candles

    check_work_budget()
    index = pd.date_range(pd.Timestamp(inputs["start"]) - EXECUTION_WARMUP * STEP, inputs["end"], freq=STEP)
    if inputs["source"] == "synthetic":
        return _synthetic(index, inputs["as_of"])
    try:
        with local_market_replay():
            frame = load_backtest_candles(
                MARKET, timeframe=TIMEFRAME, start_date=inputs["start"], end_date=inputs["end"],
                as_of=inputs["as_of"], warmup_bars=EXECUTION_WARMUP, offline_example=True, enrich_market_data=True,
            )
        source = frame.attrs["forven_candle_source"]
        if (normalize_symbol(source["symbol"]).symbol != MARKET or source["venue"] != "canonical"
                or source["as_of"] != pd.Timestamp(inputs["as_of"]).isoformat()
                or not frame.index.equals(index) or not valid_ohlcv(frame).all()):
            raise ValueError
        _, coverage = funding_intervals(frame, STEP / pd.Timedelta(hours=1))
        if not coverage[:-1].all():
            raise ExperimentBlocked("data_gap", "Load complete local BTC/USDT funding for the selection and warmup.")
        columns = ["open", "high", "low", "close", "volume", "funding_rate"]
        columns.extend(k for k in ("_funding_accrued_prior", "_funding_covered_hours_prior") if k in frame)
        return frame[columns].copy()
    except (ExperimentBlocked, WorkDeadlineExceeded):
        raise
    except Exception as exc:
        raise ExperimentBlocked(
            "data_gap", "Load complete local BTC/USDT 4h candles and funding for the selection and 210 warmup bars."
        ) from exc
