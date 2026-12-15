"""The owner of a saved workflow, ledger or probation must survive a restart."""

from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

from forven import backups, config, db
from forven.gauntlet.store import create_or_get_workflow
from forven.strategy_references import container_owner


@pytest.fixture(autouse=True)
def _isolated_snapshots(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backups, "FORVEN_HOME", db.FORVEN_HOME)
    monkeypatch.setattr(backups, "FORVEN_DB", db.FORVEN_DB)


def _insert(conn: sqlite3.Connection, sid: str, *, stage: str = "quick_screen",
            owner: str = "manual", source: str = "manual", base: int | None = None) -> None:
    conn.execute(
        """INSERT INTO strategies(id,name,type,runtime_type,stage,status,owner,source,base_id,symbol,timeframe)
           VALUES (?,?,'adl','adl',?,?,?,?,?,'BTC/USDT','1h')""", (sid, sid, stage, stage, owner, source, base),
    )


def _stored() -> dict[str, list[tuple]]:
    tables = (
        "gauntlet_workflows", "gauntlet_steps", "gauntlet_events", "gauntlet_artifacts",
        "strategy_recovery_state", "strategy_recovery_events", "strategy_probation", "strategy_events",
        "migration_snapshots", "backtest_results", "gate_rejections", "deepdive_threads", "data_gap_links",
        "custom_reference",
    )
    with db.get_db() as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        return {table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")] for table in tables}


@pytest.mark.parametrize("sid", ["manual-7", "S12", "s00221", "custom__old", "S00042"])
def test_existing_owners_and_evidence_survive_repeated_startup(forven_db: Path, sid: str) -> None:
    with db.get_db() as conn:
        _insert(conn, sid, stage="gauntlet", base=9)
        _insert(conn, "S00041", stage="paper", base=41)
        conn.execute("UPDATE strategies SET parent_strategy_id=? WHERE id='S00041'", (sid,))
        conn.execute("INSERT INTO strategy_events(strategy_id,to_state) VALUES (?,'gauntlet')", (sid,))
        conn.execute("INSERT INTO strategy_recovery_state(strategy_id) VALUES (?)", (sid,))
        conn.execute(
            "INSERT INTO strategy_recovery_events(strategy_id,event_type,event_status) VALUES (?,'scan','pending')",
            (sid,),
        )
        conn.execute("INSERT INTO gate_rejections(strategy_id,gate,reason_code) VALUES (?,'gate','measured')", (sid,))
        conn.execute("INSERT INTO deepdive_threads(id,strategy_id,created_at,updated_at) VALUES ('t',?,'t','t')", (sid,))
        conn.execute("INSERT INTO backtest_results(result_id,strategy_id) VALUES ('R1',?)", (sid,))
        conn.execute("INSERT INTO data_gaps(id,title,category,missing_dataset,dedupe_key) VALUES ('d','d','d','d','d')")
        conn.execute("INSERT INTO data_gap_links(id,data_gap_id,strategy_id) VALUES ('g','d',?)", (sid,))
        conn.execute("CREATE TABLE custom_reference(owner TEXT REFERENCES strategies(id) ON DELETE CASCADE)")
        conn.execute("INSERT INTO custom_reference VALUES (?)", (sid,))
        db.save_migration_snapshot(conn, sid, "before")
        conn.execute("UPDATE container_counters SET next_val=500 WHERE prefix='S'")
    workflow = create_or_get_workflow(strategy_id=sid)
    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO gauntlet_artifacts(workflow_id,artifact_type,created_at) VALUES (?,'original','t')",
            (workflow["id"],),
        )
    before = _stored()
    db.init_runtime_db()
    db.init_runtime_db()
    assert _stored() == before
    assert create_or_get_workflow(strategy_id=sid)["id"] == workflow["id"]
    with db.get_db() as conn:
        assert conn.execute("SELECT parent_strategy_id FROM strategies WHERE id='S00041'").fetchone()[0] == sid
        assert conn.execute("SELECT COUNT(*) FROM strategies").fetchone()[0] == 2
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0] == "gauntlet"
        assert db.next_container_id(conn, "S") == "S00500"


@pytest.mark.parametrize("stage", ["paper", "live_graduated", "deployed", "archived"])
def test_legacy_manual_identity_keeps_probation_and_position_owner(forven_db: Path, stage: str) -> None:
    sid = "legacy-manual"
    with db.get_db() as conn:
        _insert(conn, sid, stage=stage)
        conn.execute("INSERT INTO strategy_probation(strategy_id,state,size_pct) VALUES (?,'paused',12)", (sid,))
        conn.execute(
            "INSERT INTO portfolio_positions(trade_id,asset,direction,strategy,strategy_id,risk_pct) "
            "VALUES ('E0011','BTC','long',?,?,1)", (sid, sid),
        )
        conn.execute(
            "INSERT INTO trades(id,asset,strategy,strategy_id,status,direction) VALUES ('E0011','BTC',?,?,'OPEN','long')",
            (sid, sid),
        )
    db.init_runtime_db()
    with db.get_db() as conn:
        row = conn.execute(
            """SELECT s.id, s.stage, p.state, p.size_pct FROM strategies s
               JOIN strategy_probation p ON p.strategy_id=s.id JOIN trades t ON t.strategy_id=s.id
               JOIN portfolio_positions r ON r.strategy_id=s.id WHERE t.status='OPEN'""",
        ).fetchone()
        assert row and tuple(row) == (sid, "live_graduated" if stage == "deployed" else stage, "paused", 12)


@pytest.mark.parametrize("version", [None, 9, 28])
def test_unversioned_and_legacy_research_survive_upgrade(forven_db: Path, version: int | None) -> None:
    with db.get_db() as conn:
        _insert(conn, "legacy-study")
        conn.execute("INSERT INTO backtest_results(result_id,strategy_id) VALUES ('R1','legacy-study')")
        if version is None:
            conn.execute("DROP TABLE schema_version")
        else:
            conn.execute("DELETE FROM schema_version WHERE version>?", (version,))
            conn.execute("INSERT OR IGNORE INTO schema_version VALUES (?)", (version,))
    db.init_runtime_db()
    with db.get_db() as conn:
        assert conn.execute("SELECT id FROM strategies").fetchone()[0] == "legacy-study"
        assert conn.execute("SELECT strategy_id FROM backtest_results").fetchone()[0] == "legacy-study"
        assert conn.execute("SELECT count(*) FROM archived_strategies").fetchone()[0] == 0
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_existing_canonical_number_wins_over_template_with_the_same_base(forven_db: Path) -> None:
    with db.get_db() as conn:
        _insert(conn, "adl", owner="system", source="prebuilt", stage="prebuilt", base=1)
        _insert(conn, "S00001", stage="paper", base=1)
        conn.execute("UPDATE strategies SET created_at='2000-01-01' WHERE id='adl'")
        conn.execute("INSERT INTO backtest_results(result_id,strategy_id,config_json) VALUES ('R1','adl',?)",
                     ('{"strategy_id":"adl"}',))
    db.init_runtime_db()
    db.init_runtime_db()
    with db.get_db() as conn:
        assert tuple(conn.execute("SELECT stage,base_id FROM strategies WHERE id='S00001'").fetchone()) == ("paper", 1)
        owner = container_owner(conn, "adl", "R1")
        assert owner["id"] == "S00002"
        assert conn.execute("SELECT strategy_id FROM backtest_results WHERE result_id='R1'").fetchone()[0] == owner["id"]
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize("reference", ["foreign_key", "probation", "lab", "unreadable_lab", "workflow"])
def test_template_with_other_owners_keeps_its_id(forven_db: Path, reference: str) -> None:
    with db.get_db() as conn:
        _insert(conn, "adl", owner="system", source="prebuilt", stage="prebuilt")
        conn.execute("INSERT INTO backtest_results(result_id,strategy_id,config_json) VALUES ('R1','adl',?)",
                     ('{"strategy_id":"adl"}',))
        if reference == "foreign_key":
            conn.execute("CREATE TABLE custom_reference(owner TEXT REFERENCES strategies(id) ON DELETE CASCADE)")
            conn.execute("INSERT INTO custom_reference VALUES ('adl')")
        elif reference == "probation":
            conn.execute("INSERT INTO strategy_probation(strategy_id,state,size_pct) VALUES ('adl','paused',12)")
    if reference == "workflow":
        create_or_get_workflow(strategy_id="adl")
    if reference == "lab":
        with closing(sqlite3.connect(config.FORVEN_LAB_DB)) as lab, lab:
            lab.execute("CREATE TABLE lab_selection_event(champion_strategy_id TEXT)")
            lab.execute("INSERT INTO lab_selection_event VALUES ('adl')")
    if reference == "unreadable_lab":
        config.FORVEN_LAB_DB.write_bytes(b"unreadable lab")
    original = config.FORVEN_LAB_DB.read_bytes() if config.FORVEN_LAB_DB.exists() else None
    db.init_runtime_db()
    with db.get_db() as conn:
        assert conn.execute("SELECT id FROM strategies").fetchone()[0] == "adl"
        assert conn.execute("SELECT strategy_id FROM backtest_results").fetchone()[0] == "adl"
        if reference == "foreign_key":
            assert conn.execute("SELECT owner FROM custom_reference").fetchone()[0] == "adl"
        if reference == "workflow":
            assert conn.execute("SELECT strategy_id FROM gauntlet_workflows").fetchone()[0] == "adl"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    if original is not None:
        assert config.FORVEN_LAB_DB.read_bytes() == original


@pytest.mark.parametrize("execution", ["deployed", "position", "trade"])
def test_ancient_execution_book_pauses_before_reset_or_activation(forven_db: Path, execution: str) -> None:
    with db.get_db() as conn:
        _insert(conn, "legacy", stage="deployed" if execution == "deployed" else "quick_screen")
        conn.execute("DELETE FROM schema_version WHERE version>9")
        conn.execute("INSERT OR IGNORE INTO schema_version VALUES (9)")
        if execution == "trade":
            conn.execute("INSERT INTO trades(id,strategy,asset,direction,status) VALUES ('E001','legacy','BTC','long','OPEN')")
        if execution == "position":
            conn.execute(
                "INSERT INTO portfolio_positions(trade_id,asset,direction,strategy,risk_pct) VALUES ('E001','BTC','long','legacy',1)"
            )
    with pytest.raises(RuntimeError, match="Reconcile the pre-v10 execution book"):
        db.init_runtime_db()
    with db.get_db() as conn:
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 9
        assert tuple(conn.execute("SELECT id,stage FROM strategies").fetchone()) == (
            "legacy", "deployed" if execution == "deployed" else "quick_screen",
        )
        assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == int(execution == "trade")
        assert conn.execute("SELECT COUNT(*) FROM portfolio_positions").fetchone()[0] == int(execution == "position")


def test_old_short_id_cannot_take_a_canonical_owners_number(forven_db: Path) -> None:
    with db.get_db() as conn:
        _insert(conn, "S1")
        _insert(conn, "S00001")
        _insert(conn, "S" + "9" * 34)
        conn.execute("UPDATE strategies SET created_at='2000-01-01' WHERE id='S1'")
    db.init_runtime_db()
    db.init_runtime_db()
    with db.get_db() as conn:
        numbers = dict(conn.execute("SELECT id,base_id FROM strategies"))
        assert len(numbers) == 3 and len(set(numbers.values())) == 3
        assert numbers["S00001"] == 1
        assert db.next_container_id(conn, "S") == "S00004"


def test_rekey_does_not_delete_template_or_reparent_another_owners_evidence(forven_db: Path) -> None:
    with db.get_db() as conn:
        _insert(conn, "adl", owner="system", source="prebuilt", stage="prebuilt")
        conn.execute(
            "INSERT INTO backtest_results(result_id,strategy_id,config_json) VALUES ('R1','adl',?)",
            ('{"strategy_id":"adl"}',),
        )
        conn.execute("INSERT INTO backtest_runs(run_id,strategy_id) VALUES ('B00001','adl')")
        conn.execute("INSERT INTO strategy_probation(strategy_id,state,size_pct) VALUES ('S00001','demoted',7)")
        conn.execute(
            """CREATE TRIGGER no_owner_loss BEFORE DELETE ON strategies BEGIN
               SELECT RAISE(ABORT,'must not delete a strategy to change a key'); END"""
        )
    db.init_runtime_db()
    with db.get_db() as conn:
        assert conn.execute("SELECT id FROM strategies").fetchone()[0] == "adl"
        assert conn.execute("SELECT strategy_id FROM backtest_results WHERE result_id='R1'").fetchone()[0] == "adl"
        assert tuple(conn.execute("SELECT strategy_id,size_pct FROM strategy_probation").fetchone()) == ("S00001", 7)
        conn.execute("UPDATE strategies SET base_id=2")
    db.init_runtime_db()
    db.init_runtime_db()
    with db.get_db() as conn:
        assert conn.execute("SELECT id FROM strategies").fetchone()[0] == "S00002"
        assert conn.execute("SELECT strategy_id FROM backtest_runs").fetchone()[0] == "S00002"
        assert tuple(conn.execute(
            "SELECT strategy_id,config_json FROM backtest_results WHERE result_id='R1'"
        ).fetchone()) == ("S00002", '{"strategy_id":"adl"}')
        assert container_owner(conn, "adl", "R1")["id"] == "S00002"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
