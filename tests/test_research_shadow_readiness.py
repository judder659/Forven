"""Shadow observations use only the blocked comparison's local input contract."""

from __future__ import annotations

from pathlib import Path
import re

import pytest

from forven import db
from forven.research_missions import (
    declarations, experiment_inputs, experiments, lifecycle, policy, repository as repo, shadow_readiness as readiness,
)
from tests.mission_experiment_candidate import seed_candidate
from tests.mission_helpers import create
from tests.test_data_next_readiness import consumer_index as consumer_index
from tests.test_data_next_readiness import lake_root as lake_root
from tests.test_research_mission_handoff import favorable_lake as favorable_lake


@pytest.fixture(autouse=True)
def shadow(favorable_lake: None, monkeypatch: pytest.MonkeyPatch) -> None:
    for flag in ("PHASE2", "PHASE3", "PORTFOLIO", "PROPOSALS", "PHASE4_SHADOW"):
        monkeypatch.setenv(f"FORVEN_RESEARCH_{flag}", "1")
    monkeypatch.setenv("FORVEN_API_CONTROL_PLANE_ONLY", "1")
    for target in ("socket.socket.connect", "forven.research_missions.dispatch.enqueue",
                   "forven.strategies.backtest.backtest_strategy", "forven.research_missions.experiments.execute"):
        monkeypatch.setattr(target, lambda *a, **kw: pytest.fail("Readiness must stay offline and observational"))


def _blocked(
    *, source: str = "local", failure: str = "data_gap", frozen: bool = False, strategy_id: str | None = None,
) -> str:
    """Persist the receipts of a blocked pair without ever dispatching one."""
    key = create(source=source, strategy_id=strategy_id)["id"]
    now = policy.now()
    if frozen:
        plan = experiments.prepare(market="BTC/USDT", timeframe="4h", source=source, as_of=now)
        plan["declaration"] = declarations.declare(plan)
    with db.get_db_immediate() as conn:
        mission = repo.get(conn, key)
        exp = lifecycle.plan(conn, mission, now)
        if frozen:
            conn.execute(
                "UPDATE research_experiments SET plan_json=?,plan_digest=?,cutoff=?,frozen_at=? WHERE id=?",
                (repo.encode(plan), repo.digest(plan), plan["cutoff"], now, exp["id"]),
            )
        lifecycle.block_experiment(conn, exp, failure)
        conn.execute(
            """INSERT INTO research_attempts
               (id,mission_id,experiment_id,step,attempt_number,dispatch_key,task_id,task_display_id,role,
                status,created_at,updated_at,ended_at,failure_class)
               VALUES(?,?,?,'paired',1,?,?,?,'simulation-agent','blocked',?,?,?,?)""",
            (repo.new_id(), key, exp["id"], repo.new_id(), mission["sequence"], key, now, now, now, failure),
        )
        repo.change(conn, mission, "blocked", "blocked", now, payload={"code": failure})
    return key


def _one() -> dict:
    with db.get_db() as conn:
        conn.execute("PRAGMA query_only=ON")
        [item], cursor = readiness.sample(conn, policy.now())
        assert cursor == 0 and not conn.total_changes and not conn.in_transaction
        assert set(item) == {"code", "version", "key", "fingerprint"}
        assert re.fullmatch("[a-f0-9]{64}", item["fingerprint"])
        return item


@pytest.mark.parametrize("file", ["funding/BTC-USDT/history.parquet", "ohlcv/BTC-USDT/4h.parquet"])
def test_ready_only_with_local_selection_warmup_and_funding(
    lake_root: Path, monkeypatch: pytest.MonkeyPatch, file: str,
) -> None:
    key = _blocked()
    path = lake_root / file
    away = path.rename(path.with_suffix(".away"))
    missing = _one()
    assert missing["key"] == key and missing["code"] == "data_missing"
    away.rename(path)
    ready = _one()
    assert ready["code"] == "data_ready" and ready["fingerprint"] != missing["fingerprint"]
    monkeypatch.setattr(policy, "now", lambda: "2026-12-29T01:32:03+00:00")
    path.touch()
    assert _one() == ready
    with db.get_db() as conn:
        assert repo.get(conn, key)["state"] == "blocked"
        assert not conn.execute("SELECT 1 FROM research_reservations").fetchone()
        assert not conn.execute("SELECT 1 FROM research_evidence").fetchone()


def test_recheck_only_the_latest_matching_blocker_and_page_by_sequence(monkeypatch: pytest.MonkeyPatch) -> None:
    _blocked(source="synthetic")
    _blocked(failure="budget")
    other, first, second = _blocked(), _blocked(), _blocked()
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE research_attempts SET failure_class='other' WHERE mission_id=?", (other,))
        with pytest.raises(ValueError, match="transaction"):
            readiness.sample(conn, policy.now())
    with db.get_db() as conn:
        [a], cursor = readiness.sample(conn, policy.now(), limit=1)
        assert cursor and a["key"] == first
        [b], end = readiness.sample(conn, policy.now(), after=cursor, limit=1)
        assert b["key"] == second and end == 0
        assert readiness.current(conn, first, a["version"])
        assert not readiness.current(conn, first, a["version"] + 1)
        conn.execute("UPDATE research_missions SET state='cancelled' WHERE id=?", (first,))
        assert not readiness.current(conn, first, a["version"])
    with db.get_db() as conn:
        monkeypatch.delenv("FORVEN_RESEARCH_PHASE4_SHADOW")
        assert not readiness.current(conn, second, b["version"])
        assert readiness.sample(conn, policy.now()) == ([], 0)
        monkeypatch.setenv("FORVEN_RESEARCH_PHASE4_SHADOW", "1")
        monkeypatch.setattr(policy, "now", lambda: "2026-12-29T05:00:00+00:00")
        assert not readiness.current(conn, second, b["version"])
        assert readiness.sample(conn, policy.now()) == ([], 0)


def test_policy_change_blocks_before_market_read(monkeypatch: pytest.MonkeyPatch) -> None:
    _blocked()
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {"backtest_include_funding": False})
    monkeypatch.setattr(experiment_inputs, "load_inputs", lambda *_: pytest.fail("read without permission"))
    assert _one()["code"] == "data_unverified"


def test_a_new_seal_cannot_shift_a_frozen_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    _blocked(frozen=True)
    monkeypatch.setattr(
        "forven.research_contract.research_holdout_settings",
        lambda *a, **kw: {"roll": "manual", "cutoff": "2025-01-01"},
    )
    monkeypatch.setattr("forven.strategies.backtest.load_backtest_candles",
                        lambda *a, **kw: pytest.fail("read crossed the current seal"))
    assert _one()["code"] == "data_unverified"


def test_registered_selection_boundary_precedes_market_read(monkeypatch: pytest.MonkeyPatch) -> None:
    with db.get_db_immediate() as conn:
        key = seed_candidate(conn, cutoff="2025-01-01T00:00:00+00:00")
    _blocked(strategy_id=key)
    monkeypatch.setattr(experiment_inputs, "load_inputs", lambda *_: pytest.fail("outside candidate selection"))
    assert _one()["code"] == "data_unverified"


def test_mid_read_change_is_unverified(lake_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _blocked()
    original = experiment_inputs.load_inputs

    def changed(inputs: dict) -> object:
        frame = original(inputs)
        path = lake_root / "ohlcv/BTC-USDT/4h.parquet"
        path.rename(path.with_suffix(".away"))
        return frame

    monkeypatch.setattr(experiment_inputs, "load_inputs", changed)
    assert _one()["code"] == "data_unverified"


def test_frozen_data_cannot_be_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    _blocked(frozen=True)
    assert _one()["code"] == "data_ready"
    monkeypatch.setattr(experiments, "frame_fingerprint", lambda *_: "0" * 64)
    assert _one()["code"] == "data_unverified"


def test_replay_deduplicates_each_change_without_resuming(lake_root: Path) -> None:
    from forven.research_missions import coordination

    key = _blocked()
    path = lake_root / "funding/BTC-USDT/history.parquet"
    away = path.with_suffix(".away")
    for src, dest in ((path, away), (away, path), (path, away)):
        src.rename(dest)
        page = coordination.replay()
        assert coordination.replay() == page
    events = [i for i in page["items"] if i["source"] == "signal" and i["mission_id"] == key]
    assert [i["decision"]["action"] for i in events] == ["hold", "observe", "hold"]
    with db.get_db() as conn:
        assert repo.get(conn, key)["state"] == "blocked"
        assert not conn.execute("SELECT 1 FROM agent_tasks").fetchone()
        assert not conn.execute("SELECT 1 FROM research_reservations").fetchone()


def test_shadow_uses_read_only_pins_and_restores_normal_reader(
    lake_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.dataeng import revisions

    monkeypatch.delenv("FORVEN_REPLAY_READ_ONLY", raising=False)
    _blocked()
    assert _one()["code"] == "data_ready"
    assert not (lake_root / "revisions").exists()
    with revisions.revision_write_lock("BTC/USDT", "4h"):
        # Only the ordinary reader may reenter this publisher lock.
        assert _one()["code"] == "data_unverified"
        inputs = experiment_inputs.resolve_inputs(market="BTC/USDT", timeframe="4h", source="local", as_of=policy.now())
        assert not experiment_inputs.load_inputs(inputs).empty
    assert _one()["code"] == "data_ready"


def test_writer_rejects_replaced_parquet_without_reloading_it(lake_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.research_missions import shadow_signals
    from forven.research_missions.models import MissionError

    _blocked()
    item = _one()
    assert item["code"] == "data_ready"
    monkeypatch.setattr("forven.strategies.backtest.load_backtest_candles",
                        lambda *a, **kw: pytest.fail("market read under the writer"))
    with db.get_db_immediate() as conn:
        assert readiness.unchanged(conn, item)
        assert not readiness.unchanged(conn, dict(item))
    path = lake_root / "ohlcv/BTC-USDT/4h.parquet"
    replacement = path.with_suffix(".replacement")
    replacement.write_bytes(path.read_bytes())
    replacement.replace(path)
    with db.get_db_immediate() as conn:
        assert readiness.current(conn, item["key"], item["version"])
        assert not readiness.unchanged(conn, item)
        with pytest.raises(MissionError) as changed:
            shadow_signals.record_readiness(conn, [item], policy.now())
        assert changed.value.status == 409
        assert not conn.execute("SELECT 1 FROM research_shadow_signals").fetchone()


@pytest.mark.parametrize("store", ["forven:settings:secrets", "forven:settings:api-keys"])
def test_credential_store_blocks_sampling_and_writer_before_settings_read(
    monkeypatch: pytest.MonkeyPatch, store: str,
) -> None:
    _blocked()
    earlier = _one()
    assert earlier["code"] == "data_ready"
    with db.get_db_immediate() as conn:
        conn.execute("INSERT INTO kv(key,value,updated_at) VALUES(?,'{}',?)", (store, policy.now()))
    for name in ("get_settings", "_load_settings_secrets", "_load_api_keys_payload", "decrypt_secret"):
        monkeypatch.setattr(f"forven.api_core.{name}", lambda *a, **kw: pytest.fail("unexpected credential access"))
    assert _one()["code"] == "data_unverified"
    with db.get_db_immediate() as conn:
        assert not readiness.unchanged(conn, earlier)


def test_credential_check_and_settings_share_the_same_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    _blocked()
    resolve = experiment_inputs.resolve_inputs

    def concurrent_save(**kwargs: str) -> dict:
        with db.get_db_immediate() as writer:
            writer.execute("INSERT INTO kv(key,value,updated_at) VALUES('forven:settings:secrets',?,?)",
                           ('{"placeholder":"fixture"}', policy.now()))
        return resolve(**kwargs)

    monkeypatch.setattr(experiment_inputs, "resolve_inputs", concurrent_save)
    monkeypatch.setattr("forven.api_core.decrypt_secret", lambda *a: pytest.fail("opened a concurrently added store"))
    item = _one()
    assert item["code"] == "data_ready"
    with db.get_db_immediate() as conn:
        assert not readiness.unchanged(conn, item)


@pytest.mark.parametrize("rechecked", [True, False])
def test_delayed_delivery_uses_a_fresh_match_or_holds_until_rechecked(
    monkeypatch: pytest.MonkeyPatch, rechecked: bool,
) -> None:
    from forven.research_missions import coordination

    _blocked()
    coordination._sample(None)
    monkeypatch.setattr(policy, "now", lambda: "2026-12-29T01:22:03.000000+00:00")
    if rechecked:
        coordination._sample(None)
    coordination._drain(None)
    event, = [item for item in coordination.status()["items"] if item["source"] == "signal"]
    assert event["decision"]["action"] == ("observe" if rechecked else "hold")
    if not rechecked:
        assert "expired before delivery" in event["decision"]["reason"]
    page = coordination.replay()
    items = [item for item in page["items"] if item["source"] == "signal"]
    assert len(items) == (1 if rechecked else 2)
    assert items[0]["decision"]["action"] == "observe"
    assert page == coordination.replay()
