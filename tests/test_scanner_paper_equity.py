"""The paper SUM must keep the original membership and SQLite accumulation order."""

import pytest

from forven import db, scanner


@pytest.mark.usefixtures("forven_db")
def test_paper_equity_preserves_legacy_ids_lanes_and_sum_order() -> None:
    rows = [
        ("S", "alias", "paper", 10.0),
        (None, "S", "PAPER_CHALLENGER", 20.0),
        ("", "S", "simulation", 30.0),
        ("S", "S", "paper", 1.0),
        ("other", "S", "paper", 200.0),
        (b"S", "S", "paper", 300.0),
        (None, b"S", "paper", 400.0),
        ("S", "alias", "live", 500.0),
        ("S", "alias", "paper", None),
        # An unordered OR scan visits the canonical row before the legacy
        # rows. With cancellation this can change the floating-point SUM.
        (None, "mixed", "paper", 1e40),
        ("", "mixed", "paper", 1e20),
        (None, "mixed", "paper", 1.0),
        ("mixed", "alias", "paper", -1e40),
        ("", "mixed", "paper", -1e20),
    ]
    with db.get_db() as conn:
        conn.executemany(
            """INSERT INTO trades(id,strategy_id,strategy,execution_type,pnl_usd,status,asset,direction)
               VALUES (?,?,?,?,?,'CLOSED','SOL','long')""",
            [(str(i), *row) for i, row in enumerate(rows)],
        )
        conn.execute("INSERT INTO trades(id,strategy,pnl_usd,status,execution_type,asset,direction) "
                     "VALUES ('open','S',750,'OPEN','paper','SOL','long')")
        reference = conn.execute(
            """SELECT COALESCE(SUM(pnl_usd), 0.0) FROM trades
               WHERE COALESCE(NULLIF(strategy_id, ''), strategy) = ?
                 AND status = 'CLOSED'
                 AND LOWER(COALESCE(execution_type, '')) IN ('paper', 'paper_challenger', 'simulation')""",
            ("mixed",),
        ).fetchone()[0]
    assert scanner._get_paper_strategy_equity(" S ") == 10061.0
    assert scanner._get_paper_strategy_equity("mixed") == 10000.0 + reference
    assert scanner._get_paper_strategy_equity("missing") == 10000.0


@pytest.mark.usefixtures("forven_db")
def test_paper_capital_excludes_historical_stops_and_targets() -> None:
    with db.get_db() as conn:
        conn.executemany(
            """INSERT INTO trades(id,strategy_id,strategy,execution_type,pnl_usd,status,asset,direction,
                      opened_at,closed_at,entry_price,exit_price,signal_data)
               VALUES (?,'S','S','paper',?,'CLOSED','SOL','short',
                       '2026-12-05T09:00:01Z','2026-12-05T09:00:01Z',100,101,
                       json_object('late_entry',1,'close_reason',?))""",
            [("gain", 420., "stop_loss"), ("loss", -95., "take_profit"), ("valid", -1., "signal")],
        )
    assert scanner._get_paper_strategy_equity("S") == 9999.
