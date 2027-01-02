from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from forven import runtime_health
from forven.db import kv_set
from forven.runtime_health import normalize_daemon_state, pid_exists


def test_runtime_fingerprint_tracks_execution_and_backup_code(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = runtime_health.compute_runtime_code_fingerprint()
    assert {"forven/migrations.py", "forven/portfolio/guards.py", "forven/storage_archive/direct.py",
            "forven/scanner.py", "forven/portfolio/schema.py"} <= set(manifest["files"])
    assert runtime_health.portfolio_runtime(manifest["fingerprint"])["daemon_matches_disk"] is True
    assert runtime_health.portfolio_runtime(None)["daemon_matches_disk"] is None
    assert runtime_health.portfolio_runtime("sensitive value")["daemon"] is None
    monkeypatch.setattr(runtime_health, "compute_runtime_code_fingerprint", lambda: {"fingerprint": "b"*64})
    changed = runtime_health.portfolio_runtime(manifest["fingerprint"])
    assert changed["api_matches_disk"] is changed["daemon_matches_disk"] is False
    monkeypatch.setattr(runtime_health, "compute_runtime_code_fingerprint", lambda: {"fingerprint": None})
    assert runtime_health.portfolio_runtime(manifest["fingerprint"])["api_matches_disk"] is None


def test_protection_health_reports_missing_and_stale_checks_without_private_data() -> None:
    from forven.control_plane.status import _protection_health

    now = datetime.now(timezone.utc)
    old = (now - timedelta(seconds=61)).isoformat()
    state = {"running": True, "started_at": old, "last_prices": {"BTC": 123}}
    details, issues = _protection_health(state, now)
    assert details["mark_check_age_seconds"] is None and "last_prices" not in details
    assert issues == ["Mark price checks delayed"]
    state.update(last_mark_check_at=old, risk_write_failures=1)
    assert len(_protection_health(state, now)[1]) == 2
    state.update(last_mark_check_at=now.isoformat(), risk_write_failures=0)
    assert _protection_health(state, now)[1] == []


@pytest.mark.parametrize(
    ("probe", "expected"),
    [
        ((None, 5), True),  # ERROR_ACCESS_DENIED: exists, just not ours to query
        ((None, 87), False),  # ERROR_INVALID_PARAMETER: no process has this PID
        ((259, 0), True),  # STILL_ACTIVE
        ((0, 0), False),  # exited, but a handle still open elsewhere keeps the PID openable
    ],
)
def test_pid_exists_windows_probe_outcomes(monkeypatch, probe, expected):
    monkeypatch.setattr(runtime_health.os, "name", "nt")
    monkeypatch.setattr(runtime_health, "_win32_process_exit_code", lambda _pid: probe)

    assert pid_exists(12345) is expected


def test_pid_exists_reports_exited_process_dead_while_its_handle_is_open():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert pid_exists(proc.pid) is True
    finally:
        proc.stdin.close()
        proc.wait(timeout=30)

    # On Windows `proc` still holds its process handle after wait(), so the exited
    # PID keeps opening -- the state an orphaned spawn worker keeps its dead parent in.
    if runtime_health.os.name == "nt":
        assert runtime_health._win32_process_exit_code(proc.pid) == (0, 0)
    assert pid_exists(proc.pid) is False


def test_normalize_daemon_state_marks_stale_dead_process(monkeypatch, forven_db):
    stale_tick = datetime.now(timezone.utc) - timedelta(minutes=30)
    kv_set(
        "daemon_state",
        {
            "running": True,
            "pid": 43210,
            "last_scan": stale_tick.isoformat(),
            "last_tick_ts": stale_tick.timestamp(),
        },
    )

    removed = {"called": False}
    monkeypatch.setattr("forven.runtime_health.pid_exists", lambda pid: False)
    monkeypatch.setattr(
        "forven.runtime_health.remove_stale_daemon_lock",
        lambda expected_pid=None: removed.__setitem__("called", True) or True,
    )

    state = normalize_daemon_state(stale_after_seconds=60, write_back=False)

    assert state["running"] is False
    assert state["stale_process_detected"] is True
    assert state["stale_pid"] == 43210
    assert state["process_alive"] is False
    assert removed["called"] is True


def test_stale_daemon_cleanup_cannot_unlink_a_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.service_lock import ServiceLock

    monkeypatch.setattr(runtime_health, "FORVEN_HOME", tmp_path)
    lock_path = tmp_path / "daemon.lock"
    lock_path.write_text("43210", encoding="ascii")
    successor = ServiceLock(lock_path)
    duplicate = ServiceLock(lock_path)

    def replace_owner(old_pid: int) -> bool:
        assert old_pid == 43210
        assert successor.try_acquire()
        return False

    monkeypatch.setattr(runtime_health, "pid_exists", replace_owner)
    try:
        assert not runtime_health.remove_stale_daemon_lock(43210)
        assert runtime_health.read_daemon_lock_pid() == runtime_health.os.getpid()
        assert not duplicate.try_acquire()
    finally:
        duplicate.release()
        successor.release()


def test_stale_daemon_cleanup_requires_matching_metadata_under_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime_health, "FORVEN_HOME", tmp_path)
    lock_path = tmp_path / "daemon.lock"
    lock_path.write_text("43210", encoding="ascii")
    prior = lock_path.stat()

    def metadata_changed(old_pid: int) -> bool:
        assert old_pid == 43210
        lock_path.write_text("54321", encoding="ascii")
        return False

    monkeypatch.setattr(runtime_health, "pid_exists", metadata_changed)
    assert not runtime_health.remove_stale_daemon_lock(43210)
    assert runtime_health.read_daemon_lock_pid() == 54321
    monkeypatch.setattr(runtime_health, "pid_exists", lambda _: False)
    assert runtime_health.remove_stale_daemon_lock(54321)
    assert lock_path.stat().st_ino == prior.st_ino
    assert lock_path.read_bytes() == b""
    assert not runtime_health.remove_stale_daemon_lock(54321)


def test_slow_daemon_health_probe_preserves_new_heartbeat(
    monkeypatch: pytest.MonkeyPatch, forven_db: object,
) -> None:
    from forven.db import kv_get

    stale_tick = datetime.now(timezone.utc) - timedelta(minutes=30)
    kv_set("daemon_state", {"running": True, "pid": 43210, "last_tick_ts": stale_tick.timestamp()})
    current = {"running": True, "pid": 54321, "last_tick_ts": datetime.now(timezone.utc).timestamp()}

    def liveness(old_pid: int) -> bool:
        if old_pid == 43210:
            kv_set("daemon_state", current)
            return False
        return old_pid == 54321

    monkeypatch.setattr(runtime_health, "pid_exists", liveness)
    monkeypatch.setattr(runtime_health, "remove_stale_daemon_lock", lambda _: False)
    report = normalize_daemon_state(stale_after_seconds=60)
    assert report["pid"] == 54321 and report["running"] is True
    assert kv_get("daemon_state") == current


def test_pid_outside_native_range_is_not_a_process() -> None:
    assert not pid_exists(2**100)


def test_pid_read_stays_outside_mandatory_lock_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A buffered 64-byte read can issue an 8 KiB request across the Windows lock."""
    import io

    path = tmp_path / "daemon.lock"
    path.write_bytes(b"43210")
    original = Path.open

    class LockedFile(io.BytesIO):
        def readinto(self, buffer: bytearray) -> int:
            if self.tell() + len(buffer) > 1024:
                raise PermissionError("read overlaps the locked byte")
            return super().readinto(buffer)

    def locked_open(file: Path, mode: str = "r", buffering: int = -1, **kwargs: object) -> io.IOBase:
        if file != path or mode != "rb":
            return original(file, mode, buffering, **kwargs)
        raw = LockedFile(b"43210")
        return raw if buffering == 0 else io.BufferedReader(raw)

    monkeypatch.setattr(Path, "open", locked_open)
    assert runtime_health.read_daemon_lock_pid(path) == 43210


@pytest.mark.parametrize("raw", [b"", b"-1", b"0", b"123x", b"43210" + b" " * 60])
def test_invalid_or_truncated_pid_is_ignored(tmp_path: Path, raw: bytes) -> None:
    path = tmp_path / "daemon.lock"
    path.write_bytes(raw)
    assert runtime_health.read_daemon_lock_pid(path) is None


def test_manual_idle_daemon_only_skips_expected_inactivity(forven_db: Path) -> None:
    from forven import db
    from forven.control_plane.status import _runtime_health_summary
    from forven.system_pause import set_system_mode

    now = datetime.now(timezone.utc)
    state = {
        "running": True, "started_at": (now - timedelta(minutes=2)).isoformat(),
        "market_loop_status": "paused_manual", "last_price_source": "manual_pause",
    }
    set_system_mode("manual")
    kv_set("daemon_state", state)

    def warnings() -> list[str]:
        with db.kv_read_scope() as conn:
            return [issue for issue in _runtime_health_summary(conn)["issues"] if "price checks" in issue]

    assert not warnings()
    kv_set("daemon_state", {**state, "mark_check_failures": 1})
    assert warnings()
    kv_set("daemon_state", state)
    set_system_mode("auto")
    assert warnings()
    set_system_mode("manual")
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO portfolio_positions(trade_id, asset, direction, strategy, risk_pct)
               VALUES ('reserved-check', 'BTC', 'long', 'test', 0.01)"""
        )
    assert warnings()
    with db.get_db() as conn:
        conn.execute("DELETE FROM portfolio_positions WHERE trade_id='reserved-check'")
    assert not warnings()
    for status in ("OPEN", " Pending ", "Open"):
        with db.get_db() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO trades(id, strategy, asset, direction, execution_type, status)
                   VALUES ('open-check', 'test', 'BTC', 'long', 'paper', ?)""", (status,),
            )
        assert warnings(), status
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET status='CLOSED' WHERE id='open-check'")
    assert not warnings()
    with db.get_db() as conn:
        conn.execute("DROP TABLE portfolio_positions")
    assert warnings()
