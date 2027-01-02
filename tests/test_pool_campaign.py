"""Private recorded studies can supply local research evidence, never trading authority."""

import sqlite3
from contextlib import closing
from typing import Any

import pytest

from forven.portfolio import pool_campaign as campaigns
from forven.portfolio import replay, trials
from forven.portfolio.examples import T
from forven.portfolio.history import DAY, Replay
from forven.portfolio.ledger import Conflict
from forven.portfolio.pool_example import rehearsal
from forven.portfolio.schema import install


def launch(
    c: sqlite3.Connection, days: int = 26
) -> tuple[Replay, str, list[campaigns.Receipt]]:
    install(c)
    c.execute("BEGIN IMMEDIATE")
    tape = rehearsal(days)
    plan = trials.protocol(tape)
    control = campaigns.Registration(
        review="fictional",
        manifest=tape.pool.source_manifest,
        recorder="memory",
        scope=plan.policy.scope.key,
        capture_lag_ms=1000,
        sources={k: "fictional" for k in campaigns.REQUIRED},
    )
    with pytest.raises(Conflict, match="incomplete"):
        campaigns.start(c, plan, control.model_copy(update={"sources": {}}), T - 2)
    key = campaigns.start(c, plan, control, T - 2)
    assert campaigns.start(c, plan, control, T - 1) == key
    previous = T
    receipts = []
    for f in tape.frames:
        now = f.batch.snapshot.as_of_ms
        receipts.append(
            campaigns.Receipt(
                trial_id=key,
                recorder="memory",
                manifest=tape.pool.source_manifest,
                frame=f,
                monitored_since_ms=previous,
                observed_ms=now + 401,
                continuous=True,
                explained=True,
                unauthorized=0,
                duplicates=0,
                missed_stops=0,
                unresolved=0,
            )
        )
        previous = now
    return tape, key, receipts


def test_witnessed_26_day_study_and_interrupt_resume_without_regrading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with closing(sqlite3.connect(":memory:")) as c:
        tape, key, records = launch(c)
        for e in records:
            assert campaigns.record(c, e, e.observed_ms)
            assert not campaigns.record(c, e, e.observed_ms + 10)
        with pytest.raises(Conflict, match="recording_input_required"):
            trials.assignment(
                c,
                tape.model_copy(update={"provenance": "prospective"}),
                trials.prepare(trials.protocol(tape)),
                "upload",
                T + 30 * DAY,
            )
        c.commit()
        with pytest.raises(Conflict, match="campaign_open"):
            campaigns.finish(c, key, T + 2 * DAY)

        def interrupt(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("interrupted")

        with monkeypatch.context() as m:
            m.setattr(replay, "simulate", interrupt)
            with pytest.raises(RuntimeError, match="interrupted"):
                campaigns.finish(c, key, T + 28 * DAY)
        result = campaigns.finish(c, key, T + 28 * DAY)
        assert result == campaigns.finish(c, key, T + 29 * DAY)
        assert (
            result["coverage"]["holds"] == []
            and result["coverage"]["distinct_signals"] == 26
        )
        assert "source_unverified" not in result["comparison"]["reasons"]
        assert (
            result["status"] == "review_only"
            and result["comparison"]["benchmark"] == "cash"
        )
        assert (
            not result["activation_allowed"]
            and not result["comparison"]["control_superiority_tested"]
        )
        assert (
            c.execute("SELECT COUNT(*) FROM portfolio_trial_inputs").fetchone()[0] == 1
        )
        assert c.execute("SELECT COUNT(*) FROM pool_orders").fetchone()[0] == 0
        c.execute("UPDATE pool_frames SET digest='changed' WHERE at_ms=?", (T,))
        c.commit()
        with pytest.raises(Conflict, match="corrupt"):
            campaigns.finish(c, key, T + 29 * DAY)


def test_one_primary_rejects_backfill_and_reports_gaps() -> None:
    with closing(sqlite3.connect(":memory:")) as c:
        tape, key, records = launch(c)
        plan = trials.protocol(tape)
        changed = plan.model_copy(update={"late_ms": plan.late_ms + 1})
        with pytest.raises(Conflict, match="primary"):
            trials.register(c, trials.prepare(changed), T - 1)
        a, b = records[:2]
        with pytest.raises(Conflict, match="invalid_prospective"):
            campaigns.record(c, a, T + 5000)
        assert campaigns.record(c, a, a.observed_ms)
        with pytest.raises(Conflict, match="changed"):
            campaigns.record(
                c, a.model_copy(update={"continuous": False}), a.observed_ms
            )
        for e in records[2:]:
            campaigns.record(c, e, e.observed_ms)
        c.commit()
        result = campaigns.finish(c, key, T + 27 * DAY)
        assert result["status"] == "incomplete" and result["comparison"] is None
        assert result["coverage"]["missing"] == [b.frame.batch.snapshot.as_of_ms]
        assert "monitoring_gap" in result["coverage"]["holds"]
        c.execute("BEGIN IMMEDIATE")
        with pytest.raises(Conflict, match="sealed"):
            campaigns.record(c, b, b.observed_ms)


def test_smoke_counts_cannot_clear_a_safety_failure() -> None:
    with closing(sqlite3.connect(":memory:")) as c:
        _, key, records = launch(c)
        records[3] = records[3].model_copy(
            update={"unresolved": 1, "missed_stops": 1, "explained": False}
        )
        for e in records:
            campaigns.record(c, e, e.observed_ms)
        c.commit()
        report = campaigns.finish(c, key, T + 27 * DAY)
        assert report["status"] == "inconclusive"
        assert set(report["coverage"]["holds"]) == {
            "missed_stops",
            "unexplained_difference",
            "unresolved",
        }
        assert "source_unverified" in report["comparison"]["reasons"]
