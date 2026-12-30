"""Synthetic timing sensitivity only. No experiment, provider, saved setting or confirmation workload."""

from __future__ import annotations

import math

import pytest

from forven.research_missions import settings_study_replay as replay
from forven.throughput_policy import THROUGHPUT_DEFAULTS, THROUGHPUT_PRESETS


@pytest.mark.parametrize("refill", [15, 30])
@pytest.mark.parametrize("duration", [5, 10, 15, 20, 25, 30])
def test_single_identity_can_run_out_of_waiting_work(
    monkeypatch: pytest.MonkeyPatch, refill: int, duration: int,
) -> None:
    """A full admission queue prevents idle time only when it lasts to the next tick."""
    assert THROUGHPUT_DEFAULTS["ideation_interval_minutes"] == 30
    assert THROUGHPUT_PRESETS["max"]["ideation_interval_minutes"] == 15
    monkeypatch.setattr(replay, "TICK_MIN", refill)
    tape = {
        "writer_ms_per_claim": 20,
        "queue": [
            {"id": f"timing-{duration}-{i}", "minutes": duration, "cost_microusd": 2000,
             "reply": "contradicted", "paired_observations": 20 if i else 6}
            for i in range(12)
        ],
    }
    times = {}
    for limit in (2, 4):
        result = replay.replay(tape, limit)
        # Independent queue calculation. The earliest possible admission of
        # the next job is the first tick after a previous admission slot frees.
        finishes: list[int] = []
        admissions = []
        for i in range(12):
            free = finishes[i - limit] if i >= limit else 0
            admissions.append(refill * math.ceil(free / refill))
            finishes.append(max(admissions[-1], finishes[-1] if finishes else 0) + duration)
        assert result["claim_minutes"] == [end - duration for end in finishes]
        assert result["elapsed_min"] == finishes[-1]
        assert result["max_queue_wait_min"] == max(
            end - duration - admitted for end, admitted in zip(finishes, admissions, strict=True)
        )
        assert result["valid"] == 11 and result["attempts"] == 12
        assert result["peak_running"] == 1 and result["cost_microusd"] == 24000
        times[limit] = finishes[-1]
    print(f"refill={refill} duration={duration} two={times[2]} four={times[4]} "
          f"gain_pct={100 * (times[2] / times[4] - 1):.3f}")
