import sqlite3
from decimal import Decimal

from forven.portfolio.examples import T
from forven.portfolio.pool_example import example
from forven.portfolio.pool_observation import (
    Input,
    compare,
    observed,
    persist,
    summarize,
)
from forven.portfolio.schema import install


def test_full_day_pairs_without_trading_or_changing_owner() -> None:
    c = sqlite3.connect(":memory:")
    install(c)
    c.execute("BEGIN IMMEDIATE")
    records = []
    for hour in range(24):
        at = T + hour * 3_600_000
        b, s = example(Decimal(1000), at=at)
        key = b.snapshot.scope.model_copy(update={"book": "all"}).key
        i = b.intents[0]
        row = {
            "intent_id": "observed",
            "outcome": "skipped",
            "bar_ms": i.bar_ms,
            "strategy_id": i.strategy_id,
            "asset": i.asset,
            "timeframe": i.timeframe,
            "side": i.side,
            "result_revision": i.result_revision,
        }
        frozen = Input(batch=b, settings=s, links={"observed": i.intent_id})
        with observed(frozen):
            record = compare(key, b.batch_id, at, True, [row], b.expected)
            assert record.complete and record.decisions[0].status == "accepted"
            persist(c, record)
            persist(c, record)
            records.append(record)
        if not hour:
            assert compare(key, "x", at, True, [row], b.expected).gaps == (
                "pool_inputs_missing",
            )
            assert not compare(
                "other", "x", at, True, [row], b.expected, frozen=frozen
            ).complete
            assert not compare(
                key, "x", at, True, [dict(row, side="short")], b.expected, frozen=frozen
            ).complete
            assert not compare(
                key, "x", at, False, [], b.expected, frozen=frozen
            ).complete
    assert c.execute("SELECT COUNT(*) FROM pool_observations").fetchone()[0] == 24
    for table in (
        "pool_orders",
        "pool_owners",
        "pool_commands",
        "pool_reviews",
        "pool_legs",
        "pool_lifecycle",
    ):
        assert not c.execute(f"SELECT 1 FROM {table}").fetchone()
    assert summarize(records)["distinct"] == 24
