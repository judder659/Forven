"""Tests for forven.maintenance terminal queue-row pruning (failed_retention_hours).

Covers FIX #27: wire the previously-unconsumed ``failed_retention_hours`` knob so
``run_db_maintenance`` prunes definitively-terminal agent_tasks/tasks rows, uses a
strictly longer + recovery-aware window for ``failed`` rows, and NEVER touches
``interrupted`` or in-flight rows. Defaults must be effectively safe (only very
old rows ever go).
"""

from datetime import datetime, timedelta, timezone

from forven.db import get_db
from forven.maintenance import (
    DEFAULT_FAILED_RETENTION_HOURS,
    _FAILED_WINDOW_MULTIPLIER,
    prune_terminal_task_rows,
    run_db_maintenance,
)


def _ts(hours_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).strftime(
        "%Y-%m-%dT%H:%M:%S+00:00"
    )


def _insert_agent_task(
    *, status: str, completed_at: str | None, error: str | None = None,
    title: str = "t", agent_id: str = "agent-test", strategy_id: str | None = None,
) -> int:
    with get_db() as conn:
        cur = conn.execute(
            """INSERT INTO agent_tasks
               (agent_id, type, title, description, status, started_at,
                completed_at, error, strategy_id)
               VALUES (?, 'general', ?, '', ?, ?, ?, ?, ?)""",
            (agent_id, title, status, completed_at, completed_at, error, strategy_id),
        )
        return int(cur.lastrowid)


def _insert_task(
    *, status: str, completed_at: str | None, error: str | None = None,
    type_: str = "general",
) -> int:
    with get_db() as conn:
        cur = conn.execute(
            """INSERT INTO tasks (type, status, completed_at, error)
               VALUES (?, ?, ?, ?)""",
            (type_, status, completed_at, error),
        )
        return int(cur.lastrowid)


def _exists_agent(task_id: int) -> bool:
    with get_db() as conn:
        return conn.execute(
            "SELECT 1 FROM agent_tasks WHERE id=?", (task_id,)
        ).fetchone() is not None


def _exists_task(task_id: int) -> bool:
    with get_db() as conn:
        return conn.execute(
            "SELECT 1 FROM tasks WHERE id=?", (task_id,)
        ).fetchone() is not None


# --- default safety ---------------------------------------------------------

def test_default_window_is_noop_for_recent_terminal_rows(forven_db):
    """At the default 72h window, recent terminal rows survive (effectively off)."""
    done = _insert_agent_task(status="done", completed_at=_ts(1))
    cancelled = _insert_task(status="cancelled", completed_at=_ts(10))
    deleted = prune_terminal_task_rows(DEFAULT_FAILED_RETENTION_HOURS)
    assert deleted == 0
    assert _exists_agent(done)
    assert _exists_task(cancelled)


def test_run_db_maintenance_default_settings_does_not_prune_recent(forven_db):
    """The wired job is a no-op for fresh queue rows under default settings."""
    done = _insert_agent_task(status="done", completed_at=_ts(2))
    summary = run_db_maintenance({})
    assert summary["terminal_task_rows"] == 0
    assert _exists_agent(done)


def test_zero_disables_pruning(forven_db):
    old = _insert_agent_task(status="done", completed_at=_ts(10_000))
    assert prune_terminal_task_rows(0) == 0
    assert _exists_agent(old)


# --- definitive terminal pruning -------------------------------------------

def test_old_definitive_terminal_rows_are_pruned(forven_db):
    keep = _insert_agent_task(status="done", completed_at=_ts(1))
    drop_done = _insert_agent_task(status="done", completed_at=_ts(100))
    drop_completed = _insert_agent_task(status="completed", completed_at=_ts(100))
    drop_cancelled = _insert_task(status="cancelled", completed_at=_ts(100))
    keep_task = _insert_task(status="cancelled", completed_at=_ts(1))

    deleted = prune_terminal_task_rows(72)
    assert deleted == 3
    assert _exists_agent(keep)
    assert not _exists_agent(drop_done)
    assert not _exists_agent(drop_completed)
    assert not _exists_task(drop_cancelled)
    assert _exists_task(keep_task)


def test_null_completed_at_is_never_pruned(forven_db):
    """A terminal row with no completion timestamp is left alone (can't age it)."""
    row = _insert_agent_task(status="done", completed_at=None)
    assert prune_terminal_task_rows(72) == 0
    assert _exists_agent(row)


# --- never-prune statuses ---------------------------------------------------

def test_interrupted_rows_are_never_pruned(forven_db):
    """``interrupted`` rows are re-pended on app restart — must survive pruning."""
    row = _insert_agent_task(status="interrupted", completed_at=_ts(10_000))
    assert prune_terminal_task_rows(1) == 0
    assert _exists_agent(row)


def test_inflight_rows_are_never_pruned(forven_db):
    pending = _insert_agent_task(status="pending", completed_at=_ts(10_000))
    running = _insert_agent_task(status="running", completed_at=_ts(10_000))
    blocked = _insert_agent_task(status="blocked", completed_at=_ts(10_000))
    assert prune_terminal_task_rows(1) == 0
    assert _exists_agent(pending)
    assert _exists_agent(running)
    assert _exists_agent(blocked)


# --- failed rows: longer window + recovery-aware ----------------------------

def test_failed_uses_longer_window_than_definitive(forven_db):
    """A failed row aged past the terminal window but inside the failed window survives."""
    # 100h old: past the 72h terminal window, but inside the failed window
    # (72h * multiplier). With a non-recoverable error it would otherwise be
    # eligible — proving the longer window, not the error filter, protects it.
    inside = _insert_agent_task(
        status="failed", completed_at=_ts(100), error="ValueError: bad params"
    )
    assert prune_terminal_task_rows(72) == 0
    assert _exists_agent(inside)


def test_failed_with_nonrecoverable_error_pruned_past_failed_window(forven_db):
    failed_window_h = 72 * _FAILED_WINDOW_MULTIPLIER
    drop = _insert_agent_task(
        status="failed",
        completed_at=_ts(failed_window_h + 24),
        error="ValueError: deterministic strategy bug",
    )
    deleted = prune_terminal_task_rows(72)
    assert deleted == 1
    assert not _exists_agent(drop)


def test_failed_with_recoverable_error_is_never_pruned(forven_db):
    """Rows recovery would re-queue (rate-limit / transient) are never deleted,
    even when far older than the failed window."""
    failed_window_h = 72 * _FAILED_WINDOW_MULTIPLIER
    rate_limited = _insert_agent_task(
        status="failed",
        completed_at=_ts(failed_window_h + 10_000),
        error="HTTP 429 Too Many Requests",
    )
    transient = _insert_task(
        status="failed",
        completed_at=_ts(failed_window_h + 10_000),
        error="ReadTimeout: provider unavailable",
        type_="brain_invoke",
    )
    deleted = prune_terminal_task_rows(72)
    assert deleted == 0
    assert _exists_agent(rate_limited)
    assert _exists_task(transient)


def test_recovery_protected_rows_do_not_block_other_deletions(forven_db):
    """A recoverable failed row interleaved with deletable rows must not stop the
    page-forward scan from reaching the deletable ones."""
    failed_window_h = 72 * _FAILED_WINDOW_MULTIPLIER
    protected = _insert_agent_task(
        status="failed",
        completed_at=_ts(failed_window_h + 5_000),
        error="rate limit exceeded",
    )
    deletable = _insert_agent_task(
        status="failed",
        completed_at=_ts(failed_window_h + 5_000),
        error="AssertionError: bug",
    )
    # Force tiny batches so the protected row would land in its own page.
    deleted = prune_terminal_task_rows(72, batch=1, max_batches=10)
    assert deleted == 1
    assert _exists_agent(protected)
    assert not _exists_agent(deletable)


# --- FTS trigger sanity -----------------------------------------------------

def test_agent_tasks_fts_stays_consistent_after_prune(forven_db):
    """The AFTER-DELETE FTS trigger must fire cleanly and keep the index queryable."""
    drop = _insert_agent_task(
        status="done", completed_at=_ts(1000), title="prunable-needle"
    )
    keep = _insert_agent_task(
        status="done", completed_at=_ts(1), title="survivor-haystack"
    )
    prune_terminal_task_rows(72)
    assert not _exists_agent(drop)
    with get_db() as conn:
        hits = conn.execute(
            "SELECT rowid FROM agent_tasks_fts WHERE agent_tasks_fts MATCH 'needle'"
        ).fetchall()
        assert hits == []
        survivors = conn.execute(
            "SELECT rowid FROM agent_tasks_fts WHERE agent_tasks_fts MATCH 'haystack'"
        ).fetchall()
        assert [r["rowid"] for r in survivors] == [keep]


# --- child-row cascade (transcripts / audit / truncations) -------------------


def test_prune_cascades_transcript_and_audit_children(forven_db):
    """Pruning a run deletes its agent_task_messages / task_audit_log /
    tool_truncations children — previously these outlived their parent forever
    as unreachable orphans."""
    from forven.db import append_task_message, log_tool_call

    old = _ts(DEFAULT_FAILED_RETENTION_HOURS + 10)
    task_id = _insert_agent_task(status="done", completed_at=old)
    display_id = f"T{task_id:05d}"
    with get_db() as conn:
        conn.execute(
            "UPDATE agent_tasks SET display_id = ? WHERE id = ?", (display_id, task_id)
        )
    append_task_message(display_id, "agent-test", 1, "user", content="prompt")
    log_tool_call(display_id, "agent-test", "run_backtest", {"x": 1}, "ok", 5)

    # A fresh run's children must be untouched.
    fresh_id = _insert_agent_task(status="done", completed_at=_ts(1))
    fresh_display = f"T{fresh_id:05d}"
    with get_db() as conn:
        conn.execute(
            "UPDATE agent_tasks SET display_id = ? WHERE id = ?", (fresh_display, fresh_id)
        )
    append_task_message(fresh_display, "agent-test", 1, "user", content="fresh prompt")

    deleted = prune_terminal_task_rows(DEFAULT_FAILED_RETENTION_HOURS)
    assert deleted == 1
    assert not _exists_agent(task_id)
    assert _exists_agent(fresh_id)

    with get_db() as conn:
        old_msgs = conn.execute(
            "SELECT COUNT(*) AS c FROM agent_task_messages WHERE task_display_id = ?",
            (display_id,),
        ).fetchone()["c"]
        old_audit = conn.execute(
            "SELECT COUNT(*) AS c FROM task_audit_log WHERE task_id = ?",
            (display_id,),
        ).fetchone()["c"]
        fresh_msgs = conn.execute(
            "SELECT COUNT(*) AS c FROM agent_task_messages WHERE task_display_id = ?",
            (fresh_display,),
        ).fetchone()["c"]
    assert old_msgs == 0
    assert old_audit == 0
    assert fresh_msgs == 1


def test_agent_spend_rollup_survives_run_prune(forven_db):
    """Cost history lives in agent_spend_daily and is untouched by run pruning."""
    from forven.db import get_agent_spend, record_agent_spend

    old = _ts(DEFAULT_FAILED_RETENTION_HOURS + 10)
    task_id = _insert_agent_task(status="done", completed_at=old)
    assert record_agent_spend("agent-test", cost_usd=0.5, input_tokens=100, output_tokens=50)
    assert record_agent_spend("agent-test", cost_usd=0.25, input_tokens=10, output_tokens=5)

    prune_terminal_task_rows(DEFAULT_FAILED_RETENTION_HOURS)
    assert not _exists_agent(task_id)

    spend = get_agent_spend(days=2)
    assert len(spend) == 1
    assert spend[0]["agent_id"] == "agent-test"
    assert spend[0]["tasks"] == 2
    assert abs(spend[0]["cost_usd"] - 0.75) < 1e-9
    assert spend[0]["input_tokens"] == 110


# --- reviewed runs ----------------------------------------------------------

def test_old_reviewed_rows_are_pruned(forven_db):
    """``reviewed`` is ``done`` after the Brain has read it. The Brain reviews
    nearly every finished run, so skipping the status kept them all forever."""
    keep = _insert_agent_task(status="reviewed", completed_at=_ts(1))
    drop = _insert_agent_task(status="reviewed", completed_at=_ts(100))
    blocked = _insert_agent_task(status="blocked", completed_at=_ts(100))

    assert prune_terminal_task_rows(72) == 1
    assert _exists_agent(keep)
    assert not _exists_agent(drop)
    assert _exists_agent(blocked)  # an operator can still resume it


# --- key-value rows nothing can read again ----------------------------------

def _kv_keys(prefix: str) -> set[str]:
    with get_db() as conn:
        rows = conn.execute("SELECT key FROM kv WHERE key LIKE ?", (prefix + "%",)).fetchall()
    return {row["key"] for row in rows}


def _set_kv(key: str, value: str = "{}", updated_at: str | None = None) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO kv (key, value, updated_at) VALUES (?, ?, ?)",
            (key, value, updated_at or datetime.now(timezone.utc).isoformat()),
        )


def test_checkpoints_of_finished_tasks_are_pruned(forven_db):
    from forven.maintenance import prune_finished_agent_checkpoints

    by_status = {
        status: _insert_agent_task(status=status, completed_at=_ts(1))
        for status in ("done", "completed", "reviewed", "cancelled", "blocked", "failed", "interrupted", "pending", "running")
    }
    for task_id in by_status.values():
        _set_kv(f"agent_checkpoint:{task_id}", '{"messages": [{"role": "user", "content": "x"}]}')
    _set_kv("agent_checkpoint:999999", '{"messages": []}')  # its task row is gone
    _set_kv("agent_checkpoints_other", "{}")  # not a checkpoint key
    _set_kv("agent_task_progress:1", "{}")

    assert prune_finished_agent_checkpoints() == 5

    kept = _kv_keys("agent_checkpoint:")
    assert kept == {
        f"agent_checkpoint:{by_status[status]}"
        for status in ("blocked", "failed", "interrupted", "pending", "running")
    }
    assert _kv_keys("agent_checkpoints_other") == {"agent_checkpoints_other"}
    assert _kv_keys("agent_task_progress:") == {"agent_task_progress:1"}


def test_checkpoint_prune_works_through_several_batches(forven_db):
    from forven.maintenance import prune_finished_agent_checkpoints

    for task_id in range(500_000, 500_007):
        _set_kv(f"agent_checkpoint:{task_id}")

    assert prune_finished_agent_checkpoints(batch=3) == 7
    assert _kv_keys("agent_checkpoint:") == set()


def test_stale_candle_snapshots_are_pruned(forven_db):
    from forven.maintenance import prune_stale_candle_snapshots

    old = (datetime.now(timezone.utc) - timedelta(days=9)).isoformat()
    fresh = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    _set_kv("market:candles:BTC/USDT:5m", '{"rows": []}', old)
    _set_kv("market:candles:BTC:1h", '{"rows": []}', fresh)
    _set_kv("market:prices", "{}", old)  # the price snapshot is not a candle snapshot

    assert prune_stale_candle_snapshots(0) == 0
    assert prune_stale_candle_snapshots() == 1
    assert _kv_keys("market:") == {"market:candles:BTC:1h", "market:prices"}


def test_run_db_maintenance_reports_the_key_value_prunes(forven_db):
    _set_kv("agent_checkpoint:424242", '{"messages": []}')

    summary = run_db_maintenance({})

    assert summary["agent_checkpoints"] == 1
    assert summary["candle_snapshots"] == 0


def test_a_cleared_checkpoint_leaves_no_row(forven_db):
    """Clearing used to write an empty object, one row per finished task."""
    from forven.agents.execution_state import load_execution

    task_id = _insert_agent_task(status="running", completed_at=None)
    execution = load_execution(task_id, "agent-test")
    execution.save(messages=[{"role": "user", "content": "hello"}], inflight=False)
    assert _kv_keys(f"agent_checkpoint:{task_id}")

    execution.clear()

    assert _kv_keys(f"agent_checkpoint:{task_id}") == set()
    assert load_execution(task_id, "agent-test").checkpoint == {}


# --- result artifact disk guards -------------------------------------------


def _write_artifact(results_dir, name: str, size_bytes: int = 128, *, age_seconds: float = 7200) -> str:
    import os
    import time

    path = results_dir / name
    path.write_bytes(b"x" * size_bytes)
    mtime = time.time() - age_seconds
    os.utime(path, (mtime, mtime))
    return str(path)


def _insert_strategy(strategy_id: str, status: str, pinned_backtest_id: str | None = None) -> None:
    with get_db() as conn:
        conn.execute(
            """INSERT INTO strategies (id, name, type, status, pinned_backtest_id)
               VALUES (?, ?, 'custom', ?, ?)""",
            (strategy_id, strategy_id, status, pinned_backtest_id),
        )


def _insert_backtest_result(
    result_id: str,
    strategy_id: str,
    *,
    created_at: str | None = None,
    deleted_at: str | None = None,
) -> None:
    with get_db() as conn:
        conn.execute(
            """INSERT INTO backtest_results
               (result_id, strategy_id, result_type, symbol, timeframe, metrics_json, config_json, created_at, deleted_at)
               VALUES (?, ?, 'backtest', 'BTC/USDT', '1h', '{}', '{}', ?, ?)""",
            (result_id, strategy_id, created_at or _ts(1), deleted_at),
        )


def test_prune_trashed_backtest_results_unlinks_disk_artifacts(forven_db):
    from forven.config import repo_results_dir
    from forven.maintenance import prune_trashed_backtest_results

    results_dir = repo_results_dir()
    results_dir.mkdir(parents=True, exist_ok=True)

    _insert_strategy("S_TRASH", "archived")
    _insert_strategy("S_PINNED", "paper", pinned_backtest_id="BT_PINNED")
    _insert_backtest_result("BT_OLD_TRASH", "S_TRASH", created_at=_ts(24 * 30), deleted_at=_ts(24 * 20))
    _insert_backtest_result("BT_PINNED", "S_PINNED", created_at=_ts(24 * 30), deleted_at=_ts(24 * 20))

    _write_artifact(results_dir, "BT_OLD_TRASH_chart.json")
    _write_artifact(results_dir, "BT_OLD_TRASH_equity.json")
    _write_artifact(results_dir, "BT_PINNED_chart.json")

    deleted = prune_trashed_backtest_results(14)
    assert deleted == 1
    assert not (results_dir / "BT_OLD_TRASH_chart.json").exists()
    assert not (results_dir / "BT_OLD_TRASH_equity.json").exists()
    assert (results_dir / "BT_PINNED_chart.json").exists()


def test_prune_result_artifacts_sweeps_aged_orphans_and_preserves_protected(forven_db):
    from forven.config import repo_results_dir
    from forven.maintenance import prune_result_artifacts

    results_dir = repo_results_dir()
    results_dir.mkdir(parents=True, exist_ok=True)

    _insert_strategy("S_LIVE", "live_graduated", pinned_backtest_id="BT_PIN")
    _insert_backtest_result("BT_KEEP", "S_LIVE")
    with get_db() as conn:
        conn.execute(
            "INSERT INTO backtest_runs (run_id, strategy_id, is_metrics_json, oos_metrics_json) VALUES (?, ?, '{}', '{}')",
            ("RUN_KEEP", "S_LIVE"),
        )

    _write_artifact(results_dir, "bt_orphan_old_chart.json", age_seconds=7200)
    _write_artifact(results_dir, "bt_orphan_recent_chart.json", age_seconds=60)
    _write_artifact(results_dir, "rob_regime_123_payload.json", age_seconds=7200)
    _write_artifact(results_dir, "BT_KEEP_chart.json", age_seconds=7200)
    _write_artifact(results_dir, "BT_PIN_equity.json", age_seconds=7200)
    _write_artifact(results_dir, "RUN_KEEP_trades.json", age_seconds=7200)

    removed = prune_result_artifacts(max_total_gb=0, archived_chart_days=0, min_age_seconds=3600)
    assert removed == 1
    assert not (results_dir / "bt_orphan_old_chart.json").exists()
    assert (results_dir / "bt_orphan_recent_chart.json").exists()
    assert (results_dir / "rob_regime_123_payload.json").exists()
    assert (results_dir / "BT_KEEP_chart.json").exists()
    assert (results_dir / "BT_PIN_equity.json").exists()
    assert (results_dir / "RUN_KEEP_trades.json").exists()


def test_prune_result_artifacts_archived_chart_retention(forven_db):
    from forven.config import repo_results_dir
    from forven.maintenance import prune_result_artifacts

    results_dir = repo_results_dir()
    results_dir.mkdir(parents=True, exist_ok=True)

    _insert_strategy("S_ARCH", "archived")
    _insert_strategy("S_PAPER", "paper")
    _insert_backtest_result("BT_ARCH_OLD", "S_ARCH")
    _insert_backtest_result("BT_ARCH_NEW", "S_ARCH")
    _insert_backtest_result("BT_PAPER_OLD", "S_PAPER")

    _write_artifact(results_dir, "BT_ARCH_OLD_chart.json", age_seconds=20 * 86400)
    _write_artifact(results_dir, "BT_ARCH_OLD_equity.json", age_seconds=20 * 86400)
    _write_artifact(results_dir, "BT_ARCH_NEW_chart.json", age_seconds=2 * 86400)
    _write_artifact(results_dir, "BT_PAPER_OLD_chart.json", age_seconds=20 * 86400)

    removed = prune_result_artifacts(max_total_gb=0, archived_chart_days=14, min_age_seconds=3600)
    assert removed == 1
    assert not (results_dir / "BT_ARCH_OLD_chart.json").exists()
    assert (results_dir / "BT_ARCH_OLD_equity.json").exists()
    assert (results_dir / "BT_ARCH_NEW_chart.json").exists()
    assert (results_dir / "BT_PAPER_OLD_chart.json").exists()


def test_prune_result_artifacts_enforces_size_cap_by_priority(forven_db):
    from forven.config import repo_results_dir
    from forven.maintenance import prune_result_artifacts

    results_dir = repo_results_dir()
    results_dir.mkdir(parents=True, exist_ok=True)

    _insert_strategy("S_ARCH", "archived")
    _insert_strategy("S_PAPER", "paper")
    _insert_backtest_result("BT_TRASH", "S_ARCH", deleted_at=_ts(2))
    _insert_backtest_result("BT_ARCH", "S_ARCH")
    _insert_backtest_result("BT_PAPER", "S_PAPER")

    # 4 files of 1000 bytes each = 4000 bytes; set budget to ~2200 bytes.
    _write_artifact(results_dir, "BT_TRASH_equity.json", size_bytes=1000, age_seconds=5000)
    _write_artifact(results_dir, "BT_ARCH_chart.json", size_bytes=1000, age_seconds=6000)
    _write_artifact(results_dir, "BT_ARCH_equity.json", size_bytes=1000, age_seconds=7000)
    _write_artifact(results_dir, "BT_PAPER_chart.json", size_bytes=1000, age_seconds=9000)

    budget_gb = 2200 / (1024**3)
    removed = prune_result_artifacts(max_total_gb=budget_gb, archived_chart_days=0, min_age_seconds=3600)
    assert removed == 2
    # Trashed first, then archived _chart.json; archived equity + active paper chart survive.
    assert not (results_dir / "BT_TRASH_equity.json").exists()
    assert not (results_dir / "BT_ARCH_chart.json").exists()
    assert (results_dir / "BT_ARCH_equity.json").exists()
    assert (results_dir / "BT_PAPER_chart.json").exists()


def test_run_db_maintenance_reports_result_artifacts_removed(forven_db):
    from forven.config import repo_results_dir

    results_dir = repo_results_dir()
    results_dir.mkdir(parents=True, exist_ok=True)
    _write_artifact(results_dir, "bt_dangling_chart.json", age_seconds=7200)

    summary = run_db_maintenance({"results_artifacts_max_gb": 15, "retention_archived_result_artifacts_days": 14})
    assert summary["result_artifacts_removed"] == 1
    assert not (results_dir / "bt_dangling_chart.json").exists()


def test_chart_artifact_write_respects_min_free_disk_gb(forven_db, monkeypatch):
    from collections import namedtuple

    from forven import backtest_api, maintenance
    from forven.config import repo_results_dir
    from forven.db import kv_set

    DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
    results_dir = repo_results_dir()
    results_dir.mkdir(parents=True, exist_ok=True)

    # Simulate only 2 GiB free while floor is 10 GiB -> chart write skipped.
    kv_set("forven:pipeline:settings", {"results_min_free_disk_gb": 10})
    monkeypatch.setattr(
        maintenance.shutil,
        "disk_usage",
        lambda _path: DiskUsage(100 * 1024**3, 98 * 1024**3, 2 * 1024**3),
    )
    backtest_api._write_backtest_chart_artifacts("BT_LOW", "JOB_LOW", {"bars": [], "strategy_name": "S"})
    assert not (results_dir / "BT_LOW_chart.json").exists()

    # Disable guard (0) -> writes normally even when free disk is low.
    kv_set("forven:pipeline:settings", {"results_min_free_disk_gb": 0})
    backtest_api._write_backtest_chart_artifacts("BT_OK", "JOB_OK", {"bars": [], "strategy_name": "S"})
    assert (results_dir / "BT_OK_chart.json").exists()


def test_age_prune_walks_rowids_once_and_rechecks_ages(forven_db, monkeypatch) -> None:
    from forven import maintenance

    with get_db() as conn:
        conn.executemany(
            "INSERT INTO activity_log(level,source,message,created_at) VALUES ('info','test',?,?)",
            [(str(n), _ts(hours)) for n, hours in enumerate([0, 400, 300, 0, 900, 300, 1])],
        )
    pauses = []

    def yield_to_writer(seconds: float) -> None:
        pauses.append(seconds)
        with get_db() as other:
            other.execute("UPDATE activity_log SET created_at=? WHERE source='test' AND message='4'", (_ts(1),))

    monkeypatch.setattr(maintenance.time, "sleep", yield_to_writer)
    assert maintenance.prune_table_by_age("activity_log", "created_at", 10, batch=2) == 3
    assert pauses and min(pauses) > 0
    with get_db() as conn:
        assert [r[0] for r in conn.execute(
            "SELECT message FROM activity_log WHERE source='test' ORDER BY id"
        )] == ["0", "3", "4", "6"]
