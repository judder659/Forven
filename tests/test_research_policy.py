"""Isolated policy rehearsal. No real providers, agents, scheduler or credentials."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3

from pydantic import ValidationError
import pytest

from forven import db, system_pause
from forven.research_missions import ledger, policy, research_policy as rp, research_routes
from forven.research_missions.models import MissionError


START = datetime(2026, 12, 27, 23, 58, tzinfo=timezone.utc)  # Sunday
FLAGS = ("FORVEN_RESEARCH_MISSIONS", "FORVEN_RESEARCH_PHASE2", "FORVEN_RESEARCH_PHASE3",
         "FORVEN_RESEARCH_PORTFOLIO", "FORVEN_RESEARCH_PROPOSALS", "FORVEN_RESEARCH_PHASE4_SHADOW",
         "FORVEN_RESEARCH_PHASE4", "FORVEN_API_CONTROL_PLANE_ONLY")


def _time(seconds: int = 0) -> str:
    return (START + timedelta(seconds=seconds)).isoformat(timespec="microseconds")


@pytest.fixture
def rehearsal(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    for flag in FLAGS:
        monkeypatch.setenv(flag, "1")
    monkeypatch.setenv("FORVEN_ALLOW_MAINNET", "0")
    monkeypatch.setenv("FORVEN_ALLOW_PROPR_LIVE", "0")
    monkeypatch.setenv("FORVEN_EXECUTION_MODE", "paper")
    monkeypatch.setattr("socket.socket.connect", lambda *a, **kw: pytest.fail("Unexpected network request"))
    clock = [0]
    monkeypatch.setattr(policy, "now", lambda: _time(clock[0]))
    with db.get_db_immediate() as conn:
        rp.install_schema(conn)
        research_routes.install_schema(conn)
    return clock


@pytest.fixture
def auto(rehearsal: list[int]) -> list[int]:
    system_pause.set_system_mode("auto")
    return rehearsal


def _change(version: int = 0, mode: str = "autonomous", **fields: object) -> rp.Change:
    if mode in ("stopped", "directed"):
        return rp.Change(expected_version=version, mode=mode)
    grant = {"expires_at": _time(604800), "scopes": ["synthetic", "paper_gap", "queue_replay"],
             "max_experiments": 4, "concurrency": 1, "daily_tokens": 32, "weekly_tokens": 48, **fields}
    return rp.Change(expected_version=version, mode=mode, grant=grant)


def _write(version: int = 0, mode: str = "autonomous", **fields: object) -> dict:
    with db.get_db_immediate() as conn:
        return rp.change(conn, _change(version, mode, **fields))


def _read() -> dict:
    with db.get_db() as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        result = rp.status(conn)
        assert conn.total_changes == 0
        return result


def _claim(key: str, version: int = 1, source: int = 0, scope: str = "synthetic") -> bool:
    with db.get_db_immediate() as conn:
        return rp.reserve(conn, version, mode="autonomous", scope=scope, decision_id=key, source_at=_time(source))


def _release(key: str) -> bool:
    with db.get_db_immediate() as conn:
        return rp.release(conn, key)


def test_default_read_only_and_legacy_owner(rehearsal: list[int]) -> None:
    result = _read()
    assert result["mode"] == result["effective_mode"] == "directed"
    assert result["grant"] is result["grant_id"] is result["starts_at"] is None
    assert result["version"] == 0
    assert result["system_mode"] == "manual" and result["system_hold"]
    assert result["legacy"]["owner"] == "legacy"
    with db.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM research_policy_versions").fetchone()
        assert not conn.execute("SELECT 1 FROM agent_tasks").fetchone()
        with pytest.raises(MissionError):
            rp.require(conn, 0, mode="directed")
        with pytest.raises(RuntimeError):
            rp.change(conn, _change())
        with pytest.raises(RuntimeError):
            rp.reserve(conn, 0, mode="autonomous", scope="synthetic", decision_id="one", source_at=_time())


@pytest.mark.parametrize("flag,value", [
    *((key, "0") for key in FLAGS),
    ("FORVEN_ALLOW_MAINNET", "1"), ("FORVEN_ALLOW_PROPR_LIVE", "1"), ("FORVEN_HOME", "relative"),
])
def test_rollback_denies_every_effect_but_preserves_release(
    auto: list[int], monkeypatch: pytest.MonkeyPatch, flag: str, value: str,
) -> None:
    _write()
    assert _claim("one")
    with monkeypatch.context() as disabled:
        disabled.setenv(flag, value)
        assert not rp.enabled()
        with pytest.raises(MissionError):
            _read()
        with pytest.raises(MissionError):
            _claim("two")
        with pytest.raises(MissionError):
            _write(1)
        assert _release("one")
    assert _read()["used_experiments"] == 1


@pytest.mark.parametrize("changes", [
    {"expires_at": "2026-12-28T23:00:00"}, {"scopes": []}, {"scopes": ["paper_gap", "paper_gap"]},
    {"scopes": ["trading"]}, {"destinations": ["somewhere"]}, {"allowed_models": ["any"]},
    {"max_experiments": True}, {"concurrency": 0}, {"concurrency": 5}, {"daily_tokens": 49},
    {"daily_microusd": 1}, {"planning_daily_microusd": 1}, {"extra": True},
])
def test_grant_is_strict(changes: dict) -> None:
    with pytest.raises(ValidationError):
        _change(**changes)


def test_bound_expiry_mode_and_scope(auto: list[int]) -> None:
    for expiry in (_time(), _time(30 * 86400 + 1)):
        with pytest.raises(MissionError, match="30 days"):
            _write(expires_at=expiry)
    with pytest.raises(ValidationError):
        rp.Change(expected_version=0, mode="assisted")
    with pytest.raises(ValidationError):
        rp.Change(expected_version=0, mode="stopped", grant=_change().grant)
    first = _write(mode="assisted", expires_at="2026-12-28T01:00:00+01:00")
    assert first["grant"]["expires_at"] == _time(120)
    assert first["grant_id"] and first["digest"]
    assert first["mode"] == first["effective_mode"] == "assisted"
    assert first["grant"]["planning_daily_microusd"] == 0
    assert first["grant"]["allowed_models"] == [] and first["grant"]["destinations"] == ["local"]
    with db.get_db() as conn:
        assert rp.require(conn, 1, mode="assisted", scope="queue_replay", source_at=_time()) == first
        for args in ({"scope": "live"}, {"scope": "research"}, {"source_at": _time(-1)},
                     {"source_at": _time(1)}, {"source_at": "unknown"}):
            with pytest.raises(MissionError):
                rp.require(conn, 1, mode="assisted", **args)
        with pytest.raises(MissionError):
            rp.require(conn, 1, mode="autonomous")
    auto[0] = 120
    assert "expired" in _read()["reason"]
    with pytest.raises(MissionError, match="expired"), db.get_db() as conn:
        rp.require(conn, 1, mode="assisted")
    stop = _write(1, "stopped")
    assert stop["mode"] == stop["effective_mode"] == "stopped"
    assert stop["revoked_grant_id"] == first["grant_id"] and stop["revoked_at"] == _time(120)
    assert _write(2, "directed")["grant"] is None


@pytest.mark.parametrize("mode", ["manual", "semi_auto"])
def test_restoring_full_auto_does_not_revive_permission(auto: list[int], mode: str) -> None:
    _write()
    system_pause.set_system_mode(mode)
    assert _read()["effective_mode"] == "stopped"
    with pytest.raises(MissionError, match="Full Auto"):
        _claim("one")
    assisted = _write(1, "assisted")
    assert assisted["mode"] == "assisted" and assisted["effective_mode"] == "stopped"
    system_pause.set_system_mode("auto")
    with pytest.raises(MissionError, match="System controls changed"), db.get_db() as conn:
        rp.require(conn, 2, mode="assisted")
    auto[0] = 2
    renewed = _write(2)
    assert renewed["effective_mode"] == "autonomous"
    with pytest.raises(MissionError, match="outside"):
        _claim("one", 3)
    assert _claim("two", 3, source=2)


@pytest.mark.parametrize("pause", ["set_system_paused", "set_generation_paused"])
def test_pause_between_decision_and_effect(auto: list[int], pause: str) -> None:
    _write()
    assert _claim("one")
    update = getattr(system_pause, pause)
    update(True)
    with pytest.raises(MissionError, match="paused|Full Auto"):
        _claim("one")
    update(False)
    with pytest.raises(MissionError, match="System controls changed"):
        _claim("one")
    assert _release("one")


def test_unverified_system_mode_does_not_default_to_auto(auto: list[int]) -> None:
    _write()
    for value in ('{"system_mode":"auto","paused":false}', 'invalid', '{"system_mode":"auto","paused":0}'):
        with db.get_db_immediate() as conn:
            conn.execute("UPDATE kv SET value=? WHERE key='system_state'", (value,))
        assert _read()["system_mode"] == "unknown"
        with pytest.raises(MissionError):
            _claim("one")
    assert _write(1, "stopped")["version"] == 2


def test_one_revision_and_one_last_slot_under_competition(auto: list[int]) -> None:
    def update(_: int) -> int:
        try:
            return _write()["version"]
        except MissionError:
            return 0

    def admit(key: str) -> bool:
        try:
            return _claim(key)
        except MissionError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(update, (0, 1))) == [0, 1]
        assert sorted(pool.map(admit, ("one", "two"))) == [False, True]
    assert _read()["active_experiments"] == _read()["used_experiments"] == 1


def test_release_is_idempotent_and_does_not_refund_experiments(auto: list[int]) -> None:
    _write(max_experiments=1)
    assert _claim("one")
    assert not _claim("one")
    with pytest.raises(MissionError, match="already"):
        _claim("one", scope="paper_gap")
    assert _release("one") and not _release("one")
    with pytest.raises(MissionError, match="already"):
        _claim("one")
    with pytest.raises(MissionError, match="remaining"):
        _claim("two")
    with db.get_db_immediate() as conn:
        for sql in ("UPDATE research_grant_usage SET tokens=0", "DELETE FROM research_grant_usage",
                    "UPDATE research_policy_versions SET version=20", "DELETE FROM research_policy_versions"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql)


def test_superseding_grant_cannot_clear_outstanding_work_or_utc_usage(auto: list[int]) -> None:
    _write()
    assert _claim("one")
    auto[0] = 120
    _write(1, "stopped")
    _write(2, daily_tokens=16)
    with pytest.raises(MissionError, match="slots"):
        _claim("two", 3, 120)
    assert _release("one")
    with pytest.raises(MissionError, match="daily"):
        _claim("two", 3, 120)
    assert _claim("zero-cost", 3, 120, "paper_gap")
    assert _release("zero-cost")
    with db.get_db() as conn:
        assert rp.usage(conn)["tokens"] == ledger.FIXTURE_TOKENS


def test_monday_midnight_and_daily_limits_are_independent(auto: list[int]) -> None:
    _write(max_experiments=10, daily_tokens=16, weekly_tokens=32)
    assert _claim("sunday") and _release("sunday")
    with pytest.raises(MissionError, match="daily"):
        _claim("another", scope="queue_replay")
    auto[0] = 120
    assert _claim("monday", source=120, scope="queue_replay") and _release("monday")
    auto[0] += 86400
    assert _claim("tuesday", source=auto[0]) and _release("tuesday")
    auto[0] += 86400
    with pytest.raises(MissionError, match="weekly"):
        _claim("wednesday", source=auto[0])


def test_planner_and_mission_share_budget_and_unknown_holds(auto: list[int], monkeypatch: pytest.MonkeyPatch) -> None:
    _write()
    with db.get_db() as conn:
        usage = research_routes.usage(conn)
    monkeypatch.setattr(research_routes, "usage", lambda *a, **kw: usage)
    usage["reserved_tokens"] = 17
    with pytest.raises(MissionError, match="daily"):
        _claim("one")
    usage["reserved_tokens"] = 0
    usage["unresolved"] = 1
    with pytest.raises(MissionError, match="Reconcile"):
        _claim("one")
    usage["unresolved"] = 0
    usage["settled_tokens"] = 16
    assert _claim("one")
