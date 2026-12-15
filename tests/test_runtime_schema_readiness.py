"""No runtime may schedule, recover, or trade before all migrations finish."""

import asyncio
import sqlite3
from typing import NoReturn
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from forven import db, migrations


@pytest.fixture
def failed_upgrade(forven_db, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(conn: sqlite3.Connection) -> NoReturn:
        conn.execute("INSERT INTO kv (key, value) VALUES ('incomplete', '1')")
        raise RuntimeError("simulated failure")

    monkeypatch.setattr(migrations, "MIGRATIONS", [migrations.Migration("test_upgrade", fail)])


def _unexpected(*args: object, **kwargs: object) -> NoReturn:
    pytest.fail("Runtime activity on an incomplete schema")


@pytest.mark.parametrize("failure", ["named", "gauntlet", "busy"])
def test_api_stops_before_recovery_and_retries_after_repair(
    failed_upgrade: None, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    from forven import api
    from forven.control_plane import credentials
    from forven.gauntlet import store

    with monkeypatch.context() as partial:
        if failure == "gauntlet":
            partial.setattr(migrations, "MIGRATIONS", [])
            partial.setattr(store, "init_gauntlet_schema", Mock(side_effect=RuntimeError("schema error")))
        if failure == "busy":
            partial.setattr(db, "_NAMED_MIGRATION_BUSY_BACKOFF_SECONDS", 0)
            partial.setattr(migrations, "apply_pending", Mock(side_effect=sqlite3.OperationalError("database is locked")))
        partial.setattr(credentials, "protect_legacy_settings", _unexpected)
        with pytest.raises(RuntimeError, match="Database initialization failed"):
            api._initialize_local_storage()
        assert db._database_identity() not in db._INITIALIZED_DATABASES
        assert db.kv_get("incomplete") is None
        flag = db.kv_get(db.SCHEMA_MIGRATION_FAILED_KV_KEY)
        if failure == "busy":
            assert flag is None  # transient contention must not imply corruption
        else:
            assert flag["failures"][0]["migration"] == (
                "gauntlet_schema_init" if failure == "gauntlet" else "named_migrations"
            )
        with pytest.raises(RuntimeError, match="schema"):
            db.ensure_db_initialized()  # invoked on scanner runs

    monkeypatch.setattr(migrations, "MIGRATIONS", [migrations.Migration("test_upgrade", lambda conn: None)])
    api._initialize_local_storage()
    assert db._database_identity() in db._INITIALIZED_DATABASES
    assert db.kv_get(db.SCHEMA_MIGRATION_FAILED_KV_KEY) is None
    with db.get_db() as conn:
        assert migrations.is_applied(conn, "test_upgrade")


def test_runtime_subprocess_stops_before_lock_or_plugins(
    failed_upgrade: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import model_selection, runtime_host, runtime_worker

    monkeypatch.setattr(runtime_host, "_configure_logging", lambda: None)
    monkeypatch.setattr(runtime_host, "_watch_parent", lambda stop: None)
    monkeypatch.setattr(runtime_host.signal, "signal", lambda *args: None)
    monkeypatch.setattr(runtime_host.logging, "shutdown", lambda: None)
    monkeypatch.setattr(runtime_worker, "acquire_runtime_worker_lock", _unexpected)
    monkeypatch.setattr(model_selection, "ensure_enforcement_armed", _unexpected)
    assert runtime_host.main([]) != 0
    assert db.kv_get(db.SCHEMA_MIGRATION_FAILED_KV_KEY)


def test_daemon_declines_boot_and_returns_lock(
    failed_upgrade: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import daemon

    release = Mock()
    monkeypatch.setattr(daemon, "_acquire_daemon_lock", lambda: True)
    monkeypatch.setattr(daemon, "_release_daemon_lock", release)
    monkeypatch.setattr(daemon, "_sweep_orphan_multiprocessing_workers", lambda: 0)
    monkeypatch.setattr(daemon.shutdown, "clear", _unexpected)
    with pytest.raises(RuntimeError, match="schema"):
        asyncio.run(daemon.run_in_loop())
    release.assert_called_once_with()


@pytest.mark.parametrize("asynchronous", [False, True])
def test_gateway_checks_schema_before_discord_or_runtime_loops(
    failed_upgrade: None, monkeypatch: pytest.MonkeyPatch, asynchronous: bool,
) -> None:
    from forven import bot, model_selection

    release = Mock()
    monkeypatch.setattr(bot, "_acquire_bot_lock", lambda: True)
    monkeypatch.setattr(bot, "_release_bot_lock", release)
    monkeypatch.setattr(model_selection, "ensure_enforcement_armed", _unexpected)
    monkeypatch.setattr(bot, "_run_all_bots", _unexpected)
    with pytest.raises(RuntimeError, match="schema"):
        if asynchronous:
            asyncio.run(bot.start_bot())
        else:
            bot.run_bot()
    release.assert_called_once_with()


def test_scheduler_stops_before_catchup_or_job_dispatch(
    failed_upgrade: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import scheduler

    monkeypatch.setattr(scheduler, "_log_resolved_config_snapshot", _unexpected)
    monkeypatch.setattr(scheduler, "tick", _unexpected)
    with pytest.raises(RuntimeError, match="schema"):
        asyncio.run(scheduler.run_scheduler_loop())


@pytest.mark.parametrize("command", [["db", "init"], ["scheduler", "run", "sample"]])
def test_cli_cannot_report_success_on_partial_schema(failed_upgrade: None, command: list[str]) -> None:
    from forven.cli import cli

    result = CliRunner().invoke(cli, command)
    assert result.exit_code != 0
    assert "schema" in result.output
    assert "Database initialized." not in result.output
