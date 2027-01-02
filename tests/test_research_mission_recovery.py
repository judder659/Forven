"""Cold-start rehearsal. Stop an isolated OS process in the middle of the actual paired engine."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

from tests.socketpair_support import allow_socketpair_connect


@allow_socketpair_connect()
def _child(action: str, clock: str) -> None:
    import socket

    def offline(*args: object, **kwargs: object) -> None:
        raise AssertionError("Unexpected network access or duplicate request")

    socket.socket.connect = offline
    from forven import db
    from forven.research_missions import budgets, execution, policy, queries, worker
    from tests.mission_helpers import start

    policy.now = lambda: clock
    db.init_db()
    if action == "interrupt":
        with db.get_db_immediate() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO agents(id,name,role,enabled)
                   VALUES('simulation-agent','Simulation','simulation-agent',1)""",
            )
        start()
        record = execution._record
        seen = 0

        def cut_power(*args: object) -> None:
            nonlocal seen
            record(*args)
            seen += 1
            if seen == 2:
                os._exit(74)

        execution._record = cut_power
        worker.process_one()
        raise AssertionError("Did not reach the second committed preview")
    budgets._offline_response = offline
    if action == "recover":
        assert worker.process_one() and worker.process_one()
    page = queries.list_missions()
    assert page["enabled"] == (action == "recover")
    mission, = page["items"]
    assert mission["state"] == "completed" and mission["experiments"][0]["conclusion"] == "contradicted"
    assert mission["usage"]["tokens"] == 16 and mission["usage"]["experiments"] == 1
    assert [a["status"] for a in mission["attempts"]] == ["interrupted", "completed"]
    assert not worker.has_work()


def _process(root: Path, action: str, clock: str) -> None:
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "LANG") if key in os.environ}
    home = root / "home"
    home.mkdir(parents=True, exist_ok=True)
    env.update(
        HOME=str(home), USERPROFILE=str(home), TMP=str(home), TEMP=str(home), TMPDIR=str(home),
        FORVEN_HOME=str(root / "profile"), FORVEN_DATA_DIR=str(root / "lake" / "ohlcv"),
        FORVEN_REPO_RESULTS_DIR=str(root / "results"), FORVEN_EXECUTION_MODE="paper",
        FORVEN_RESEARCH_MISSIONS="0" if action == "history" else "1",
        FORVEN_ALLOW_MAINNET="0", FORVEN_ALLOW_PROPR_LIVE="0", FORVEN_API_CONTROL_PLANE_ONLY="1",
        FORVEN_BACKTEST_PROCESS_ISOLATION="0", OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1",
        PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
    )
    result = subprocess.run(
        [sys.executable, "-c", "import sys; from tests.test_research_mission_recovery import _child; "
         "_child(*sys.argv[1:])", action, clock],
        env=env, cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == (74 if action == "interrupt" else 0), result.stderr[-3000:]


def test_hard_exit_after_preview_then_cold_restore_and_disabled_history(tmp_path: Path) -> None:
    """Copy the entire stopped profile including WAL. Resume from that copy, never from a live file."""
    original, restored = tmp_path / "original", tmp_path / "restored"
    _process(original, "interrupt", "2026-12-29T10:00:00.000000+00:00")
    shutil.copytree(original, restored)
    _process(restored, "recover", "2026-12-29T10:05:00.000000+00:00")
    _process(restored, "history", "2026-12-29T10:06:00.000000+00:00")
    conn = sqlite3.connect(restored / "profile" / "forven.db")
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT COUNT(*) FROM agent_model_calls").fetchone() == (1,)
        assert conn.execute(
            """SELECT COUNT(*),COUNT(DISTINCT reference),COUNT(DISTINCT attempt_id)
               FROM research_evidence WHERE kind='preview'""",
        ).fetchone() == (4, 4, 2)
        assert conn.execute("SELECT COUNT(*) FROM gauntlet_workflows").fetchone() == (0,)
    finally:
        conn.close()
