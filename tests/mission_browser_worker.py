"""Run exactly one synthetic comparison step against Playwright's disposable server."""

from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
from unittest.mock import patch

from tests.socketpair_support import allow_socketpair_connect


@allow_socketpair_connect()
def run(home: Path, mission_id: str, step: str) -> None:
    home = home.resolve(strict=True)
    if (home.parent != Path(tempfile.gettempdir()).resolve() or not home.name.startswith("forven-e2e-home-")
            or step not in {"interrupt", "continue", "study", "review", "compare"}):
        raise ValueError("Expected a disposable browser profile and a known step.")
    database = home / "forven.db"
    if database.resolve(strict=True) != database:
        raise ValueError("Expected a local test database.")
    # Verify the API's fresh, server-generated ID before loading Forven. Never
    # claim a different queued task or allow another data source in this fixture.
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
        ready = conn.execute(
            """SELECT COALESCE(parent.id,m.id),m.source,m.state,s.subject,
                      COALESCE(parent.source,m.source) FROM research_attempts a
               JOIN research_missions m ON m.id=a.mission_id
               LEFT JOIN research_studies s ON s.mission_id=m.id
               LEFT JOIN research_reviews r ON r.attempt_id=a.id AND r.mission_id=m.id
               LEFT JOIN research_experiments e ON e.id=r.experiment_id
               LEFT JOIN research_missions parent ON parent.id=e.mission_id
               WHERE a.status='queued'""",
        ).fetchall()
        subject = {"review": "review", "study": "setting"}.get(step, "strategy")
        if ready != [(mission_id, "synthetic", "active", subject, "synthetic")]:
            raise RuntimeError("The expected comparison must be the sole queued mission.")
    os.environ.update(
        HOME=str(home), USERPROFILE=str(home), FORVEN_HOME=str(home), FORVEN_RESEARCH_MISSIONS="1",
        FORVEN_RESEARCH_PHASE2="1", FORVEN_EXECUTION_MODE="paper", FORVEN_ALLOW_MAINNET="0", FORVEN_ALLOW_PROPR_LIVE="0",
        FORVEN_API_CONTROL_PLANE_ONLY="1", FORVEN_BACKTEST_PROCESS_ISOLATION="0",
        FORVEN_DATA_DIR=str(home / "data" / "ohlcv"), FORVEN_REPO_RESULTS_DIR=str(home / "results"),
    )
    with patch.object(socket.socket, "connect", side_effect=AssertionError("Network access in offline pilot")):
        from forven.research_missions import budgets, worker

        if step in {"study", "review", "compare"}:
            if not worker.process_one():
                raise RuntimeError("No study or review was claimed.")
            return

        # First stop after the durable response, before charging. On restart a
        # second request is an error even though the synthetic provider is free.
        method = "record_response" if step == "interrupt" else "_offline_response"
        with patch.object(budgets, method, side_effect=RuntimeError("Interrupted or repeated request")):
            if not worker.process_one():
                raise RuntimeError("No comparison was claimed.")


if __name__ == "__main__":
    run(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
