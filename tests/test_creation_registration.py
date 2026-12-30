"""A scheduled registration may use only the comparison that is still current at commit."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3

from fastapi import HTTPException
import pytest

from forven import data, db, discovery, strategy_creation as creation
from forven.agents import tools_backtesting as tools
from forven.backtesting import register_backtesting_strategy
from forven.strategies import backtest, candidate_checks
from tests.test_creation_declaration import END, _declare, challenge as challenge


@pytest.mark.parametrize("change", [
    "primary", "peer", "registration", "label", "calendar", "funding", "after_reload", "before_commit", "rollback",
])
def test_changed_inputs_exhaust_registration_without_publishing(
    challenge: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: str,
) -> None:
    target, peer = challenge["target"], challenge["peer"]
    monkeypatch.setattr(data, "DATA_DIR", tmp_path / "ohlcv")
    monkeypatch.setattr(data, "get_dataset_source", lambda *args: "declared")
    # The registration includes 30 earlier bars outside the primary's paired frame.
    start = END - discovery.FIT

    def window(asset: str, *args: object, **kwargs: object) -> dict:
        assert getattr(db._KV_WRITE_LOCAL, "connection", None) is None
        return {"start_date": (start + (30 if asset == peer else 0) * discovery.BAR).isoformat(),
                "end_date": (END - discovery.BAR).isoformat()}

    monkeypatch.setattr(candidate_checks, "candidate_window", window)
    plan = _declare(challenge)
    assert plan.experiment.data_digests["registration"] != plan.experiment.data_digests[target]
    report = json.loads(tools._tool_run_backtest(challenge["request"]))
    assert report["ok"]
    original = db.kv_get(plan.key)
    payload = {"name": "Assigned filter", "type": "rule_engine", "symbol": target, "timeframe": "4h",
               "hypothesis_id": plan.hypothesis_id, "params": report["prototype_params"]}
    owner = (creation.CREATION_AGENT_ID, challenge["ref"])
    monkeypatch.setattr("forven.gauntlet.store.create_or_get_workflow", lambda **kw: pytest.fail("stale queue"))
    monkeypatch.setattr("forven.gauntlet.settings.build_settings_snapshot", lambda: {})
    simulate, reload_frames = backtest.backtest_strategy, candidate_checks.registration_frames
    link = creation.link_challenge_registration
    calls = []
    file = data.tail_path(peer, "4h")
    file.parent.mkdir(parents=True, exist_ok=True)
    data.parquet_path(target, "4h").parent.mkdir(parents=True, exist_ok=True)

    def late_reload(*args: object) -> dict:
        assert getattr(db._KV_WRITE_LOCAL, "connection", None) is None
        frames = reload_frames(*args)
        if change == "after_reload" and calls:
            file.touch()
        return frames

    def late_link(task_id: int, strategy_id: str, receipt: dict) -> None:
        link(task_id, strategy_id, receipt)
        assert db.kv_get(plan.key)["registration_preview"]["strategy_id"] == strategy_id
        if change == "rollback":
            raise sqlite3.IntegrityError("simulated failed write")
        if change == "before_commit":
            file.touch()

    def ninth(**kwargs: object) -> dict:
        assert not calls and getattr(db._KV_WRITE_LOCAL, "connection", None) is None
        result = simulate(**kwargs)
        calls.append(kwargs["asset"])
        if change in ("primary", "peer", "registration"):
            market = peer if change == "peer" else target
            bars = challenge["frames"][market].copy()
            when = start - 210 * discovery.BAR if change == "registration" else END - discovery.BAR
            bars.loc[when, "volume"] += 1
            drift.setitem(challenge["frames"], market, bars)
        elif change == "label":
            drift.setattr(data, "get_dataset_source", lambda symbol, tf: "changed" if symbol == peer else "declared")
        elif change == "calendar":
            drift.setattr(candidate_checks, "candidate_window", lambda *a, **kw: {
                **window(*a, **kw), "start_date": (start + discovery.BAR).isoformat(),
            })
        elif change == "funding":
            drift.setattr("forven.api_core.get_settings", lambda: {"market_data_source": "hyperliquid"})
        return result

    monkeypatch.setattr(backtest, "backtest_strategy", ninth)
    monkeypatch.setattr(candidate_checks, "registration_frames", late_reload)
    monkeypatch.setattr(creation, "link_challenge_registration", late_link)
    expected = (pytest.raises(sqlite3.IntegrityError, match="failed write") if change == "rollback"
                else pytest.raises(HTTPException, match="changed"))
    with monkeypatch.context() as drift, expected as refused:
        register_backtesting_strategy(payload, worker_task=owner)
    if change != "rollback":
        assert refused.value.status_code == 409
        assert creation.challenge_stop_reason(plan.task_id) == refused.value.detail
    else:
        assert "could not commit" in creation.challenge_stop_reason(plan.task_id)
    file.unlink(missing_ok=True)
    with pytest.raises(HTTPException, match="already attempted"):
        register_backtesting_strategy(payload, worker_task=owner)
    assert calls == [target]
    saved = db.kv_get(plan.key)
    assert saved["measurement"] == original["measurement"] and saved["plan_digest"] == plan.experiment.digest
    receipt = saved["registration_preview"]
    assert receipt["state"] == "incomplete" and receipt["digest"] and "strategy_id" not in receipt
    assert creation.discovery_provenance(challenge["ref"])["preview_trials"] == 3
    assert creation.observed_selection_end(challenge["ref"]) == END
    with db.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM strategies").fetchone()
        assert not conn.execute("SELECT 1 FROM gauntlet_workflows").fetchone()
        assert conn.execute("SELECT strategy_id FROM agent_tasks WHERE id=?", (plan.task_id,)).fetchone()[0] is None


def test_cached_comparison_requires_consistent_completed_evidence(
    challenge: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = _declare(challenge)
    request, ref = challenge["request"], challenge["ref"]
    report = json.loads(tools._tool_run_backtest(request))
    assert report["ok"]
    clean = db.kv_get(plan.key)
    monkeypatch.setattr(backtest, "backtest_strategy", lambda **kwargs: pytest.fail("repeated comparison"))
    for change in ("digest", "leg", "report"):
        frozen = db.kv_get(plan.key)
        recorded = frozen["measurement"]
        if change == "digest":
            recorded["digest"] = "0" * 64
        elif change == "leg":
            recorded["completed_legs"][0]["observation"]["later"]["net_pct"] = -12345
        else:
            recorded["report"]["markets"][plan.market]["normal"]["proposed"]["later"]["net_pct"] = -12345
            recorded["digest"] = creation.design.fingerprint(recorded["report"])
        db.kv_set(plan.key, frozen)
        assert "trial" in tools._tool_run_backtest(request)
        assert "trial" in creation.declared_registration_error(ref, plan.hypothesis_id)
        db.kv_set(plan.key, clean)
    assert json.loads(tools._tool_run_backtest(request)) == report
    assert creation.discovery_provenance(ref)["preview_trials"] == 2
    assert creation.declared_registration_error(ref, plan.hypothesis_id) is None
    with monkeypatch.context() as drift:
        drift.setattr("forven.api_core.get_settings", lambda: {"market_data_source": "hyperliquid"})
        assert "funding source" in creation.declared_registration_error(ref, plan.hypothesis_id)
    # An earlier declaration lacking a settlement venue still accounts for
    # both rules. It cannot start a ninth preview under today's venue.
    clean["experiment"].pop("funding_source")
    clean["plan_digest"] = creation.design.fingerprint(clean["experiment"])
    db.kv_set(plan.key, clean)
    assert creation.discovery_provenance(ref)["preview_trials"] == 2
    assert "funding source" in creation.declared_registration_error(ref, plan.hypothesis_id)


def test_hourly_sources_cover_only_the_local_reader_and_survive_reordered_keys(
    challenge: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.dataeng import hub
    from forven.strategies.execution_contract import EXECUTION_WARMUP

    monkeypatch.setattr("forven.api_core.get_settings", lambda: {"market_data_source": "hyperliquid"})
    experiment = _declare(challenge).experiment
    assert experiment.funding_source == "hyperliquid"
    symbols = {experiment.market: experiment.market, experiment.peer: experiment.peer, "registration": experiment.market}
    reordered = json.loads(json.dumps({experiment.peer: experiment.peer, **symbols}))
    assert next(iter(reordered)) != next(iter(symbols))
    first = END - discovery.FIT - EXECUTION_WARMUP * discovery.BAR
    asset = experiment.peer.split("/")[0]
    monkeypatch.setattr(hub, "_parquet_has_columns", lambda *args: pytest.fail("Parquet under writer"))
    with db.kv_write_scope() as conn:
        def stamp() -> str:
            return candidate_checks.registration_stamp(conn, experiment, symbols)

        def point(name: str, metric: str, age_ms: int) -> None:
            conn.execute("INSERT INTO market_data_history(asset,metric_type,value,timestamp,timestamp_ms) "
                         "VALUES (?,?,1,?,?)", (name, metric, first.isoformat(), int(first.timestamp() * 1000) - age_ms))

        initial = stamp()
        assert initial == candidate_checks.registration_stamp(conn, experiment, reordered)
        point("OTHER", "funding_rate", 0)
        point(asset, "mark_price", 0)
        point(asset, "open_interest", 3_600_001)
        point(asset, "funding_rate", 3_600_001)
        assert stamp() == initial
        point(asset, "open_interest", 3_600_000)
        with_oi = stamp()
        assert with_oi != initial
        point(asset, "funding_rate", 3_600_000)
        assert stamp() != with_oi
