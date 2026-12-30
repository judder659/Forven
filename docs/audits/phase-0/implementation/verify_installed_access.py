"""Verify protected actions on the installed wheel with a fresh disposable profile.

Use the wheel's Python with -I. No listening port, account keys, external calls
or execution workers are needed. Only the temporary profile is used.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch


def probe(home: Path) -> None:
    profile = home / "profile"
    assert sys.flags.isolated and __debug__ and Path.cwd() == home
    assert os.environ["FORVEN_HOME"] == str(profile) and not profile.exists()
    assert os.environ["FORVEN_API_CONTROL_PLANE_ONLY"] == "1"
    assert os.environ["FORVEN_ALLOW_MAINNET"] == "0"
    api, operator = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    os.environ.update(FORVEN_AUTH_REQUIRED="true", FORVEN_API_KEY=api, FORVEN_OPERATOR_KEY=operator)
    keys = {"x-api-key": api, "x-operator-key": operator}
    private = "synthetic checkpoint payload"
    base = "/api/diagnostics/resumable"
    with patch("socket.socket.connect", side_effect=AssertionError("Unexpected connection")) as network:
        from fastapi.testclient import TestClient
        from starlette.websockets import WebSocketDisconnect

        import forven
        from forven import task_progress
        from forven.api import app
        from forven.config import FORVEN_DB
        from forven.db import get_db

        assert Path(forven.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
        assert FORVEN_DB.resolve() == profile / "forven.db"
        with TestClient(app, base_url="http://127.0.0.1:8017") as client:
            health = client.get("/api/health")
            assert health.status_code == 200 and health.json()["mainnet_armed"] is False
            with get_db() as conn:
                task = conn.execute(
                    """INSERT INTO agent_tasks (agent_id, title, description, type, status)
                       VALUES ('researcher', 'access fixture', '', 'general', 'interrupted')"""
                )
                task_id = int(task.lastrowid)
            task_progress.checkpoint(task_id, "phase", {"internal": private})
            denied = 0
            for headers in ({}, {"x-api-key": api}, {"x-operator-key": operator}):
                responses = (
                    client.get(base, headers=headers),
                    client.post(f"{base}/{task_id}/resume", headers=headers),
                )
                for response in responses:
                    assert response.status_code == 401
                    assert all(value not in response.text for value in (api, operator, private, "access fixture"))
                    denied += 1
                with get_db() as conn:
                    status = conn.execute("SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()[0]
                    assert status == "interrupted"
            authorized = client.get(base, headers=keys)
            assert authorized.status_code == 200 and private not in authorized.text
            assert any(row["id"] == task_id for row in authorized.json()["tasks"])
            assert task_progress.read_checkpoint(task_id, "phase") == {"internal": private}
            for path in ("/ws/live", "/api/ws/live"):
                try:
                    with client.websocket_connect(path):
                        raise AssertionError("Missing credentials were accepted")
                except WebSocketDisconnect as exc:
                    assert exc.code == 1008
                with client.websocket_connect(path, headers={"x-api-key": api}) as socket:
                    event = socket.receive_json()
                    assert event["type"] == "init"
                    assert all(value not in json.dumps(event) for value in (api, operator, private))
        network.assert_not_called()
    print(json.dumps({
        "denied_http_actions": denied, "protected_read": True, "task_unchanged": True,
        "checkpoint_redacted": True, "websocket_paths_checked": 2, "network_connections": 0,
        "version": forven.__version__,
    }, sort_keys=True))


def main() -> None:
    if not __debug__ or not sys.flags.isolated or sys.prefix == sys.base_prefix:
        raise SystemExit("Use the installed wheel environment's Python with -I and assertions enabled.")
    with TemporaryDirectory(prefix="forven-access-") as tmp:
        home = Path(tmp).resolve()
        env = {k: v for k, v in os.environ.items() if k in {"PATH", "SYSTEMROOT", "WINDIR", "LANG", "COMSPEC"}}
        env.update(
            HOME=tmp, USERPROFILE=tmp, TMPDIR=tmp, TMP=tmp, TEMP=tmp, FORVEN_HOME=str(home / "profile"),
            FORVEN_API_CONTROL_PLANE_ONLY="1", FORVEN_ALLOW_MAINNET="0",
            OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1", OMP_NUM_THREADS="1",
        )
        cmd = "import runpy,sys;from pathlib import Path;runpy.run_path(sys.argv[1])['probe'](Path.cwd())"
        subprocess.run(
            [sys.executable, "-I", "-c", cmd, str(Path(__file__).resolve())],
            env=env, cwd=home, timeout=120, check=True,
        )


if __name__ == "__main__":
    main()
