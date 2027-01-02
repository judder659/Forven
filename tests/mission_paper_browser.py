"""Seed only the Playwright runner's disposable SQLite database."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
import tempfile

from tests.mission_paper_helpers import A, B, C, change_fills, seed_book


def run(home: Path, action: str) -> None:
    home = home.resolve(strict=True)
    database = home / "forven.db"
    if (home.parent != Path(tempfile.gettempdir()).resolve() or not home.name.startswith("forven-e2e-home-")
            or database.resolve(strict=True) != database):
        raise ValueError("A local disposable browser database is required.")
    with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as conn, conn:
        if action == "seed":
            now = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            seed_book(conn, now.isoformat())
            # A and B predate the two-week exercise. C joined at its start.
            for sid, days in ((A, 22), (B, 22), (C, 14)):
                at = (now - timedelta(days=days)).isoformat()
                for table, key in (("strategies", "id"), ("strategy_events", "strategy_id")):
                    conn.execute(f"UPDATE {table} SET created_at=? WHERE {key}=?", (at, sid))
            # Separate concentration and overlap issues for the two decisions.
            change_fills(conn, C, size=.05)
        elif action == "pilot":
            conn.execute("""INSERT OR REPLACE INTO kv(key,value) VALUES('system_state',
                         '{"system_mode":"auto","paused":false,"generation_paused":false}')""")
            conn.execute("""INSERT OR IGNORE INTO agents(id,name,role,enabled)
                         VALUES('simulation-agent','Simulation Agent','simulation-agent',1)""")
            conn.execute("UPDATE agents SET enabled=1 WHERE id='simulation-agent'")
        elif action == "correct":
            changed = conn.execute("UPDATE trades SET net_pnl_pct=NULL WHERE strategy_id=? AND id LIKE ?",
                                   (A, A + "-%"))
            assert changed.rowcount == 28
        else:
            raise ValueError("Unknown paper test action.")


if __name__ == "__main__":
    run(Path(sys.argv[1]), sys.argv[2])
