"""Hard-stop and restore a disposable installation without launching any workers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from threading import Barrier

import pytest

from scripts.release_recovery import CUSTOM, FILES, ORIGINAL_CODE, check_sidecars

_MIGRATION = "rehearsal_only"
_SETTINGS = {"execution_mode": "paper", "agent_daily_cost_cap_usd": 0.03, "test": 42}
_IDEA = {"submission_id": "restore-idea", "text": "Synthetic range study"}
_USAGE = {"prompt_tokens": 10_000, "completion_tokens": 1_000}
_CUTOFF = "2026-01-01T00:00:00+00:00"


def _seed_and_stop(home: Path) -> None:
    from forven import db, secret_storage
    from forven.agent_billing import reserve_call, settle_call
    from forven.bot_factory.memory import BotMemory
    from forven.strategy_creation import CREATION_AGENT_ID, submit_idea

    db.init_db()
    for name, value in FILES.items():
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding="utf-8")
    source = home.parent / CUSTOM
    source.parent.mkdir(parents=True)
    source.write_bytes(ORIGINAL_CODE)
    check_sidecars(home, _SETTINGS, write=True)
    BotMemory("paper").store("Isolated observation")
    db.kv_set("forven:settings", _SETTINGS)
    db.kv_set("recovery_probe", secret_storage.encrypt_secret("synthetic test value"))

    # Keep the WAL open until process death. A main-file-only copy must be
    # observably incomplete, even on hosts where SQLite checkpoints on close.
    anchor = sqlite3.connect(home / "forven.db")
    assert anchor.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    assert anchor.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    idea = submit_idea(**_IDEA)
    assert idea["disposition"] == "created"
    created, = db.claim_pending_agent_tasks(CREATION_AGENT_ID)
    assert created["id"] == idea["task_id"]
    with db.get_db() as conn:
        conn.executemany(
            "INSERT INTO agent_tasks(id,display_id,agent_id,type,status,source) "
            "VALUES(?,?,'researcher','research',?,'user')",
            [(77, "T00077", "pending"), (78, "T00078", "pending"), (79, "T00079", "blocked")],
        )
        conn.execute(
            "INSERT INTO approvals(approval_type,target_type,target_id,created_at,updated_at) "
            "VALUES('agent_task','agent_task','79',datetime('now'),datetime('now'))"
        )
    assert {t["id"] for t in db.claim_pending_agent_tasks("researcher")} == {77, 78}
    settled = reserve_call("openai", "gpt-4o-mini", task_id=created["id"], agent_id=CREATION_AGENT_ID, token="fake")
    assert settled is not None
    settle_call(settled.id, _USAGE)
    held = reserve_call("openai", "gpt-4o-mini", task_id=77, agent_id="researcher", token="fake")
    assert held is not None and held.capped
    with db.get_db() as conn:
        # Synthetic durable registration, interrupted before task completion.
        conn.execute(
            "INSERT INTO hypotheses(id,title,market_thesis,mechanism,target_assets,target_timeframes,lane,source_type) "
            "VALUES('H1','Study','thesis','rule','[]','[]','research','operator')"
        )
        conn.execute("INSERT INTO strategies(id,name,hypothesis_id) VALUES('S1','Study','H1')")
        conn.execute("UPDATE agent_tasks SET strategy_id='S1' WHERE id=?", (created["id"],))
        conn.execute(
            "INSERT INTO backtest_results(result_id,strategy_id,result_type,symbol,timeframe,metrics_json,"
            "config_json,created_at) VALUES('R1','S1','holdout','BTC/USDT','1h','{}',?,datetime('now'))",
            (json.dumps({"holdout_spent": True, "request": {"family": "range", "cutoff": _CUTOFF}}),),
        )
    # The other claim never durably finished. No cleanup/finally handlers run.
    anchor.execute("UPDATE agent_tasks SET status='done' WHERE id=78")
    assert anchor.in_transaction
    os._exit(71)


def _one_reader_wins() -> None:
    from forven import db
    from forven.agent_claims import ClaimLost, start_claim

    ready = Barrier(2)

    def claim() -> list[dict]:
        ready.wait(timeout=15)
        return db.claim_pending_agent_tasks("researcher")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(claim), pool.submit(claim)
        task, = first.result() + second.result()
    assert task["id"] == 78 and json.loads(task["output_data"])["restart_requeues"] == 1
    with db.get_db_immediate() as conn:
        owner = start_claim(conn, "researcher", task, pending_handoff=False)
        with pytest.raises(ClaimLost):
            start_claim(conn, "researcher", task, pending_handoff=False)
        assert conn.execute(
            "UPDATE agent_tasks SET status='done' WHERE id=78 AND started_at=? AND status='running'",
            (owner.started_at,),
        ).rowcount == 1


def _restart(home: Path, *, first: bool) -> None:
    from forven import db, secret_storage, workspace
    from forven.agent_billing import BillingHold, reserve_call, settle_call
    from forven.bot_factory.memory import BotMemory
    from forven.research_holdout import utc
    from forven.robustness.engine import holdout_family_shots
    from forven.strategy_creation import CREATION_AGENT_ID, submit_idea

    assert db.kv_get("forven:settings") == _SETTINGS
    assert secret_storage.decrypt_secret(db.kv_get("recovery_probe")) == "synthetic test value"
    assert workspace.read_workspace("notes.md") == FILES["workspace/notes.md"]
    assert (home.parent / CUSTOM).read_bytes() == ORIGINAL_CODE
    check_sidecars(home, _SETTINGS)
    note, = BotMemory("paper").recall("observation")
    assert note["text"] == "Isolated observation"
    assert holdout_family_shots("range", utc(_CUTOFF)) == 1

    counts = db.recover_dangling_runtime_tasks()
    if first:
        assert counts["agent_completed"] == counts["agent_requeued"] == counts["agent_blocked"] == 1
        assert sum(counts.values()) == 3
        _one_reader_wins()
    else:
        assert sum(counts.values()) == 0
    replay = submit_idea(**_IDEA)
    assert replay["disposition"] == "reused"
    assert db.claim_pending_agent_tasks(CREATION_AGENT_ID) == db.claim_pending_agent_tasks("researcher") == []
    with db.get_db() as conn:
        assert dict(conn.execute("SELECT id,status FROM agent_tasks")) == {
            replay["task_id"]: "done", 77: "blocked", 78: "done", 79: "blocked",
        }
        assert db.unresolved_agent_call(conn, 77)
        call_id, = conn.execute("SELECT id FROM agent_model_calls").fetchone()
    settle_call(call_id, _USAGE)
    with pytest.raises(BillingHold):
        reserve_call("openai", "gpt-4o-mini", task_id=77, agent_id="researcher", token="fake")


def _worker(stage: str) -> None:
    def offline(event: str, args: tuple) -> None:
        if event in {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname"}:
            raise AssertionError("Network access forbidden during recovery")

    sys.addaudithook(offline)
    from forven import config, db, migrations

    home = Path.cwd() / "profile"
    assert home == config.FORVEN_HOME and db.FORVEN_DB == home / "forven.db"
    if stage == "seed":
        _seed_and_stop(home)

    def upgrade(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE recovery_probe(id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO recovery_probe VALUES (1)")
        if stage == "interrupt":
            conn.execute("DELETE FROM idea_submissions")
            conn.execute("DELETE FROM agent_call_reservations")
            conn.execute("DELETE FROM backtest_results")
            os._exit(72)

    if stage != "rollback":
        migrations.MIGRATIONS.append(migrations.Migration(_MIGRATION, upgrade))
    db.init_db()
    assert db.kv_get(db.SCHEMA_MIGRATION_FAILED_KV_KEY) is None
    if stage == "commit":
        os._exit(73)
    _restart(home, first=stage in {"first", "rollback"})


def _run(root: Path, stage: str, expected: int = 0) -> None:
    # A new interpreter is essential. No inherited credentials, cached key,
    # provider configuration, queue ownership, or process-local DB handles.
    root = root.resolve()
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR") if k in os.environ}
    env.update(
        HOME=str(root), USERPROFILE=str(root), FORVEN_HOME=str(root / "profile"),
        LOCALAPPDATA=str(root / "keys"), XDG_CONFIG_HOME=str(root / "keys"),
        FORVEN_DATA_DIR=str(root / "profile-external/ohlcv"),
        FORVEN_REPO_RESULTS_DIR=str(root / "profile-external/results"),
        OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1",
    )
    process = subprocess.run(
        [sys.executable, "-I", "-B", "-c",
         "import sys; sys.path.insert(0, sys.argv[1]); "
         "from tests.test_local_restore_rehearsal import _worker; _worker(sys.argv[2])",
         str(Path(__file__).resolve().parents[1]), stage],
        cwd=root, env=env, capture_output=True, text=True, timeout=90,
    )
    assert process.returncode == expected, (stage, process.stderr[-1500:])


def _manifest(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).digest()
            for p in root.rglob("*") if p.is_file()}


def _verify(root: Path, *, migrated: bool) -> list[tuple]:
    home = root / "profile"
    for name in ("forven_lab.db", "bot-memory.sqlite3"):
        with closing(sqlite3.connect((home / name).as_uri() + "?mode=ro", uri=True)) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    return _verify_main(home / "forven.db", migrated=migrated)


def _verify_main(path: Path, *, migrated: bool) -> list[tuple]:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE name=?", (_MIGRATION,)).fetchone()[0] == migrated
        assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name='recovery_probe'").fetchone()[0] == migrated
        if migrated:
            assert conn.execute("SELECT * FROM recovery_probe").fetchall() == [(1,)]
        assert conn.execute("SELECT id FROM strategies").fetchall() == [("S1",)]
        assert conn.execute("SELECT result_id FROM backtest_results").fetchall() == [("R1",)]
        assert conn.execute("SELECT status FROM approvals").fetchall() == [("pending_approval",)]
        submission, = conn.execute("SELECT submission_id,task_id FROM idea_submissions").fetchall()
        submission_id, task_id = submission
        assert submission_id == _IDEA["submission_id"]
        assert conn.execute("SELECT task_id,state FROM agent_call_reservations ORDER BY task_id").fetchall() == [
            (task_id, "settled"), (77, "pending"),
        ]
        assert conn.execute("SELECT task_id,cost_usd FROM agent_model_calls").fetchall() == [(task_id, 0.0021)]
        assert conn.execute("SELECT cost_usd FROM agent_spend_daily").fetchall() == [(0.0021,)]
        return [row for table in ("idea_submissions", "agent_call_reservations", "agent_model_calls",
                                  "agent_spend_daily", "approvals", "backtest_results")
                for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def test_interrupted_profile_upgrade_and_two_restarts(tmp_path: Path) -> None:
    original = tmp_path / "source"
    original.mkdir()
    _run(original, "seed", 71)
    snapshot = shutil.copytree(original, tmp_path / "backup")
    digest = _manifest(original)
    assert digest == _manifest(snapshot)
    assert {"profile/forven.db-wal", "profile/forven.db-shm"} <= digest.keys()
    assert len(list((snapshot / "keys").rglob(".forven_key"))) == 1
    # Prove the test actually requires the log, not just two empty sidecars.
    incomplete = shutil.copyfile(snapshot / "profile/forven.db", tmp_path / "without-log.db")
    with closing(sqlite3.connect(incomplete.as_uri() + "?immutable=1", uri=True)) as conn:
        assert conn.execute("SELECT count(*) FROM idea_submissions").fetchone()[0] == 0
    trial = shutil.copytree(snapshot, tmp_path / "trial")
    assert _manifest(trial) == digest
    receipts = _verify(trial, migrated=False)
    _run(trial, "interrupt", 72)
    assert _verify(trial, migrated=False) == receipts
    backup, = (trial / "profile/backups/database").glob("forven-pre-migration-*.db")
    assert _verify_main(backup, migrated=False) == receipts
    _run(trial, "commit", 73)
    assert _verify(trial, migrated=True) == receipts
    for restart in ("first", "second"):
        _run(trial, restart)
        assert _verify(trial, migrated=True) == receipts
    rollback = shutil.copytree(snapshot, tmp_path / "rollback")
    _run(rollback, "rollback")
    assert _verify(rollback, migrated=False) == receipts
    assert _verify(trial, migrated=True) == receipts
    assert _manifest(original) == _manifest(snapshot) == digest
