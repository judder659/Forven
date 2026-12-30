"""Wallet reporting fixtures never read or update a real trading profile."""
from copy import deepcopy
from typing import Any

import pytest

from forven.api_domains import wallet_pnl as report

HOUR = 3_600_000
DAY = 24 * HOUR
START = 20_000 * DAY
END = START + DAY + 2 * HOUR + 90_000


def example() -> tuple[dict, list[dict], list[dict]]:
    state = {"time": END, "assetPositions": [{"position": {"coin": "BTC", "szi": "1"}}]}
    fills = [
        dict(time=START + 1, coin="BTC", tid=1, startPosition="0", side="B", dir="Open Long",
             sz="2", feeToken="USDC", fee="0.2", closedPnl="0"),
        dict(time=START + DAY + HOUR + 1, coin="BTC", tid=2, startPosition="2", side="A", dir="Close Long",
             sz="1", feeToken="USDC", fee="-0.01", closedPnl="5"),
    ]
    funding = [
        dict(time=START, delta=dict(type="funding", coin="BTC", nSamples=23, usdc="-0.3")),
        *[dict(time=START + DAY + i * HOUR, delta=dict(type="funding", coin="BTC", nSamples=None,
                                                       szi=size, usdc="0.01"))
          for i, size in enumerate(["2", "2", "1"])],
    ]
    return state, fills, funding


def test_wallet_cash_includes_entry_fees_rebates_and_funding_once() -> None:
    state, fills, funding = example()
    # Venue history reads include a safety buffer on both ends.
    fills.extend([dict(time=START - 1), dict(time=END + 1)])
    result = report._window(state, fills, funding, 2)
    assert result["gross"] == 5 and result["fees"] == 0.19 and result["funding"] == -0.27
    assert result["fills"] == 2
    assert result["curve"] == [{"time": START, "value": 0}, {"time": START + DAY - 1, "value": -0.5},
                               {"time": END, "value": 4.54}]
    assert result["net"] == 4.54
    assert report._window(state, fills, funding, 1)["net"] == 5.04


@pytest.mark.parametrize("bad", [
    "duplicate_fill", "position_gap", "duplicate_payment", "missing_payment", "short_bucket", "wrong_size",
    "wrong_token", "invalid_fee", "missing_close", "repeated_bucket", "partial_day", "overlap",
])
def test_invalid_history_does_not_become_a_total(bad: str) -> None:
    state, fills, funding = example()
    if bad == "duplicate_fill":
        fills.append(fills[-1])
    elif bad == "position_gap":
        state["assetPositions"].clear()
    elif bad == "duplicate_payment":
        funding.append(funding[-1])
    elif bad == "missing_payment":
        funding.pop()
    elif bad == "short_bucket":
        funding[0]["delta"]["nSamples"] = 22
    elif bad == "wrong_size":
        funding[-1]["delta"]["szi"] = "3"
    elif bad == "wrong_token":
        fills[0]["feeToken"] = "BTC"
    elif bad == "invalid_fee":
        fills[0]["fee"] = "NaN"
    elif bad == "missing_close":
        fills.pop()
    elif bad == "repeated_bucket":
        funding.append(funding[0])
    elif bad == "partial_day":
        funding[0]["time"] += HOUR
    elif bad == "overlap":
        extra = deepcopy(funding[1])
        extra["time"] = START + HOUR
        funding.insert(0, extra)
    with pytest.raises(ValueError):
        report._window(state, fills, funding, 2)


def test_cache_is_scoped_and_refreshes_after_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    scope = ["a"]
    calls: list[str] = []

    def read(identity: tuple[bool, str, str]) -> dict[str, Any]:
        calls.append(identity[2])
        if len(calls) == 2:
            raise ValueError("unavailable")
        return {"account_scope": identity[2], "windows": {}}

    monkeypatch.setattr(report, "_cached", None)
    monkeypatch.setattr(report, "_identity", lambda: (False, "wallet", scope[0]))
    monkeypatch.setattr(report, "_read", read)
    assert report.wallet_pnl()["account_scope"] == "a"
    assert report.wallet_pnl()["account_scope"] == "a"
    scope[0] = "b"
    assert report.wallet_pnl() == {"windows": {}}
    assert report.wallet_pnl()["account_scope"] == "b"
    assert calls == ["a", "b", "b"]


def test_account_change_during_read_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    state, fills, funding = example()

    class Info:
        def user_state(self, address: str) -> dict:
            return state

    monkeypatch.setattr(report, "time", lambda: END / 1000)
    monkeypatch.setattr(report.probation_costs, "account_reader", lambda *args: (Info(), "addr"))
    monkeypatch.setattr(report.probation_costs, "_read_account", lambda *args: (fills, funding))
    monkeypatch.setattr(report, "_identity", lambda: (True, "wallet", "b"))
    with pytest.raises(ValueError, match="Wallet changed"):
        report._read((False, "wallet", "a"))
