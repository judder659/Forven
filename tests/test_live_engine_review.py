"""No orders or venue access. Exercise engine rollovers with disposable profile data."""

import json
from pathlib import Path

import pytest

from forven import api_core, db, engine_provenance, probation
from forven.api_domains import trading
from forven.backtest_api import _persist_backtest_result_row, _write_backtest_result_artifacts
from forven.portfolio import engine_replay as worker, engine_review as review, pool_access as access
from forven.portfolio.models import identity
from forven.strategies import live_revalidation as live, registry
from forven.strategies.builtin.rsi_momentum import RSIMomentumStrategy
from tests.test_promotion_execution_contract import _contract, _live_baseline_fixture

_SUBMIT = api_core.post_backtest_submit
START = "2024-01-01T00:00:00+00:00"
END = "2025-01-01T00:00:00+00:00"
AS_OF = "2025-01-02T00:00:00+00:00"
TRADE = dict(entry_time=START, exit_time=END, entry_price=100, exit_price=101, pnl_pct=0.01, direction="long")
EQUITY = [dict(timestamp=START, equity=10000), dict(timestamp=END, equity=10100)]


def _save(sid: str, rid: str, params: dict, replay: bool, trade: dict = TRADE) -> None:
    contract = _contract(params=params, include_funding=True, leverage=1.0)
    metrics = dict(total_trades=1, total_return_pct=0.01, max_drawdown_pct=0.005, win_rate=1.0, sharpe=1.2,
                   start_date=START, end_date=END, funding_complete=True, funding_applied=True)
    _persist_backtest_result_row(
        result_id=rid, strategy_id=sid, result_type="backtest", symbol="ETH", timeframe="1h",
        start_date=START, end_date=END, metrics={**metrics, "out_of_sample": metrics, "scored_window": "whole"},
        config=dict(whole_window=True, start=START, end=END, as_of=AS_OF, execution_contract=contract,
                    live_engine_replay=replay),
    )
    _write_backtest_result_artifacts(rid, "", [trade], equity_curve=EQUITY)


@pytest.fixture
def pool(forven_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> list[str]:
    registry.discover(include_custom=False)
    monkeypatch.setitem(registry._TYPE_MAP, "rsi_momentum", RSIMomentumStrategy)
    monkeypatch.setattr(registry, "discover", lambda: None)
    monkeypatch.setattr(api_core, "_result_data_dirs", lambda: [str(tmp_path)])
    monkeypatch.setattr(api_core, "_ensure_result_data_dir", lambda: str(tmp_path))
    monkeypatch.setattr(trading, "get_execution_mode", lambda: "live")
    monkeypatch.setattr(trading, "_resolve_exchange_testnet", lambda: True)
    monkeypatch.setattr(trading, "current_account_scope", lambda: "fixture")
    monkeypatch.setattr(access, "equity", lambda conn: 100)
    monkeypatch.setattr(review.book, "read", lambda conn: {"available": True, "exit_health": "monitored"})
    db.kv_set("forven:settings", {"live_allocator": "pool"})
    db.kv_set("daemon_state", {"exchange_account": {
        "account_scope": "fixture", "network": "testnet", "exposure_verified": True, "totalNtlPos": 0,
    }})
    params = {}
    grants = {}
    for _ in range(getattr(request, "param", 2)):
        row, rid = _live_baseline_fixture()
        sid = row["id"]
        params[sid] = json.loads(row["params"])
        _save(sid, rid, params[sid], False)
        with db.get_db() as conn:
            conn.execute("UPDATE strategies SET status=stage WHERE id=?", (sid,))
            probation.record_admission(conn, sid, actor="user", entered_at=db._now(), size=25, bypassed=[], probation=True)
        proof = live.accept_live_execution_baseline(sid, rid, actor="ui", reason="Original approval")
        with db.get_db() as conn:
            event = live._latest_live_admission(conn, sid)
            grants[sid] = dict(scope=access.account(conn), version=access.version(row), stage_at=row["stage_changed_at"],
                               proof="prior", event=event["id"], kind="retained", size_pct=100,
                               baseline=conn.execute("SELECT MAX(id) FROM strategy_events WHERE strategy_id=?", (sid,)).fetchone()[0],
                               contract=identity({**proof["contract"], "result_id": rid}))
    db.kv_set(access.APPROVALS, {**grants, "inactive": {"prior": True}})
    monkeypatch.setattr(engine_provenance, "BACKTEST_ENGINE_VERSION", engine_provenance.BACKTEST_ENGINE_VERSION + 1)

    first_version = engine_provenance.BACKTEST_ENGINE_VERSION

    def submit(body: object, *, live_replay: bool) -> dict:
        assert live_replay and body.whole_window and body.preserve_result
        assert (body.start, body.end, body.as_of) == (START, END, AS_OF)
        assert body.params is None and body.fee_bps == 3 and body.leverage == 1
        rid = body.strategy_id + "-fresh"
        if engine_provenance.BACKTEST_ENGINE_VERSION != first_version:
            rid += f"-{engine_provenance.BACKTEST_ENGINE_VERSION}"
        _save(body.strategy_id, rid, params[body.strategy_id], True)
        return {"status": "succeeded", "result_id": rid}

    monkeypatch.setattr(api_core, "post_backtest_submit", submit)
    return list(grants)


def _ready() -> dict:
    worker.run_pass()
    result = review.overview()
    assert result["review_id"], result
    return result


def test_group_requires_operator_then_renews_once(pool: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient
    from forven.api import app

    client = TestClient(app)
    path = "/api/live/netting/engine-review"
    before = db.kv_get(access.APPROVALS)
    assert [i["status"] for i in review.overview()["items"]] == ["queued"] * 2
    worker.run_pass()
    monkeypatch.setattr(api_core, "post_backtest_submit", lambda *a, **k: pytest.fail("duplicate replay"))
    worker.run_pass()
    result = client.get(path).json()
    assert [i["status"] for i in result["items"]] == ["matched"] * 2, result
    assert db.kv_get(access.APPROVALS) == before
    with db.get_db() as conn, pytest.raises(ValueError, match="approved_contract_changed"):
        access.permission(conn, pool[0])
    payload = {"review_id": result["review_id"], "confirm": "yes"}
    assert client.post(path + "/approve", json=payload).status_code == 409
    payload["confirm"] = review.CONFIRM
    assert client.post(path + "/approve", json=payload).json() == {"approved": 2}
    assert client.post(path + "/approve", json=payload).status_code == 409
    assert not review.overview()["items"]
    assert db.kv_get(access.APPROVALS)["inactive"] == before["inactive"]
    with db.get_db() as conn:
        for sid in pool:
            assert access.permission(conn, sid) == (None, 1.0, None)
            grant = access.kv(conn, access.APPROVALS)[sid]
            assert {k for k in grant if grant[k] != before[sid][k]} == {"proof", "contract", "baseline"}
            assert live.accepted_live_baseline(conn, {"id": sid, "stage": "live_graduated"})["result_id"] == sid + "-fresh"


def test_next_upgrade_uses_last_approved_replay_and_needs_a_new_decision(
    pool: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _ready()
    assert review.approve(first["review_id"], review.CONFIRM) == len(pool)
    grants = db.kv_get(access.APPROVALS)
    monkeypatch.setattr(engine_provenance, "BACKTEST_ENGINE_VERSION", first["engine_version"] + 1)
    second = _ready()
    assert second["review_id"] != first["review_id"]
    assert all(i["previous_version"] == first["engine_version"]
               and i["previous_result_id"] == i["strategy_id"] + "-fresh" for i in second["items"])
    with pytest.raises(live.StaleReviewError):
        review.approve(first["review_id"], review.CONFIRM)
    assert db.kv_get(access.APPROVALS) == grants
    assert review.approve(second["review_id"], review.CONFIRM) == len(pool)
    assert not review.overview()["items"]


def test_unknown_worker_errors_are_private(pool: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise ValueError("private runtime details")

    monkeypatch.setattr(api_core, "post_backtest_submit", fail)
    assert worker.run_pass() == len(pool)
    result = review.overview()
    assert not result["review_id"]
    assert all(i["status"] == "held" and "private" not in i["reason"] for i in result["items"])


@pytest.mark.parametrize("fault", ["account", "trade", "report", "settings", "lock", "halt", "grant", "version"])
def test_stale_member_rolls_back_the_whole_review(pool: list[str], fault: str, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _ready()
    sid = pool[-1]
    if fault == "account":
        monkeypatch.setattr(trading, "current_account_scope", lambda: "another")
    elif fault == "trade":
        _write_backtest_result_artifacts(sid + "-fresh", "", [{**TRADE, "pnl_pct": 0.02}])
    elif fault == "report":
        with db.get_db() as conn:
            conn.execute("UPDATE backtest_results SET deleted_at='removed' WHERE result_id=?", (sid + "-fresh",))
    elif fault == "settings":
        db.kv_set("forven:settings", {"live_allocator": "pool", "live_pool_max_trade_risk_pct": 0.2})
    elif fault == "lock":
        with db.get_db() as conn:
            conn.execute("UPDATE strategy_probation SET size_locked=1 WHERE strategy_id=?", (sid,))
    elif fault == "halt":
        db.kv_set("kill_switch_enabled", True)
    elif fault == "grant":
        grants = db.kv_get(access.APPROVALS)
        grants[sid]["proof"] = "changed"
        db.kv_set(access.APPROVALS, grants)
    else:
        monkeypatch.setattr(engine_provenance, "BACKTEST_ENGINE_VERSION", engine_provenance.BACKTEST_ENGINE_VERSION + 1)
    before = db.kv_get(access.APPROVALS)
    with pytest.raises(ValueError):
        review.approve(result["review_id"], review.CONFIRM)
    assert before == db.kv_get(access.APPROVALS)
    with db.get_db() as conn:
        assert all(live.accepted_live_baseline(conn, {"id": s, "stage": "live_graduated"})["result_id"] == s + "-baseline"
                   for s in pool)


def test_changed_trades_excluded_and_retry_bound_to_attempt(pool: list[str]) -> None:
    _write_backtest_result_artifacts(pool[0] + "-baseline", "", [{**TRADE, "entry_price": 95}])
    result = _ready()
    held, matched = result["items"]
    assert held["status"] == "held" and "trades differ" in held["reason"]
    assert matched["status"] == "matched"
    assert review.approve(result["review_id"], review.CONFIRM) == 1
    worker.retry(held["strategy_id"], held["attempt"])
    with pytest.raises(ValueError):
        worker.retry(held["strategy_id"], held["attempt"])
    assert review.overview()["items"][0]["status"] == "queued"


def test_failure_after_renewal_rolls_back_grants_and_events(pool: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    result = _ready()
    before = db.kv_get(access.APPROVALS)
    permission = access.permission

    def fail_last(conn: object, sid: str) -> tuple:
        assert permission(conn, sid) == (None, 1.0, None)
        if sid == pool[-1]:
            raise ValueError("permission unavailable")
        return None, 1.0, None

    monkeypatch.setattr(access, "permission", fail_last)
    with pytest.raises(ValueError, match="permission unavailable"):
        review.approve(result["review_id"], review.CONFIRM)
    assert db.kv_get(access.APPROVALS) == before
    assert review.overview()["review_id"] == result["review_id"]


def test_interrupted_replay_and_local_notice(pool: list[str]) -> None:
    item = review.overview()["items"][0]
    with db.get_db() as conn:
        source = review.candidates(conn)[item["strategy_id"]]["source"]
    claim = worker._claim(pool[0], source)
    assert claim and worker._claim(pool[0], source) is None
    db.kv_set(review.queue_key(), {pool[0]: {**claim, "owner_pid": -1}})
    result = _ready()
    with db.get_db() as conn:
        alerts = conn.execute("SELECT status,delivery_mode FROM notifications WHERE event_type='live_engine_review'").fetchall()
        assert [tuple(r) for r in alerts] == [("stored", "app_only")]
    review.approve(result["review_id"], review.CONFIRM)
    with db.get_db() as conn:
        assert conn.execute("SELECT status FROM notifications WHERE event_type='live_engine_review'").fetchone()[0] == "acknowledged"


def test_no_replay_for_paper_slots_trials_or_current_engine(pool: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    db.kv_set("forven:settings", {"live_allocator": "slots"})
    assert review.overview()["items"] == []
    db.kv_set("forven:settings", {"live_allocator": "pool"})
    grants = db.kv_get(access.APPROVALS)
    grants[pool[1]]["kind"] = "trial"
    db.kv_set(access.APPROVALS, grants)
    assert [i["strategy_id"] for i in review.overview()["items"]] == [pool[0]]
    monkeypatch.setattr(engine_provenance, "BACKTEST_ENGINE_VERSION", engine_provenance.BACKTEST_ENGINE_VERSION - 1)
    assert review.overview()["items"] == []


def test_scheduler_upgrade_and_replay_dispatch(pool: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from forven import scheduler
    from forven.runtime_stack import configure_scheduler

    scheduler.seed_forven_jobs()
    with db.get_db() as conn:
        conn.execute("DELETE FROM scheduler_jobs WHERE id='forven-live-engine-replay'")
        conn.execute("UPDATE scheduler_jobs SET enabled=0 WHERE id='forven-weekly-review'")
    scheduler.reconcile_forven_jobs()
    with db.get_db() as conn:
        assert conn.execute("SELECT enabled FROM scheduler_jobs WHERE id='forven-weekly-review'").fetchone()[0] == 0
        job = dict(conn.execute("SELECT * FROM scheduler_jobs WHERE id='forven-live-engine-replay'").fetchone())
    assert scheduler._should_run_scheduler_job_in_background(job)
    monkeypatch.setattr(scheduler, "_replay_live_engine", None)
    monkeypatch.setattr(scheduler, "_refresh_live_attribution", None)
    monkeypatch.setattr(scheduler, "_after_backup", None)
    assert asyncio.run(scheduler.run_job(job))[0] == "error"
    assert not review.overview()["review_id"]
    configure_scheduler()
    assert asyncio.run(scheduler.run_job(job)) == ("ok", "2 live engine replays completed")
    assert review.overview()["review_id"]
    scheduler.enable_job(job["id"], False)
    scheduler.seed_forven_jobs()
    with db.get_db() as conn:
        assert conn.execute("SELECT enabled FROM scheduler_jobs WHERE id=?", (job["id"],)).fetchone()[0] == 0


def test_manual_scheduler_run_registers_the_replay_worker(pool: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from forven import scheduler
    from forven.cli import cli

    scheduler.seed_forven_jobs()
    monkeypatch.setattr(scheduler, "_replay_live_engine", None)
    monkeypatch.setattr(scheduler, "_refresh_live_attribution", None)
    monkeypatch.setattr(scheduler, "_after_backup", None)
    before = db.kv_get(access.APPROVALS)
    outcome = CliRunner().invoke(cli, ["scheduler", "run", "forven-live-engine-replay"])
    assert outcome.exit_code == 0, outcome.output
    assert "Job completed: 2 live engine replays completed" in outcome.output
    assert review.overview()["review_id"]
    assert db.kv_get(access.APPROVALS) == before


def test_scheduler_uses_regular_report_writer_without_publishing(pool: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.strategies import backtest

    def compute(**kwargs: object) -> dict:
        assert kwargs["sync_strategy_state"] is False
        assert kwargs["whole_window"] is True
        assert kwargs["as_of"] == AS_OF
        with db.get_db() as conn:
            baseline = review._report(conn, kwargs["strategy_id"], kwargs["strategy_id"] + "-baseline")
        metrics = json.loads(baseline["metrics_json"])
        metrics["execution_contract"] = _contract(params=kwargs["params"], include_funding=True, leverage=1.0)
        return {"metrics": metrics, "trades": [TRADE], "equity_curve": EQUITY, "start_date": START, "end_date": END}

    monkeypatch.setattr(api_core, "post_backtest_submit", _SUBMIT)
    monkeypatch.setattr(api_core, "_build_backtest_chart_context_payload", lambda **kwargs: None)
    monkeypatch.setattr(api_core, "publish_committed_result", lambda *a, **k: pytest.fail("published"))
    monkeypatch.setattr(api_core, "_backfill_strategy_type_from_context", lambda **kwargs: pytest.fail("backfill"))
    monkeypatch.setattr(backtest, "backtest_strategy", compute)
    before = db.kv_get(access.APPROVALS)
    result = _ready()
    assert len(result["items"]) == len(pool)
    assert all(i["status"] == "matched" for i in result["items"])
    assert db.kv_get(access.APPROVALS) == before


def test_held_back_window_is_never_submitted(pool: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime
    from forven import research_contract

    monkeypatch.setattr(research_contract, "research_read_cutoff", lambda: datetime.fromisoformat(END))
    monkeypatch.setattr(api_core, "post_backtest_submit", lambda *a, **k: pytest.fail("read a held-back window"))
    assert worker.run_pass() == len(pool)
    report = review.overview()
    assert not report["review_id"]
    assert all(i["status"] == "held" and "held-back" in i["reason"] for i in report["items"])


@pytest.mark.parametrize("change", ["funding", "dates", "warning", "performance", "coverage"])
def test_inconsistent_evidence_is_excluded_from_the_group(
    pool: list[str], monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    submit = api_core.post_backtest_submit

    def changed(body: object, *, live_replay: bool) -> dict:
        result = submit(body, live_replay=live_replay)
        if body.strategy_id == pool[0]:
            with db.get_db() as conn:
                row = review._report(conn, body.strategy_id, result["result_id"])
                cfg, metrics = json.loads(row["config_json"]), json.loads(row["metrics_json"])
                if change == "funding":
                    metrics["funding_complete"] = False
                elif change == "dates":
                    cfg["start"] = END
                elif change == "warning":
                    cfg["warnings"] = ["New execution warning"]
                elif change == "performance":
                    metrics["sharpe"] = metrics["out_of_sample"]["sharpe"] = 0.9
                else:
                    metrics["open_interest_coverage_pct"] = 50
                conn.execute("UPDATE backtest_results SET config_json=?, metrics_json=? WHERE result_id=?",
                             (json.dumps(cfg), json.dumps(metrics), result["result_id"]))
        return result

    monkeypatch.setattr(api_core, "post_backtest_submit", changed)
    result = _ready()
    assert [i["status"] for i in result["items"]] == ["held", "matched"]


@pytest.mark.parametrize("pool", [37], indirect=True)
def test_full_roster_can_be_renewed_in_one_decision(pool: list[str]) -> None:
    before = db.kv_get(access.APPROVALS)
    result = _ready()
    assert len(result["items"]) == len(pool) == 37
    assert all(i["status"] == "matched" for i in result["items"])
    assert db.kv_get(access.APPROVALS) == before
    assert review.approve(result["review_id"], review.CONFIRM) == 37
    receipt = db.kv_get(access.APPROVALS + ":renewal:" + result["review_id"])
    assert set(receipt["changes"]) == set(pool)
    assert not review.overview()["items"]
