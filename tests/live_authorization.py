"""Explicit live authorization for isolated scanner tests with simulated execution."""

from datetime import datetime, timezone

from forven import probation
from forven.db import get_db


def authorize_full_size(strategy_id: str) -> None:
    entered_at = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategies (id, name, stage, status, stage_changed_at) "
            "VALUES (?, ?, 'live_graduated', 'live_graduated', ?) "
            "ON CONFLICT(id) DO UPDATE SET stage=excluded.stage, status=excluded.status, "
            "stage_changed_at=excluded.stage_changed_at",
            (strategy_id, strategy_id, entered_at),
        )
        probation.record_admission(conn, strategy_id, actor="api", entered_at=entered_at,
                                   size=100.0, bypassed=["probation"], probation=False)
