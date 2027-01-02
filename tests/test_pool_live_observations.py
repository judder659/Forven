"""Exercise the raw transport through an HTTP double, without a network or real keys."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from forven.exchange.pool_live import facts
from forven.exchange.pool_live.transport import Budget, Target, decode
from forven.portfolio.ledger import Conflict
from tests.pool_service import posix_custody
from tests.pool_venue import NOW, TARGET, Venue


def test_complete_isolated_observation_is_opaque_and_canonical() -> None:
    v = Venue()
    v.info.roles()
    cut = v.collector.observe({}, (), NOW - 1000)
    assert cut.view.positions == {"BTC": 0} and cut.view.taker_bps == Decimal("4.5")
    assert (
        cut.view.collateral.capacity(
            TARGET.account.key,
            NOW,
            Decimal(2000),
            cut.view.positions,
            cut.view.marks,
            cut.view.leverage,
        )
        == 2000
    )
    assert (
        TARGET.owner not in cut.model_dump_json()
        and TARGET.agent not in cut.model_dump_json()
    )
    assert all(
        x.get("user", TARGET.owner) == TARGET.owner
        for x in v.logs
        if x["type"] != "userRole"
    )
    assert (
        TARGET.account.key
        != Target(network="mainnet", owner=TARGET.owner, agent=TARGET.agent).account.key
    )
    assert (
        TARGET.account.key
        == Target(
            network="testnet", owner=TARGET.owner, agent="0x" + "33" * 20
        ).account.key
    )
    assert not v.posts
    with pytest.raises(Conflict, match="expired"):
        cut.current(NOW + 1001, 1000)


@pytest.mark.parametrize(
    ("request_type", "value"),
    [
        ("userAbstraction", "unifiedAccount"),
        ("userAbstraction", "portfolioMargin"),
        ("userAbstraction", "default"),
        ("metaAndAssetCtxs", lambda r: [r[0], []]),
        ("activeAssetData", lambda r: {**r, "markPx": "100001"}),
        (
            "activeAssetData",
            lambda r: {**r, "leverage": {"type": "isolated", "value": 1}},
        ),
        ("activeAssetData", lambda r: {**r, "user": TARGET.agent}),
        ("activeAssetData", lambda r: {**r, "maxTradeSzs": [None, None]}),
        (
            "activeAssetData",
            lambda r: {**r, "leverage": {"type": "cross", "value": True}},
        ),
        ("clearinghouseState", lambda r: {**r, "time": NOW + 1}),
        ("clearinghouseState", lambda r: {**r, "assetPositions": None}),
        (
            "clearinghouseState",
            lambda r: {
                **r,
                "marginSummary": {**r["marginSummary"], "totalNtlPos": "1"},
            },
        ),
        ("clearinghouseState", lambda r: {**r, "withdrawable": "3000"}),
        ("clearinghouseState", lambda r: {**r, "crossMaintenanceMarginUsed": "10"}),
        (
            "clearinghouseState",
            lambda r: {**r, "assetPositions": r["assetPositions"] * 2},
        ),
        ("l2Book", lambda r: {**r, "levels": r["levels"][::-1]}),
        ("l2Book", lambda r: {**r, "time": NOW - 1001}),
        ("l2Book", lambda r: {**r, "coin": "DOGE"}),
        (
            "l2Book",
            lambda r: {
                **r,
                "levels": [[{"px": "99999.55", "sz": "2"}], r["levels"][1]],
            },
        ),
        ("userFees", {}),
        ("userRateLimit", None),
        ("frontendOpenOrders", [{}]),
        ("userFunding", [{"time": NOW - 10, "delta": {"type": "deposit"}}]),
        (
            "userNonFundingLedgerUpdates",
            [{"time": NOW - 10, "delta": {"type": "transfer"}}],
        ),
        ("userFillsByTime", [{"time": NOW - 10, "feeToken": "BTC"}]),
    ],
)
def test_missing_or_inconsistent_facts_are_never_flat(
    request_type: str, value: Any
) -> None:
    v = Venue()
    v.net = Decimal(".001")
    v.changes[request_type] = value
    with pytest.raises(Conflict):
        v.collector.observe({}, (), NOW - 100)
    assert not v.posts


def test_drift_and_unknown_owner() -> None:
    v = Venue()
    v.changes["userRole"] = {"role": "user"}
    with pytest.raises(Conflict, match="wrong_agent"):
        v.info.roles()

    def shift(data: Any) -> Any:
        v.net = Decimal(".001")
        return data

    v.changes["clearinghouseState"] = shift
    with pytest.raises(Conflict, match="torn"):
        v.collector.observe({}, (), NOW - 100)


def test_readback_needs_exact_order_status_and_ownership() -> None:
    v = Venue()
    v.net = Decimal(".0002")
    stop = facts.Expected(
        logical="stop-A",
        asset="BTC",
        direction="sell",
        units=".0002",
        limit=82000,
        trigger=92000,
        reduce=True,
    )
    v.record(stop, 72)
    cut = v.collector.observe({stop.cloid: stop}, (stop.cloid,), NOW - 1000)
    assert cut.view.order_oids == {"stop-A": "72"}
    assert cut.view.orders["stop-A"].units == v.net
    assert cut.view.collateral.available == 1980
    v.orders[72]["order"]["triggerPx"] = "92001"
    with pytest.raises(Conflict, match="invalid_stop"):
        v.collector.observe({stop.cloid: stop}, (stop.cloid,), NOW - 1000)
    v.orders[72]["order"]["cloid"] = "0x" + "ff" * 16
    with pytest.raises(Conflict, match="foreign"):
        v.collector.observe({stop.cloid: stop}, (), NOW - 1000)


@pytest.mark.parametrize(
    "edit",
    [
        {"onlyIsolated": True},
        {"marginMode": "noCross"},
        {"isDelisted": True},
        {"growthMode": "enabled"},
        {"szDecimals": 6},
        {"marginTableId": 70},
        {"szDecimals": False},
    ],
)
def test_metadata_pinned_to_exact_venue_route(edit: dict[str, Any]) -> None:
    v = Venue()
    v.meta["universe"][0].update(edit)
    with pytest.raises(Conflict):
        v.collector.observe({}, (), NOW - 100)


def test_equal_timestamp_pagination_and_ambiguity() -> None:
    v = Venue()
    v.fills = [{"time": NOW - i // 300} for i in range(600)]
    assert len(v.info.history("userFillsByTime", NOW - 1, NOW)) == 600
    assert len(v.logs) == 3
    v.fills = [{"time": NOW}] * 500
    with pytest.raises(Conflict, match="history_truncated"):
        v.info.history("userFillsByTime", NOW, NOW)


def test_rate_pressure_and_bad_json() -> None:
    v = Venue()
    budget = Budget(v.clock)
    budget.take(800)
    with pytest.raises(Conflict, match="budget"):
        budget.take(1)
    budget.take(375, urgent=True)
    with pytest.raises(Conflict, match="budget"):
        budget.take(1, urgent=True)
    v.now += 60_000
    budget.take(50)
    v.code = 429
    with pytest.raises(Conflict, match="unverified"):
        v.info.read("clearinghouseState")
    with pytest.raises(Conflict, match="budget"):
        v.info.read("clearinghouseState")
    with pytest.raises(Conflict):
        v.info.read("exchange")
    for value in (b'{"x":1,"x":2}', b'{"x":NaN}', b"\x00"):
        with pytest.raises(Conflict):
            decode(value)


@posix_custody
def test_restart_does_not_restore_venue_capacity(tmp_path: Path) -> None:
    from forven.exchange.pool_live import custody, transport

    v = Venue()
    tmp_path.chmod(0o700)
    path = tmp_path / "requests.json"
    with pytest.raises(FileNotFoundError):
        Budget.reopen(tmp_path, v.clock)
    custody.publish(path, transport.Window())
    b = Budget.reopen(tmp_path, v.clock)
    b.take(775)
    with pytest.raises(Conflict, match="budget"):
        b.take(35, incurred=True)
    b = Budget.reopen(tmp_path, v.clock)
    assert b.room() == 365
    with pytest.raises(Conflict, match="budget"):
        b.take(1)
    b.take(5, urgent=True)
    v.now += 2500
    b.backoff()
    v.now += 58000
    b = Budget.reopen(tmp_path, v.clock)
    assert b.room() == 0
    with pytest.raises(Conflict, match="budget"):
        b.take(1, urgent=True)
    v.now += 2000
    b.take(100)
    v.now -= 1
    b = Budget.reopen(tmp_path, v.clock)
    assert not b.room()
    with pytest.raises(Conflict, match="regression"):
        b.take(1)
    path.write_text("{}")
    with pytest.raises(Conflict, match="budget"):
        Budget.reopen(tmp_path, v.clock)
