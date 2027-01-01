from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import threading
from typing import Any

import pytest

from forven import db, system_pause


def test_legacy_halt_survives_startup_and_a_mode_write(forven_db: Path) -> None:
    db.kv_set("system_paused", True)
    assert system_pause.is_system_paused()
    state = system_pause.set_system_mode("semi_auto")
    assert state["paused"] is True
    assert system_pause.is_system_paused()
    assert db.kv_get("system_state")["paused"] is True


@pytest.mark.parametrize("change", ["mode", "generation"])
def test_autonomy_update_cannot_erase_an_overlapping_halt(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    system_pause.set_system_mode("auto")
    system_pause.set_system_paused(False)
    reading = threading.Event()
    paused = threading.Event()
    attempted = threading.Event()
    load = system_pause._load_system_state

    def intercepted() -> dict[str, Any]:
        snapshot = load()
        if threading.current_thread().name.startswith("mode-writer"):
            reading.set()
            assert attempted.wait(5)
            # A serialized writer blocks the halt until this transaction
            # commits. With the old stale read the halt can commit first.
            paused.wait(0.5)
        return snapshot

    monkeypatch.setattr(system_pause, "_load_system_state", intercepted)
    with ThreadPoolExecutor(1, thread_name_prefix="mode-writer") as pool:
        if change == "mode":
            future = pool.submit(system_pause.set_system_mode, "semi_auto")
        else:
            future = pool.submit(system_pause.set_generation_paused, True)
        assert reading.wait(5)
        attempted.set()
        system_pause.set_system_paused(True, paused_at="2026-12-01T00:00:00Z")
        paused.set()
        future.result(timeout=5)
    state = system_pause.get_system_pause_state()
    assert state["paused"] is True
    assert state["paused_at"] == "2026-12-01T00:00:00Z"
    assert state["system_mode"] == "semi_auto"
    assert state["generation_paused"] is True
    assert db.kv_get("system_paused") is True


def test_failed_mirror_write_cannot_partially_resume_trading(forven_db: Path) -> None:
    system_pause.set_system_paused(True)
    with db.get_db() as conn:
        conn.execute(
            """CREATE TRIGGER failed_mirror BEFORE INSERT ON kv
               WHEN NEW.key = 'system_paused'
               BEGIN SELECT RAISE(ABORT, 'cannot write mirror'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError, match="cannot write mirror"):
        system_pause.set_system_paused(False)
    assert db.kv_get("system_paused") is True
    assert db.kv_get("system_state")["paused"] is True
    assert system_pause.is_system_paused()


def test_failed_queue_transition_cannot_leave_the_mode_changed(forven_db: Path) -> None:
    system_pause.set_system_mode("manual")
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO agent_tasks(type, status, source, title, description)
               VALUES ('research', 'paused_manual', 'system', 'frozen', 'preserve this task')"""
        )
        conn.execute(
            """CREATE TRIGGER failed_thaw BEFORE UPDATE ON agent_tasks
               WHEN OLD.status = 'paused_manual'
               BEGIN SELECT RAISE(ABORT, 'cannot thaw'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError, match="cannot thaw"):
        system_pause.set_system_mode("auto")
    assert system_pause.get_system_mode() == "manual"
    assert system_pause.is_generation_paused()
    with db.get_db() as conn:
        assert conn.execute("SELECT status FROM agent_tasks WHERE title = 'frozen'").fetchone()[0] == "paused_manual"


def test_reviewed_mode_change_checks_version_before_unfreezing_work(forven_db: Path) -> None:
    from fastapi import HTTPException

    from forven.control_plane.models import SystemModeBody
    from forven.routers.ops import post_system_mode

    # An operator reads Manual, then another operator changes the mode twice
    # before the first confirmation reaches the server.
    first = system_pause.set_system_mode("manual", changed_at="2026-01-01T00:00:00Z")
    request = SystemModeBody(mode="auto", reviewed={"system_mode": "manual", "system_mode_at": first["system_mode_at"]})
    system_pause.set_system_mode("semi_auto")
    latest = system_pause.set_system_mode("manual", changed_at="2026-01-01T00:00:02Z")
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO agent_tasks(type, status, source, title, description)
               VALUES ('research', 'paused_manual', 'system', 'held', 'keep this task paused')"""
        )
    with pytest.raises(HTTPException) as exc:
        post_system_mode(request)
    assert exc.value.status_code == 409
    assert system_pause.get_system_pause_state()["system_mode_at"] == latest["system_mode_at"]
    with db.get_db() as conn:
        assert conn.execute("SELECT status FROM agent_tasks WHERE title='held'").fetchone()[0] == "paused_manual"


def test_reviewed_mode_accepts_first_run_and_preserves_legacy_writes(forven_db: Path) -> None:
    from fastapi import HTTPException

    from forven.control_plane.models import SystemModeBody
    from forven.routers.ops import post_system_mode

    db.kv_set("system_state", {})
    review = {"system_mode": "manual", "system_mode_at": None}
    changed = post_system_mode(SystemModeBody(mode="semi_auto", reviewed=review))
    assert changed["system_mode"] == "semi_auto"
    with pytest.raises(HTTPException) as exc:
        post_system_mode(SystemModeBody(mode="auto", reviewed=review))
    assert exc.value.status_code == 409
    assert post_system_mode(SystemModeBody(mode="manual"))["system_mode"] == "manual"
