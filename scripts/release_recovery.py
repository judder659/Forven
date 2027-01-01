"""Rehearse an upgrade from a pinned release with disposable data and a rollback.

Run from a checkout with full history and test dependencies. The script uses
separate processes for each version and never starts an application service.
Use --working-tree to test trusted local source without making a commit.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from contextlib import closing
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from time import perf_counter
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
BASES = {
    "v0.6.0": "c5c8e5fc5b1d7245d9bc6498eba3368a26945ff0",
    "v0.7.0": "e15479c802b733baa81ccd32b928e61374ae7b87",
    "v1.0.0": "09a86707865cf62d403b3f92f723125dcc44425d",
    "v1.1.0": "5abd48032bae400eb082054de116d5ff5d6600c3",
    "v1.2.0": "4affff39e94ac31834ca0b5f300fbbc16cdbda53",
}
ARCHIVED_MEMORY = Path("chroma/bots/chroma.sqlite3")
FILES = {
    "config.json": '{"execution_mode":"paper","initial_capital":1000}',
    "workspace/notes.md": "Synthetic workspace note",
    "auth.json": '{"profiles":{},"fixture":"before"}',
    "chroma/bots/fixture.txt": "Synthetic opaque memory file",
}
SETTINGS = {"mode": "simulation", "test": 42}
CUSTOM = Path("forven/strategies/custom/recovery_sample.py")
ORIGINAL_CODE = b"# Disposable user strategy fixture\nWINDOW = 12\n"
UPDATED_CODE = ORIGINAL_CODE.replace(b"12", b"24")
UPDATED_FILES = {
    **FILES,
    "workspace/notes.md": "Note edited after upgrade",
    "auth.json": '{"profiles":{},"fixture":"after"}',
    "chroma/bots/fixture.txt": "Edited synthetic opaque memory file",
}
UPDATED_SETTINGS = {**SETTINGS, "test": 43}


def require(condition: object, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def external_dir(home: Path) -> Path:
    return home.with_name(home.name + "-external")


def check_sidecars(home: Path, settings: dict, *, write: bool = False) -> None:
    """Use the current phase's package to resolve, write and reopen private data."""
    from forven import config, data, lab_db
    import pyarrow as pa
    import pyarrow.parquet as pq

    external = external_dir(home)
    require(config.FORVEN_LAB_DB.resolve() == home / "forven_lab.db", "unexpected lab path")
    require(data.DATA_DIR.resolve() == external / "ohlcv", "unexpected price path")
    require(config.repo_results_dir().resolve() == external / "results", "unexpected result path")
    price = data.DATA_DIR / "SOL-USDT" / "1h.parquet"
    result = config.repo_results_dir() / "BT-00000.json"
    marker = settings["test"]
    if write:
        lab_db.set_lab_meta("recovery_fixture", settings)
        price.parent.mkdir(exist_ok=True, parents=True)
        result.parent.mkdir(exist_ok=True, parents=True)
        pq.write_table(pa.table({"close": [float(marker)]}), price)
        result.write_text(json.dumps({"id": "BT-00000", "test": marker}), encoding="utf-8")
    require(lab_db.get_lab_meta("recovery_fixture") == settings, "lab metadata changed")
    with lab_db.get_lab_db() as conn:
        require(conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "lab database corruption")
        require(not conn.execute("PRAGMA foreign_key_check").fetchall(), "lab foreign key violation")
    require(pq.read_table(price).to_pydict() == {"close": [float(marker)]}, "market file changed")
    require(json.loads(result.read_text(encoding="utf-8")) == {"id": "BT-00000", "test": marker},
            "saved result changed")


def seed_legacy_memory(path: Path) -> None:
    """Seed the materialized metadata projection read by the offline legacy importer."""
    with closing(sqlite3.connect(path)) as store, store:
        store.executescript("""
            CREATE TABLE collections(id TEXT, name TEXT);
            CREATE TABLE collection_metadata(collection_id TEXT, key TEXT, str_value TEXT);
            CREATE TABLE segments(id TEXT, collection TEXT, scope TEXT);
            CREATE TABLE embeddings(id INTEGER, segment_id TEXT, embedding_id TEXT);
            CREATE TABLE embedding_metadata(id INTEGER, key TEXT, string_value TEXT,
                                            int_value INTEGER, float_value REAL, bool_value INTEGER);
            CREATE TABLE max_seq_id(segment_id TEXT, seq_id INTEGER);
            CREATE TABLE embeddings_queue(topic TEXT, seq_id INTEGER);
            INSERT INTO collections VALUES('old', 'bot-recovery-bot');
            INSERT INTO collection_metadata VALUES('old', 'bot_id', 'recovery-bot');
            INSERT INTO segments VALUES('seg', 'old', 'METADATA');
            INSERT INTO embeddings VALUES(1, 'seg', 'old-observation');
            INSERT INTO embedding_metadata VALUES
              (1, 'chroma:document', 'Legacy observation', NULL, NULL, NULL),
              (1, 'bot_id', 'recovery-bot', NULL, NULL, NULL),
              (1, 'timestamp', '2025-01-01T00:00:00+00:00', NULL, NULL, NULL),
              (1, 'test', NULL, 42, NULL, NULL);
            INSERT INTO max_seq_id VALUES('seg', 1);
            INSERT INTO embeddings_queue VALUES('persistent://default/default/old', 1);
        """)


def original_digest(path: Path, expected_schema: int) -> bytes:
    """Compare committed content, including the old schema, without relying on WAL page layout."""
    digest = hashlib.sha256()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        require(conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "rollback database corruption")
        require(not conn.execute("PRAGMA foreign_key_check").fetchall(), "rollback foreign key violation")
        require(conn.execute("SELECT max(version) FROM schema_version").fetchone()[0] == expected_schema,
                "wrong rollback version")
        require(conn.execute("SELECT count(*) FROM backtest_results").fetchone()[0] == 5001, "wrong rollback count")
        for query in (
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name",
            "SELECT * FROM schema_migrations ORDER BY name",
            "SELECT * FROM strategies ORDER BY id",
            "SELECT * FROM kv WHERE key='drill_settings'",
            "SELECT * FROM backtest_results ORDER BY result_id",
        ):
            for row in conn.execute(query):
                digest.update(repr(row).encode())
    return digest.digest()


def verify_portfolio(stage: str) -> None:
    """A restored candidate retains receipts and holds. The old snapshot has neither."""
    from forven import db

    if stage in {"original", "rollback"}:
        with db.get_db() as conn:
            require(not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name IN ('portfolio_strict_intents','portfolio_inputs')"
            ).fetchone(), "candidate exposure or receipt leaked into the old snapshot")
        return
    from forven.portfolio import confirmation, examples, ledger
    from forven.portfolio.models import encode

    batch = examples.batch()
    if stage == "upgrade":
        ledger.persist(batch, db.get_db_immediate)
        # Deliberately orphaned, synthetic preflight. A missing trade must
        # never allow a restoration to silently free an unresolved claim.
        with db.get_db_immediate() as conn:
            conn.execute("""INSERT INTO portfolio_strict_preflights
                (trade_id,attempt,terms,leverage,is_cross,claimed_ms,units,worst_price,upper_price,stop,reserved_usd)
                VALUES('unresolved','fake','terms',1,1,1000,'100','10','11','9','100')""")
            conn.execute("""INSERT INTO portfolio_strict_intents(event_key,trade_id)
                            VALUES('recovery-event','unresolved')""")
    with db.get_db() as conn:
        require(ledger.load(conn, batch.batch_id) == batch, "portfolio input changed")
        expected = sorted(encode(d) for d in ledger.evaluations(batch)["decisions"])
        received = sorted(r[0] for r in conn.execute(
            "SELECT payload FROM portfolio_decisions WHERE batch_id=?", (batch.batch_id,)
        ))
        require(received == expected, "portfolio receipt changed")
        require(confirmation.detached(conn), "unresolved claim lost on restore")
        require(conn.execute(
            "SELECT reserved_usd FROM portfolio_strict_preflights WHERE trade_id='unresolved'"
        ).fetchone()[0] == "100", "reserved loss changed")
        require(not conn.execute("SELECT 1 FROM portfolio_owners").fetchone(), "unexpected execution owner")
    print(f"{stage} verified {len(expected)} portfolio receipts and the unresolved hold", flush=True)


def verify_phase(stage: str, source: Path, home: Path, base: str) -> None:
    from release_soak import seed

    sys.path.insert(0, str(source))
    from forven import db

    require(Path(db.__file__).resolve().parent.parent == source, "wrong code revision imported")
    require(db.FORVEN_DB.resolve() == home / "forven.db", "unexpected database path")
    backup_dir = home / "backups/database"
    previous = set(backup_dir.glob("forven-pre-migration-*.db"))
    upgraded = stage in {"upgrade", "restore", "forward"}
    # 1.x already has SQLite bot memory and the current bulk schema number.
    # Its pending named migrations must still trigger a verified backup.
    has_sqlite_memory = base.startswith("v1.")
    original_schema = 29 if has_sqlite_memory else 28
    started = perf_counter()
    if upgraded or has_sqlite_memory:
        db.init_runtime_db()
    else:
        db.init_db()
    elapsed = perf_counter() - started
    if stage == "upgrade":
        added = set(backup_dir.glob("forven-pre-migration-*.db")) - previous
        require(len(added) == 1, "missing or repeated automatic upgrade backup")
        snapshot = added.pop()
        require(original_digest(snapshot, original_schema)
                == original_digest(home.parent / "before/home/forven.db", original_schema),
                "automatic upgrade backup differs from the original database")
        # Use the verified automatic copy for the old application's rollback.
        shutil.copyfile(snapshot, home.parent / "automatic.db")
        started = perf_counter()
        db.init_runtime_db()
        restart = perf_counter() - started
        require(set(backup_dir.glob("forven-pre-migration-*.db")) == previous | {snapshot},
                "ordinary startup created another upgrade backup")
        print(f"Schema upgrade {elapsed * 1000:.1f} ms, restart {restart * 1000:.1f} ms, "
              f"verified automatic snapshot {snapshot.stat().st_size:,} bytes", flush=True)
    if stage == "original":
        seed_legacy_memory(home / ARCHIVED_MEMORY)
        seed(db)
        db.kv_set("drill_settings", SETTINGS)
        check_sidecars(home, SETTINGS, write=True)
    # Verify the pre-upgrade state before writing anything new. The rollback
    # copy must remain separate from the newer evidence which needs review.
    if stage == "upgrade":
        check_sidecars(home, SETTINGS)
        require(db.kv_get("drill_settings") == SETTINGS, "settings lost on upgrade")
        require((source / CUSTOM).read_bytes() == ORIGINAL_CODE, "custom strategy lost on upgrade")
        for name, value in FILES.items():
            require((home / name).read_text(encoding="utf-8") == value, f"{name} lost on upgrade")
        with db.get_db() as conn:
            conn.execute("""INSERT INTO backtest_results
                (result_id,strategy_id,result_type,symbol,timeframe,start_date,end_date,metrics_json,config_json,created_at)
                VALUES ('BT-05001','S00147','backtest','SOL/USDT','1h','2024-01-01','2025-01-01',?,'{}','2026-02-01')""",
                (json.dumps({"total_return_pct": 5001, "win_rate": 0.4}),))
        db.kv_set("drill_settings", UPDATED_SETTINGS)
        (source / CUSTOM).write_bytes(UPDATED_CODE)
        for name, value in UPDATED_FILES.items():
            if value != FILES[name]:
                (home / name).write_text(value, encoding="utf-8")
        check_sidecars(home, UPDATED_SETTINGS, write=True)
    if not upgraded or (source / "forven/portfolio/schema.py").is_file():
        verify_portfolio(stage)
    count = 5002 if upgraded else 5001
    check_sidecars(home, UPDATED_SETTINGS if upgraded else SETTINGS)
    require(db.kv_get("drill_settings") == (UPDATED_SETTINGS if upgraded else SETTINGS), "settings changed")
    require((source / CUSTOM).read_bytes() == (UPDATED_CODE if upgraded else ORIGINAL_CODE), "wrong custom source")
    for name, value in (UPDATED_FILES if upgraded else FILES).items():
        require((home / name).read_text(encoding="utf-8") == value, f"{name} changed")
    with db.get_db() as conn:
        require(conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "database corruption")
        require(not conn.execute("PRAGMA foreign_key_check").fetchall(), "foreign key violation")
        index = conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' "
                             "AND name='idx_backtest_results_result_type'").fetchone()
        require(bool(index) == (upgraded or base != "v0.6.0"), "unexpected result-type index")
        version = conn.execute("SELECT max(version) FROM schema_version").fetchone()[0]
        require(version == (db.SCHEMA_VERSION if upgraded else original_schema), "unexpected schema version")
        require(not upgraded or version >= 29, "candidate skipped its upgrade boundary")
        rows = conn.execute("""SELECT result_id, metrics_json FROM backtest_results
            JOIN strategies ON strategies.id = strategy_id WHERE strategies.name='Sample'
            ORDER BY result_id""").fetchall()
        require(len(rows) == count, "strategy or history lost")
        for i, (key, metrics) in enumerate(rows):
            require(key == f"BT-{i:05d}" and json.loads(metrics) == {"total_return_pct": i, "win_rate": 0.4},
                    "incorrect backtest result")
    if upgraded or has_sqlite_memory:
        from forven.bot_factory.memory import BotMemory

        memory = BotMemory("recovery-bot")
        if stage == "original":
            memory.store("Previous observation", {"test": 41})
        if stage == "upgrade":
            memory.store("Synthetic observation", {"test": 43})
        notes = memory.list_recent()
        expected_notes = ([41] if has_sqlite_memory else []) + [42] + ([43] if upgraded else [])
        require(sorted(note["metadata"]["test"] for note in notes) == expected_notes, "bot observation lost or duplicated")
        if has_sqlite_memory:
            require([note["text"] for note in memory.recall("previous")] == ["Previous observation"],
                    "pre-upgrade bot search index lost")
        require([note["text"] for note in memory.recall("synthetic")] == (["Synthetic observation"] if upgraded else []),
                "wrong bot search index after restore")
        require([note["text"] for note in memory.recall("legacy")] == ["Legacy observation"],
                "archived bot observation is not searchable")
        require(not BotMemory("different-bot").recall("observation"), "bot memory crossed owners")
        with closing(sqlite3.connect((home / "bot-memory.sqlite3").as_uri() + "?mode=ro", uri=True)) as store:
            require(store.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "bot memory corruption")
    else:
        require(not (home / "bot-memory.sqlite3").exists(), "candidate notes leaked into the old profile")
    if stage != "original":
        require((home / ARCHIVED_MEMORY).read_bytes() == (home.parent / "before/home" / ARCHIVED_MEMORY).read_bytes(),
                "archived bot metadata changed")
    if stage in {"original", "upgrade"}:
        snapshot = home.parent / ("before" if stage == "original" else "after")
        db.backup_db(snapshot / "home/forven.db")
        from forven import lab_db

        with lab_db.get_lab_db() as lab, closing(sqlite3.connect(snapshot / "home/forven_lab.db")) as target:
            lab.backup(target)
        if upgraded or has_sqlite_memory:
            with (closing(sqlite3.connect(home / "bot-memory.sqlite3")) as store,
                  closing(sqlite3.connect(snapshot / "home/bot-memory.sqlite3")) as target):
                store.backup(target)
        shutil.copytree(external_dir(home), snapshot / "external")
        shutil.copyfile(source / CUSTOM, snapshot / CUSTOM.name)
        for name in (*FILES, ARCHIVED_MEMORY):
            dest = snapshot / "home" / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(home / name, dest)
    print(f"{stage} passed for {count:,} records, strategy, custom source, settings, private files, external data, databases and memory state",
          flush=True)


def copy_working_source(destination: Path) -> None:
    """Copy package sources and templates only, excluding private strategy files."""
    listed = subprocess.check_output(
        ["git", "--no-optional-locks", "ls-files", "-z", "--cached", "--others",
         "--exclude-standard", "--", "forven", "templates"], cwd=ROOT,
    )
    for entry in listed.split(b"\0"):
        if not entry:
            continue
        relative = Path(os.fsdecode(entry))
        if relative.is_relative_to(CUSTOM.parent) and relative != CUSTOM.parent / "__init__.py":
            continue
        if relative.suffix not in {".py", ".md", ".pine"} and relative.as_posix() not in {
            "forven/_release_version.txt", "forven/param_allow_list.json"
        }:
            continue
        source = ROOT / relative
        if not source.exists():
            continue  # A tracked file may have been removed locally.
        require(source.resolve() == source and source.is_file(), "invalid working source path")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    require((destination / "forven/portfolio/schema.py").is_file(), "missing portfolio schema")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", choices=BASES, default="v0.6.0")
    parser.add_argument("--working-tree", action="store_true", help="Use local source instead of the HEAD archive")
    args = parser.parse_args()
    base = args.base
    with tempfile.TemporaryDirectory(prefix="forven-recovery-") as folder:
        temp = Path(folder).resolve()
        previous, candidate = temp / "base", temp / "candidate"
        current = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        label = f"local files based on {current}" if args.working_tree else current
        print(f"Testing {base} ({BASES[base]}) -> {label}", flush=True)
        for revision, path in ((BASES[base], previous), (current, candidate)):
            if args.working_tree and path == candidate:
                copy_working_source(path)
                continue
            archive = temp / "source.zip"
            subprocess.run(["git", "archive", "--format=zip", "-o", str(archive), revision,
                            "forven", "templates"], check=True, cwd=ROOT)
            with ZipFile(archive) as source:
                source.extractall(path)
        working = temp / "working"
        for name, text in FILES.items():
            (working / name).parent.mkdir(parents=True, exist_ok=True)
            (working / name).write_text(text, encoding="utf-8")

        (previous / CUSTOM).parent.mkdir(parents=True, exist_ok=True)
        (previous / CUSTOM).write_bytes(ORIGINAL_CODE)

        def run(stage: str, source: Path, home: Path) -> None:
            env = {k: v for k, v in os.environ.items()
                   if k in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "LANG", "TEMP", "TMP")}
            env.update(HOME=str(home), USERPROFILE=str(home), FORVEN_HOME=str(home), PYTHONNOUSERSITE="1")
            env.update(FORVEN_DATA_DIR=str(external_dir(home) / "ohlcv"),
                       FORVEN_REPO_RESULTS_DIR=str(external_dir(home) / "results"), FORVEN_ALLOW_MAINNET="0")
            code = ("import sys; sys.path.insert(0, sys.argv[1]); "
                    "from pathlib import Path; from release_recovery import verify_phase; "
                    "verify_phase(sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]), sys.argv[5])")
            subprocess.run([sys.executable, "-c", code, str(ROOT / "scripts"), stage, str(source), str(home), base],
                           cwd=source, env=env, check=True, timeout=180)

        run("original", previous, working)
        (candidate / CUSTOM).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(previous / CUSTOM, candidate / CUSTOM)
        run("upgrade", candidate, working)
        # Open the old snapshot with the old code only. Prove the newer copy
        # still opens separately after rollback, without replaying any actions.
        for stage, source, snapshot in (
            ("restore", candidate, "after"), ("rollback", previous, "before"), ("forward", candidate, "after")
        ):
            fresh = temp / stage
            shutil.copytree(temp / snapshot / "home", fresh)
            if stage == "rollback":
                shutil.copyfile(temp / "automatic.db", fresh / "forven.db")
            shutil.copytree(temp / snapshot / "external", external_dir(fresh))
            (source / CUSTOM).unlink()
            shutil.copyfile(temp / snapshot / CUSTOM.name, source / CUSTOM)
            run(stage, source, fresh)


if __name__ == "__main__":
    main()
