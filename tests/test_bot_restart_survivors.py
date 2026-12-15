"""A bot whose old run outlives restart recovery is restarted once that run exits."""

from __future__ import annotations

from unittest.mock import Mock


def _setup(monkeypatch, alive: set[int]):
    from forven.bot_factory import manager as mgr

    monkeypatch.setattr(mgr, "_is_pid_alive", lambda pid: pid in alive)
    # On Windows the bot sandbox is on by default and would spawn a real
    # process, bypassing the Popen fake below.
    monkeypatch.setattr(mgr, "bot_sandbox_status", lambda: None)
    monkeypatch.setattr(mgr, "reconcile_orphaned_bot_trades", lambda **_: [])

    class FakeProc:
        pid = 4242

        def poll(self):
            return None

    spawned: list[str] = []

    def fake_popen(*args, **kwargs):
        spawned.append("spawn")
        return FakeProc()

    # A cold dependency import can run Git to read a version number.
    # Count only this manager's bot launches.
    monkeypatch.setattr(mgr.BotManager, "_spawn_unsandboxed", staticmethod(fake_popen))
    return mgr, spawned


def test_bot_skipped_as_alive_is_restarted_when_its_old_run_exits(forven_db, monkeypatch):
    from forven.db import create_bot, get_bot_status, set_bot_status

    alive = {1111}
    mgr, spawned = _setup(monkeypatch, alive)
    bot_id = create_bot({"name": "Momentum", "model": "gpt-4.1-mini"})
    set_bot_status(bot_id, "running", pid=1111)

    m = mgr.BotManager()
    assert m.recover_bots()["recovered"] == 0  # old run still alive: skipped
    m._respawn_exited_survivors()
    assert spawned == []  # still alive, nothing to do

    alive.clear()  # the old run finishes shutting down and marks itself stopped
    set_bot_status(bot_id, "stopped")
    m._respawn_exited_survivors()

    assert spawned == ["spawn"]
    assert get_bot_status(bot_id)["status"] == "running"
    assert m._awaiting_exit == {}


def test_operator_stop_before_the_old_run_exits_is_respected(forven_db, monkeypatch):
    from forven.db import create_bot, set_bot_status

    alive = {2222}
    mgr, spawned = _setup(monkeypatch, alive)
    bot_id = create_bot({"name": "Held", "model": "gpt-4.1-mini"})
    set_bot_status(bot_id, "running", pid=2222)

    m = mgr.BotManager()
    m.recover_bots()
    monkeypatch.setattr(m, "_flatten_live_positions_on_stop", lambda *a, **k: [])
    # Never look up or signal a real PID from a synthetic restart scenario.
    runner = Mock()
    runner.cmdline.return_value = [
        "python", "-m", "forven.bot_factory.runner", "--bot-id", bot_id, "--parent-pid", "54321",
    ]
    monkeypatch.setattr(mgr.psutil, "Process", lambda pid: runner)
    m.stop_bot(bot_id)
    runner.kill.assert_called_once()
    runner.wait.assert_called_once()
    alive.clear()
    m._respawn_exited_survivors()

    assert spawned == []


def test_cross_manager_stop_invalidates_deferred_restart_of_owned_run(forven_db, monkeypatch):
    from forven.db import create_bot, set_bot_run_id, set_bot_status

    alive = {1111}
    mgr, spawned = _setup(monkeypatch, alive)
    bot_id = create_bot({"name": "Held", "model": "gpt-4.1-mini"})
    set_bot_run_id(bot_id, "run-one")
    set_bot_status(bot_id, "running", pid=1111)
    manager = mgr.BotManager()
    manager.recover_bots()
    alive.clear()
    set_bot_status(bot_id, "stopped")  # another manager received the operator's Stop
    manager._respawn_exited_survivors()
    assert not spawned


def test_only_budget_pause_is_recovered_in_maintenance_mode(forven_db, monkeypatch):
    from forven import db

    mgr, spawned = _setup(monkeypatch, set())
    for reason in ("Daily LLM cap reached: 1 calls", "Max drawdown breached", "Manual pause"):
        bot_id = db.create_bot({"name": reason, "model": "gpt-4.1-mini", "max_llm_calls_per_day": 1})
        db.increment_bot_llm_calls(bot_id)
        db.set_bot_run_id(bot_id, "old")
        db.set_bot_status(bot_id, "paused", pid=1111, error_message=reason)
    manager = mgr.BotManager()
    assert manager.recover_bots()["recovered"] == 1
    assert spawned == ["spawn"]
    for bot in db.list_bots():
        assert bot["runtime_status"] == "paused"
        assert bot["error_message"] == bot["name"]
        assert bot["pid"] == (4242 if bot["name"].startswith("Daily") else 1111)
