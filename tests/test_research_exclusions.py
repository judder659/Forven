"""Compare keeping both strategies with each exclusion on the same recorded paths."""

import pytest

from forven.research_missions.overlap_study import alternatives
from forven.research_missions.paper_records import Series
from forven.research_missions.paper_scenarios import scenarios


def _member(sid: str, path: list[float]) -> Series:
    member = Series(sid, "BTC", {"leverage": 1}, sid, "v1")
    member.returns = {i: path[i // 2] if i % 2 == 0 else 0.0 for i in range(14)}
    member.regimes["trending"] = 14
    return member


def _week(index: int, case: str) -> dict:
    a = _member("A", [-0.01] * 7)
    b = _member("B", [0.015] * 7)
    if case == "single_day":
        a = _member("A", [-0.04] + [0.0] * 6)
    elif case == "drawdown":
        # A offsets B's only loss, even though it costs more on the other days.
        a.returns[0], b.returns[0] = 0.01, -0.01
    elif case == "coverage":
        a.regimes["volatile"] = 1
    elif case == "reversal":
        a = _member("A", [0.01] * 7)
    elif case == "incomplete":
        a.returns.pop(0)
    return {
        "id": str(index), "start": index * 7, "end": (index + 1) * 7,
        "metrics": {"scenarios": scenarios([a, b], [], [("A", "B")])},
    }


@pytest.mark.parametrize("case", ["consistent", "single_day", "drawdown", "coverage", "reversal", "incomplete"])
def test_exclusion_requires_consistent_benefit_including_follow_up(case: str) -> None:
    weeks = [_week(0, "consistent"), _week(1, "consistent"), _week(2, case)]
    assert alternatives("overlap:A:B", weeks[:2]) is None
    result = alternatives("overlap:A:B", weeks)
    if case == "incomplete":
        assert result is None
        return
    assert result is not None
    option, other, both = result["options"]
    assert option["remove"] == ["A"] and not other["review"] and not both["review"]
    assert option["review"] is (case == "consistent")
    if case == "consistent":
        assert "Independent review" in result["conclusion"]
    elif case == "reversal":
        assert option["deltas"][-1] < 0
    else:
        assert min(option["deltas"]) > 0
        assert "Keep" in result["conclusion"]
        assert (option["minimum_without_one_day"] == 0) is (case == "single_day")
        assert (option["drawdown_change_max"] > 0) is (case == "drawdown")
        assert bool(option["lost_coverage"]) is (case == "coverage")
