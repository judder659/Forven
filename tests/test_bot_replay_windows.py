"""A bounded replay window must match independent point-in-time slices."""
from __future__ import annotations

import asyncio

import pandas as pd
import pytest

from forven.bot_factory import replay as rp
from tests.test_bot_factory_replay import _config, _frame


@pytest.mark.parametrize("offset", [0, 5, 15, 29])
@pytest.mark.parametrize("unit", ["ms", "us", "ns"])
def test_streamed_history_matches_every_sparse_snapshot(offset: int, unit: str) -> None:
    hourly = _frame([100 + i + 0.12345678912 for i in range(36)])
    other = _frame([200 + i / 9 for i in range(12)], start="2026-01-01 08:00", freq="3h").drop(columns="volume")
    other.index = other.index.as_unit(unit)
    frames = {"A": hourly, "B": other}
    start = hourly.index[offset]
    seen = []

    async def decision(at, snapshot, positions, realized, state) -> rp.ReplayStep:
        reference, _ = rp.build_snapshot(frames, pd.Timestamp(at))
        assert snapshot == reference
        seen.append(at)
        for market in snapshot["pairs"].values():
            recent = market["recent_candles"]
            assert 0 < len(recent) <= rp.RECENT_CANDLES
            assert all(pd.Timestamp(bar["timestamp"]) <= at for bar in recent)
            # Model and indicator annotations apply only to this one prompt.
            recent[-1]["close"] = -999.0
            recent.clear()
            market.clear()
        return rp.ReplayStep()

    run = asyncio.run(rp.run_replay(_config(), frames, decision, start=start))
    assert seen == list(hourly.index[offset:].union(other.index[other.index >= start]))
    assert run["summary"]["decisions"] == len(seen)
    assert run["summary"]["pnl_usd"] == 0


def test_no_frames_or_no_recent_bars_produce_no_decisions() -> None:
    async def decision(*args: object) -> rp.ReplayStep:
        pytest.fail("warmup or empty candles cannot trigger a trade")

    start = pd.Timestamp("2026-02-01", tz="UTC")
    for frames in ({}, {"BTC": _frame([100])}, {"ETH": _frame([100]).iloc[:0]}):
        run = asyncio.run(rp.run_replay(_config(), frames, decision, start=start))
        assert not run["trades"] and run["summary"]["decisions"] == 0
