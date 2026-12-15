"""A read, decision and related settings updates must survive competing writers."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from forven import db


def test_write_scope_shares_a_snapshot_and_publishes_only_after_commit(forven_db: object) -> None:
    db.kv_set("test:paper", {"active": False})
    before = db.kv_write_generation()
    with db.kv_read_scope() as outer:
        with db.kv_write_scope() as writer:
            assert writer.in_transaction and writer is not outer
            db.kv_set("test:paper", {"active": True})
            db.kv_set_many({"test:state": 1, "test:before": 2})
            with db.kv_read_scope() as inner:
                assert inner is writer
                assert db.kv_get("test:paper") == {"active": True}
                assert db.kv_get("test:state") == 1
            assert db.kv_write_generation() == before
            with ThreadPoolExecutor(max_workers=1) as executor:
                assert executor.submit(db.kv_get, "test:paper").result(timeout=3) == {"active": False}
        assert db.kv_write_generation() == before + 1
        with db.kv_read_scope() as inner:
            assert inner is outer
            assert db.kv_get("test:paper") == {"active": True}


def test_write_scope_rolls_back_deletes_and_resets_thread_state(forven_db: object) -> None:
    db.kv_set("test:existing", 1)
    before = db.kv_write_generation()
    with pytest.raises(RuntimeError, match="no commit"), db.kv_write_scope():
        db.kv_delete("test:existing")
        db.kv_set_many({"test:staged": 2})
        assert db.kv_get("test:existing") is None
        assert db.kv_get("test:staged") == 2
        raise RuntimeError("no commit")
    assert db.kv_write_generation() == before
    assert db.kv_get("test:existing") == 1
    assert db.kv_get("test:staged") is None
    db.kv_set("test:staged", 3)
    assert db.kv_get("test:staged") == 3


def test_competing_writers_do_not_restore_stale_risk_fields(forven_db: object) -> None:
    barrier = Barrier(8)

    def change(index: int) -> None:
        barrier.wait(timeout=10)
        with db.kv_write_scope():
            settings = db.kv_get("test:settings", {})
            settings[str(index)] = index
            db.kv_set("test:settings", settings)

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(change, range(8)))
    assert db.kv_get("test:settings") == {str(i): i for i in range(8)}


def test_write_scope_refuses_nested_transactions_without_waiting_for_itself(forven_db: object) -> None:
    with db.kv_write_scope(), pytest.raises(RuntimeError, match="nested"), db.kv_write_scope():
        pytest.fail("outer transaction would never release the writer")


def test_write_scope_accepts_a_bounded_wait_without_mutating_the_normal_default(forven_db: object) -> None:
    import sqlite3

    db.kv_set("test:critical", {"held": True})
    generation = db.kv_write_generation()
    with db.get_db_immediate() as owner:
        assert owner.execute("PRAGMA busy_timeout").fetchone()[0] == 60_000
        with pytest.raises(sqlite3.OperationalError, match="locked"), db.kv_write_scope(timeout_seconds=0.025):
            pytest.fail("Another connection owns the SQLite writer")
    assert generation == db.kv_write_generation()
    with db.kv_write_scope(timeout_seconds=0.025) as short:
        assert short.execute("PRAGMA busy_timeout").fetchone()[0] == 25
        assert db.kv_get("test:critical") == {"held": True}
    with db.kv_write_scope() as regular:
        assert regular.execute("PRAGMA busy_timeout").fetchone()[0] == 60_000
