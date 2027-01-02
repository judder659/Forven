"""Upgrade the actual intermediate v1 layout, preserving raw and final evidence."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from forven import db, migrations, scanner
from forven.api_domains import live_fleet, paper, trading_journal
from forven.portfolio import (
    book,
    guards,
    ledger,
    observation,
    read_model,
    scanner_reporting,
)
from forven.portfolio.models import identity


def _catalog(conn: sqlite3.Connection) -> set[str]:
    return {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'portfolio_%' OR name='scanner_execution_results'"
        )
    }


def _downgrade(conn: sqlite3.Connection) -> None:
    conn.execute("DROP VIEW scanner_execution_results")
    for table in (
        "scan_refusals",
        "strict_intents",
        "strict_context",
        "first_protection",
        "strict_acknowledgements",
        "stop_changes",
        "trial_inputs",
        "trials",
    ):
        conn.execute(f"DROP TABLE portfolio_{table}")
    for index in ("strict_time", "exit_time"):
        conn.execute(f"DROP INDEX portfolio_{index}")
    conn.execute(
        "DELETE FROM schema_migrations WHERE name IN ('2026_12_portfolio_evidence_v2',"
        "'2026_12_scanner_sizing_receipts')"
    )
    assert migrations.is_applied(conn, "2026_12_portfolio_evidence_v1")


def _receipt(n: int, at: int) -> dict:
    return {
        "mode": "observe",
        "source": "scanner",
        "asset": "ADA",
        "side": "short",
        "stage": "probation",
        "family": "trend",
        "stage_pct": "25",
        "strategy_id": f"S{n % 7}",
        "decision_id": identity(n),
        "intent_id": identity("intent", n),
        "outcome": "skipped",
        "reasons": ["below_minimum"],
        "reference_price": "2",
        "full_units": "4" if n < 443 else "12",
        "minimum_units": "5",
        "stage_units": "1" if n < 443 else "3",
        "rounded_units": None,
        "decision_ms": at + 18000,
    }


def _seed_v1(conn: sqlite3.Connection) -> None:
    snapshot = book.read(conn)
    scope = identity(snapshot["scope"])
    start = (int(time.time()) - 109 * 300) * 1000
    n = 0
    for scan in range(107):
        at = start + scan * 300000
        items = []
        # Ten distinct full-size refusals across five strategies (443 checks),
        # plus three probation-only refusals on two more strategies (107).
        signals = [(sid, sid + (4 if scan >= 53 else 0)) for sid in range(4)]
        if scan < 15:
            signals.append((4, 8 if scan < 8 else 9))
        signals.append((6 if 36 <= scan < 72 else 5, 10 + scan // 36))
        for sid, intent in signals:
            item = _receipt(n, at)
            item.update(
                strategy_id=f"S{sid}",
                intent_id=identity("intent", intent),
                full_units="4" if intent < 10 else "12",
                stage_units="1" if intent < 10 else "3",
            )
            if n < 546:
                matched = n < 309
                conn.execute(
                    """INSERT INTO scanner_signal_results
                       (ts,strategy_id,symbol,signal_type,matched,block_reason,price)
                       VALUES (?,?,'ADA',?,?,?,2)""",
                    (
                        datetime.fromtimestamp(
                            at // 1000 - 5, timezone.utc
                        ).isoformat(),
                        item["strategy_id"],
                        "entry" if matched else "evaluate",
                        int(matched),
                        "SKIPPED ADA live — below_minimum: authorized 1"
                        if matched
                        else "no_signal",
                    ),
                )
            n += 1
            items.append(item)
        batch = ledger.prepare_batch(
            batch_id=identity("batch", scan),
            snapshot_id=snapshot["snapshot_id"],
            scope=scope,
            mode="observe",
            run_id="scanner",
            revision=None,
            as_of_ms=at,
            complete=True,
            expected=len(items),
            received=len(items),
            inputs={"signals": {}, "snapshot": snapshot},
            summary={},
            decisions=items,
        )
        ledger.write_batch(conn, batch)
    # The summary histogram arrived after v1. Do not rewrite the decision digest.
    conn.execute(
        "UPDATE portfolio_batches SET summary=json_remove(summary,'$.observation_groups')"
    )


def test_intermediate_install_repaired_once_with_verified_pre_upgrade_copy(
    forven_db: Path,
) -> None:
    with db.get_db() as conn:
        clean = _catalog(conn)
        conn.execute("BEGIN IMMEDIATE")
        _seed_v1(conn)
        _downgrade(conn)
        conn.execute("""INSERT INTO portfolio_strict_preflights VALUES
                     ('T1','attempt','{}',1,1,1,NULL,'1','2','3','1','1')""")
        digests = list(
            conn.execute(
                "SELECT summary,digest FROM portfolio_batches JOIN portfolio_inputs USING(batch_id) ORDER BY batch_id"
            )
        )
    assert guards.entry_hold(db.get_db) == "book_unavailable"
    with pytest.raises(read_model.ExecutionSchemaUnavailable):
        read_model.snapshot()
    assert read_model.decisions()["lot_checks"] == {"unchecked": 550}
    assert not read_model.decision(identity(0))["decision"].get("lot_check")
    with db.get_db() as conn:
        preliminary = trading_journal._refusal_episodes(
            conn,
            "live",
            datetime.fromtimestamp(0, timezone.utc),
            [f"S{n}" for n in range(7)],
        )
        assert sum(row["count"] for row in preliminary) == 309
        assert live_fleet._last_scan(conn, "S0") is not None
        assert not scanner_reporting.installed(conn)
    db.init_db()
    db.init_db()
    backups = list(
        (forven_db.parent / "backups/database").glob("forven-pre-migration-*.db")
    )
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as original:
        assert "portfolio_strict_intents" not in _catalog(original)
        assert original.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    with db.get_db() as conn:
        assert _catalog(conn) == clean
        assert not migrations.pending_migrations(conn)
        assert (
            conn.execute("SELECT trade_id FROM portfolio_strict_preflights").fetchone()[
                0
            ]
            == "T1"
        )
        assert guards.open_rows(conn) == []
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not list(conn.execute("PRAGMA foreign_key_check"))
        assert digests == list(
            conn.execute(
                "SELECT summary,digest FROM portfolio_batches JOIN portfolio_inputs USING(batch_id) ORDER BY batch_id"
            )
        )
        assert tuple(
            conn.execute(
                "SELECT count(*),sum(matched) FROM scanner_signal_results"
            ).fetchone()
        ) == (546, 309)
        assert tuple(
            conn.execute(
                "SELECT count(*),sum(matched),sum(executed) FROM scanner_execution_results"
            ).fetchone()
        ) == (550, 550, 0)
        assert (
            conn.execute(
                "SELECT count(*) FROM portfolio_scan_refusals WHERE evaluation_id IS NULL"
            ).fetchone()[0]
            == 4
        )
        scanner_reporting.install(conn)
        assert (
            conn.execute("SELECT count(*) FROM scanner_execution_results").fetchone()[0]
            == 550
        )
        since = datetime.fromtimestamp(0, timezone.utc)
        ids = [f"S{n}" for n in range(7)]
        for mode, count in (("live", 550), ("paper", 309)):
            episodes = trading_journal._refusal_episodes(conn, mode, since, ids)
            assert sum(e["count"] for e in episodes) == count
            if mode == "live":
                assert len(episodes) == 13
                assert {e["portfolio_decision_id"] for e in episodes} == {
                    row[0]
                    for row in conn.execute(
                        "SELECT d.decision_id FROM portfolio_decisions d JOIN "
                        "(SELECT intent_id, max(as_of_ms) AS as_of_ms FROM portfolio_decisions GROUP BY intent_id) "
                        "USING(intent_id,as_of_ms)"
                    )
                }
            else:
                assert all("portfolio_decision_id" not in e for e in episodes)
            assert (
                sum(
                    len(
                        live_fleet._refusals(
                            conn, sid, since, mode=mode, mainnet_armed=True
                        )["entry"]
                    )
                    for sid in ids
                )
                == count
            )
    assert guards.entry_hold(db.get_db) != "book_unavailable"
    assert read_model.snapshot()["runtime"]["scanner_receipts"] is True
    assert read_model.decisions()["lot_checks"] == {
        "full_short": 443,
        "stage_short": 107,
    }
    stage = read_model.decisions(lot_check="stage_short")
    assert stage["counts"] == {"skipped": 107}
    assert all(row["lot_check"] == "stage_short" for row in stage["items"])
    assert read_model.decision(identity(0))["decision"]["lot_check"] == "full_short"


@pytest.mark.parametrize("kind", ["evaluate", "entry", "exit", "missing"])
def test_final_refusal_does_not_publish_a_signal_or_hide_a_fill(
    forven_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    monkeypatch.setattr(scanner, "_live_size_step", lambda *args: 0.1)
    sid = "S1"
    row = {"strategy_id": sid, "strategy": {"asset": "BTC"}, "signal": {}}
    if kind != "missing":
        row["evaluation_result_id"] = db.record_signal_result(
            sid,
            "BTC",
            kind,
            matched=kind != "evaluate",
            executed=kind == "exit",
            price=2,
            block_reason={
                "evaluate": "no_signal",
                "entry": "evaluation_only",
                "exit": None,
            }[kind],
        )
    with db.get_db() as conn:
        before = list(conn.execute("SELECT * FROM scanner_signal_results"))
    with observation.observe({sid}, [row], db.get_db_best_effort):
        observation.note(
            "candidate", sid, {}, "BTC", "short", "bar", {}, 2, 40, 1, "kernel"
        )
        qty, _ = scanner._strict_live_size(
            "BTC", 3.5, 14, 2, probation={}, sid=sid, side="short", stop=2.18
        )
        assert qty is None
        observation.note("report", sid, {"execution_decision": "skipped"}, ["skipped"])
    with db.get_db() as conn:
        assert before == list(conn.execute("SELECT * FROM scanner_signal_results"))
        observed = list(
            conn.execute("SELECT * FROM scanner_execution_results ORDER BY id")
        )
        assert len(observed) == (2 if kind == "exit" else 1)
        assert observed[0]["block_reason"] == "below_minimum"
        assert not observed[0]["executed"]
        assert json.loads(observed[0]["metrics_json"])["trade_ids"] == []
        if kind == "exit":
            assert observed[1]["signal_type"] == "exit" and observed[1]["executed"]
        assert live_fleet._last_scan(conn, sid)["reason"] == "below_minimum"
        assert not conn.execute("SELECT 1 FROM trades").fetchone()
    entries, exits, blocked, _ = paper._load_persisted_signal_markers(
        {"strategy_id": sid, "compat_kind": "deployed"}
    )
    assert not entries and bool(exits) == (kind == "exit")
    assert len(blocked) == 1 and blocked[0]["direction"] == "short"
    assert blocked[0]["reason"] == "below_minimum"
    assert not paper._load_persisted_signal_markers(
        {"strategy_id": sid, "compat_kind": "paper"}
    )[2]


def test_index_failure_leaves_raw_evidence_intact(forven_db: Path) -> None:
    with db.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DROP TABLE portfolio_scan_refusals")
        _seed_v1(conn)
        scanner_reporting.record(conn, 0, [_receipt(0, 0)], {})
        assert conn.in_transaction
    with db.get_db() as conn:
        assert (
            conn.execute("SELECT count(*) FROM portfolio_decisions").fetchone()[0]
            == 550
        )


def test_historical_display_skips_inconsistent_payloads_and_does_not_guess_modern_causes(
    forven_db: Path,
) -> None:
    with db.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _seed_v1(conn)
        conn.execute(
            "UPDATE portfolio_decisions SET payload=json_set(payload, '$.decision_id','missing') "
            "WHERE decision_id=?",
            (identity(0),),
        )
        conn.execute(
            "UPDATE portfolio_decisions SET payload=json_set(payload, '$.strategy_id','other') "
            "WHERE decision_id=?",
            (identity(1),),
        )
        conn.execute(
            "UPDATE portfolio_batches SET summary=json_set(summary,'$.observation_groups',json('[]')) "
            "WHERE batch_id=?",
            (identity("batch", 1),),
        )
        scanner_reporting.install(conn)
        assert (
            conn.execute("SELECT count(*) FROM portfolio_scan_refusals").fetchone()[0]
            == 548
        )
        assert (
            conn.execute(
                "SELECT legacy_lot_check FROM portfolio_scan_refusals WHERE decision_id=?",
                (identity(6),),
            ).fetchone()[0]
            is None
        )
        assert not list(conn.execute("PRAGMA foreign_key_check"))
