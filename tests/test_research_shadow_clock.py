"""Exercise only the isolated shadow runner, with no runtime scheduler or provider."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import sys

import pytest

from forven import db
from forven.research_missions import coordination, policy, shadow_clock as clock
from forven.work_budget import remaining_time


FLAG = "FORVEN_RESEARCH_SHADOW_CLOCK"
START = datetime(2026, 12, 27, 23, 58, 0, tzinfo=timezone.utc)


def _stamp(seconds: int) -> str:
    return (START + timedelta(seconds=seconds)).isoformat(timespec="microseconds")


@pytest.fixture
def seconds(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    for key in (FLAG, "FORVEN_RESEARCH_PHASE4_SHADOW", "FORVEN_RESEARCH_PHASE3", "FORVEN_RESEARCH_PHASE2",
                "FORVEN_RESEARCH_MISSIONS", "FORVEN_RESEARCH_PROPOSALS", "FORVEN_RESEARCH_PORTFOLIO",
                "FORVEN_API_CONTROL_PLANE_ONLY"):
        monkeypatch.setenv(key, "1")
    monkeypatch.setenv("FORVEN_EXECUTION_MODE", "paper")
    monkeypatch.setenv("FORVEN_ALLOW_MAINNET", "0")
    monkeypatch.setenv("FORVEN_ALLOW_PROPR_LIVE", "0")
    offset = [0]
    monkeypatch.setattr(policy, "now", lambda: _stamp(offset[0]))
    return offset


def _status() -> dict:
    with db.get_db() as conn:
        conn.execute("PRAGMA query_only=ON")
        return clock.status(conn)


def test_require_opt_in_existing_separate_profile_and_all_prior_gates(
    seconds: list[int], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _status() == {"enabled": True, "last_check": None, "last_result": None, "next_check": None}
    for key, value in ((FLAG, "0"), ("FORVEN_RESEARCH_PHASE4_SHADOW", "0"), ("FORVEN_RESEARCH_PROPOSALS", "0"),
                       ("FORVEN_API_CONTROL_PLANE_ONLY", "0"), ("FORVEN_ALLOW_MAINNET", "1"),
                       ("FORVEN_ALLOW_PROPR_LIVE", "1"), ("FORVEN_HOME", ""), ("FORVEN_HOME", "relative"),
                       ("FORVEN_HOME", str(tmp_path / "missing"))):
        with monkeypatch.context() as off:
            off.setenv(key, value)
            assert clock.tick() == "off"
            assert _status()["enabled"] is False
    with monkeypatch.context() as other:
        other.setattr(db, "FORVEN_DB", tmp_path / "different.db")
        assert clock.tick() == "off"
        assert not db.FORVEN_DB.exists()
    assert not (tmp_path / "missing").exists()
    assert _status()["last_check"] is None


def test_single_durable_claim_under_competition_and_restart(seconds: list[int], monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []

    def replay(token: str) -> None:
        with db.get_db_immediate() as conn:
            assert clock.claim_current(conn, token)
            assert not clock.claim_current(conn, "other")
        assert 0 < remaining_time(60) <= 30
        assert _status()["last_result"] == "running"
        seen.append(token)

    monkeypatch.setattr(coordination, "scheduled_replay", replay)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: clock.tick(), range(2))) == ["checked", "waiting"]
    assert _status() == {"enabled": True, "last_check": _stamp(0), "last_result": "checked", "next_check": _stamp(300)}
    with db.get_db() as conn:
        assert not clock.claim_current(conn, seen[0])
    seconds[0] = 299
    assert clock.main(["--once"]) == 0
    assert len(seen) == 1
    seconds[0] = 300
    assert clock.tick() == "checked"
    assert len(set(seen)) == 2


def test_crash_readback_and_recovery_without_catchup(seconds: list[int], monkeypatch: pytest.MonkeyPatch) -> None:
    with db.get_db_immediate() as conn:
        token, _ = clock._claim(conn)
    seconds[0] = clock.LEASE_SECONDS
    assert _status()["last_result"] == "failed"
    with db.get_db() as conn:
        assert not clock.claim_current(conn, token)
        assert conn.execute("SELECT result FROM research_shadow_clock").fetchone()[0] == "running"
    assert clock.tick() == "waiting"
    seen = []
    monkeypatch.setattr(coordination, "scheduled_replay", seen.append)
    seconds[0] = 3_600
    assert clock.tick() == "checked"
    assert clock.tick() == "waiting"
    assert _status()["next_check"] == _stamp(3_900)
    assert len(seen) == 1 and token != seen[0]


def test_late_owner_cannot_acknowledge_successor(seconds: list[int], monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(token: str) -> None:
        seconds[0] += 300
        with db.get_db_immediate() as conn:
            other, _ = clock._claim(conn)
            assert not clock.claim_current(conn, token) and clock.claim_current(conn, other)

    monkeypatch.setattr(coordination, "scheduled_replay", slow)
    assert clock.tick() == "failed"
    assert _status()["last_result"] == "running"
    assert _status()["last_check"] == _stamp(300)


def test_revocation_mid_pass_prevents_success(seconds: list[int], monkeypatch: pytest.MonkeyPatch) -> None:
    def revoke(token: str) -> None:
        monkeypatch.setenv(FLAG, "0")
        with db.get_db() as conn:
            assert not clock.claim_current(conn, token)

    monkeypatch.setattr(coordination, "scheduled_replay", revoke)
    assert clock.tick() == "off"
    seconds[0] += 30
    assert _status()["last_result"] == "failed"
    assert clock.main(["--once"]) == 2


def test_failed_tick_is_throttled_and_private(
    seconds: list[int], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def unavailable(token: str) -> None:
        raise RuntimeError("PRIVATE SOURCE CONTENT")

    monkeypatch.setattr(coordination, "scheduled_replay", unavailable)
    assert clock.main(["--once"]) == 1
    result = capsys.readouterr()
    assert "failed" in result.err and "PRIVATE" not in result.err + result.out
    assert _status()["last_result"] == "failed"
    assert clock.tick() == "waiting"


def test_loop_sleeps_even_on_storage_failure_and_stops_on_disable(
    seconds: list[int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    with db.get_db_immediate() as conn:
        conn.execute("DROP TABLE research_shadow_clock")
    waits = []

    def wait(delay: float) -> None:
        waits.append(delay)
        monkeypatch.setenv(FLAG, "0")

    monkeypatch.setattr(clock.time, "sleep", wait)
    assert clock.main([]) == 2
    assert waits == [300]
    assert _status()["enabled"] is False


def _once(home: Path, profile: Path) -> subprocess.CompletedProcess[str]:
    allowed = ("PATH", "SYSTEMROOT", "WINDIR", "LANG", "TEMP", "TMPDIR", "TMP", "FORVEN_EXECUTION_MODE",
               "FORVEN_ALLOW_MAINNET", "FORVEN_ALLOW_PROPR_LIVE", "FORVEN_API_CONTROL_PLANE_ONLY",
               "FORVEN_RESEARCH_MISSIONS", "FORVEN_RESEARCH_PHASE2", "FORVEN_RESEARCH_PHASE3",
               "FORVEN_RESEARCH_PORTFOLIO", "FORVEN_RESEARCH_PROPOSALS", "FORVEN_RESEARCH_PHASE4_SHADOW")
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), FORVEN_HOME=str(profile),
               FORVEN_DATA_DIR=str(home / "market"), FORVEN_REPO_RESULTS_DIR=str(home / "results"),
               FORVEN_RESEARCH_SHADOW_CLOCK="1")
    return subprocess.run(
        [sys.executable, "-m", "forven.research_missions.shadow_clock", "--once"],
        env=env, timeout=30, capture_output=True, text=True, check=False,
    )


def test_disabled_command_never_imports_legacy_profile(tmp_path: Path) -> None:
    home = tmp_path / "empty"
    legacy = home / ".juddex"
    legacy.mkdir(parents=True)
    (legacy / "forven.db").touch()
    result = _once(home, legacy)
    assert result.returncode == 2, result.stderr
    assert not (home / ".forven").exists()


def test_real_once_recovers_missed_event_without_task_or_second_effect(
    seconds: list[int], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.mission_helpers import create, scalar

    # The separate runner uses its own real UTC clock.
    stamp = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(timespec="microseconds")
    monkeypatch.setattr(policy, "now", lambda: stamp)
    with monkeypatch.context() as off:
        off.delenv("FORVEN_RESEARCH_PHASE4_SHADOW")
        create()
    assert scalar("SELECT COUNT(*) FROM research_outbox") == 0
    home = tmp_path / "runner"
    home.mkdir()
    first = _once(home, db.FORVEN_HOME)
    assert first.returncode == 0 and "checked" in first.stdout, first.stderr
    second = _once(home, db.FORVEN_HOME)
    assert second.returncode == 0 and "not due" in second.stdout, second.stderr
    assert scalar("SELECT COUNT(*) FROM research_delivery_receipts") == 1
    assert scalar("SELECT COUNT(*) FROM research_events") == 1
    assert scalar("SELECT COUNT(*) FROM agent_tasks") == scalar("SELECT COUNT(*) FROM agent_model_calls") == 0
    assert _status()["last_result"] == "checked"
