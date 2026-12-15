"""An explicit agent enqueue should reuse the workflow and never fake a promotion."""

import asyncio
import json
from pathlib import Path

import pytest

from forven.agent import ForvenAPIError, ForvenAgentClient, cli
from forven.db import get_db
from forven.gauntlet import store
from forven.routers import lifecycle
from tests.test_mcp_server import StubClient


def _strategy(stage: str = "quick_screen") -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategies (id, name, type, owner, symbol, timeframe, stage, status, params) "
            "VALUES ('S1', 'Idea', 'rsi_momentum', 'brain', 'BTC', '1h', ?, ?, ?)",
            (stage, stage, json.dumps({"period": 12, "trade_mode": "both"})),
        )


def _enqueue(dataset: str = "BTC/USDT-1h", **kwargs: object) -> dict:
    return lifecycle.enqueue_research_candidate("S1", lifecycle.EnqueueCandidateBody(dataset_id=dataset, **kwargs))


def test_assistant_and_rest_share_one_pending_screen_without_auto_promotion(forven_db: Path) -> None:
    from forven.agents.tools_assistant import _tool_assistant_enqueue_candidate

    _strategy()
    verdict = _enqueue(parameters={"period": 12}, trade_mode="both")
    assert verdict["enqueued"] and verdict["status"] == "queued"
    assert verdict["quick_screen"]["pass"] is None and verdict["promotion"] is None
    assert not verdict["gate_report"]["failed_gates"]
    repeat = json.loads(_tool_assistant_enqueue_candidate("S1"))
    assert repeat["enqueued"] and repeat["workflow_id"] == verdict["workflow_id"]
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM gauntlet_workflows").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM backtest_results").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM gate_rejections").fetchone()[0] == 0
        assert conn.execute("SELECT stage FROM strategies WHERE id='S1'").fetchone()[0] == "quick_screen"


def test_returning_agent_cannot_repeat_or_erase_a_blocked_screen(forven_db: Path) -> None:
    from forven.gauntlet.engine import block_step, claim_next_step

    _strategy()
    step = claim_next_step(store.create_or_get_workflow(strategy_id="S1")["id"])
    block_step(step["id"], "blocked_runtime", message="Gauntlet execution failed. Retry after repair.")
    verdict = _enqueue()
    assert verdict["status"] == "waiting_evidence" and not verdict["enqueued"]
    assert not verdict["gate_report"]["failed_gates"]
    assert verdict["quick_screen"]["pass"] is None
    assert "Gauntlet execution failed" in verdict["message"]
    assert store.get_latest_workflow_for_strategy("S1")["status"] == "blocked_runtime"


@pytest.mark.parametrize("kwargs", [
    {"dataset": "BTC/USDT-4h"}, {"dataset": "ETH/USDT-1h"}, {"parameters": {"period": 5}},
    {"trade_mode": "short_only"},
])
def test_noncanonical_requests_cannot_claim_a_gate_test(forven_db: Path, kwargs: dict) -> None:
    _strategy()
    verdict = _enqueue(**kwargs)
    assert not verdict["enqueued"] and "backtest" in verdict["error"].lower()
    assert store.get_latest_workflow_for_strategy("S1") is None


@pytest.mark.parametrize("stage", ["archived", "rejected", "paper", "live_graduated"])
def test_only_quick_screen_may_start_an_agent_workflow(forven_db: Path, stage: str) -> None:
    _strategy(stage)
    verdict = _enqueue()
    assert not verdict["enqueued"] and verdict["gate_report"]["stage"] == stage
    assert store.get_latest_workflow_for_strategy("S1") is None


def test_stage_edit_between_review_and_insert_cannot_reopen_a_strategy(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _strategy()
    original = store.create_or_get_workflow

    def archive_then_create(**kwargs: object) -> dict:
        with get_db() as conn:
            conn.execute("UPDATE strategies SET stage='archived', status='archived' WHERE id='S1'")
        return original(**kwargs)

    monkeypatch.setattr(store, "create_or_get_workflow", archive_then_create)
    verdict = _enqueue()
    assert not verdict["enqueued"] and "changed" in verdict["error"].lower()
    assert store.get_latest_workflow_for_strategy("S1") is None


def test_queue_shortcuts_call_only_registration_and_canonical_submission(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from forven.mcp_server.server import build_server

    path = "/api/lifecycle/strategies/S1/enqueue"
    registration = "/api/strategies/intake/register-file"
    response = {"ok": True, "strategy_id": "S1", "enqueued": True, "status": "queued", "workflow_id": "wf"}
    stub = StubClient(responses={path: response, registration: {"strategy_id": "S1", "stage": "quick_screen"}})
    monkeypatch.setattr(ForvenAgentClient, "post", stub.post)
    assert cli.main(["enqueue", "--file", "/tmp/strategy.py", "--dataset", "BTC/USDT-1h"]) == 0
    assert json.loads(capsys.readouterr().out)["workflow_id"] == "wf"
    _, mcp = asyncio.run(build_server(client=stub).call_tool(
        "forven_run_gauntlet_candidate", {"strategy_id": "S1", "dataset_id": "BTC/USDT-1h", "session_id": "ADZ-1"},
    ))
    assert mcp["workflow_id"] == "wf" and mcp["backtest"] is None and mcp["promotion"] is None
    assert [call[1] for call in stub.calls] == [registration, path, path]


def test_lookahead_or_error_is_never_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    client = ForvenAgentClient()
    monkeypatch.setattr(client, "register_file", lambda *a, **kw: {
        "strategy_id": "S1", "stage": "archived", "lookahead_blocked": True, "untestable_reason": "untestable:lookahead",
    })
    monkeypatch.setattr(client, "post", lambda *a, **kw: pytest.fail("must not submit"))
    verdict = client.enqueue_candidate("/tmp/strategy.py", "BTC/USDT-1h")
    assert not verdict["enqueued"] and verdict["error"] == "untestable:lookahead"
    assert client.compact_result({"ok": False, "error": "Choose a valid dataset"})["error"] == "Choose a valid dataset"


def test_wait_handles_terminal_stages_deduplicates_and_caps_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    client = ForvenAgentClient()
    clock = [0.0]
    calls = []

    def status(sid: str, *, timeout: float) -> dict:
        assert 0 < timeout <= 2
        calls.append(sid)
        return {"id": sid, "stage": sid, "status": "active"}

    monkeypatch.setattr(client, "get_status", status)
    monkeypatch.setattr("forven.agent.client.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("forven.agent.client.time.sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    ids = ["paper", "rejected", "backtest_failed", "live_graduated", "archived"]
    assert set(client.wait_for_paper([*ids, "paper"], timeout=1)) == set(ids)
    assert clock[0] == 0 and calls == ids
    rows = client.wait_for_paper(["quick_screen"], timeout=2, interval=90)
    assert rows["quick_screen"]["timed_out"] and rows["quick_screen"]["next_actions"]
    assert clock[0] == 2


def test_wait_fails_immediately_on_invalid_authentication(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from forven.agent import client as agent_client

    # Two reads in one clock tick can expose an upward-rounded deadline.
    monkeypatch.setattr(agent_client, "time", SimpleNamespace(monotonic=lambda: 7592.003))
    client = ForvenAgentClient()

    def unauthorized(sid: str, *, timeout: float) -> dict:
        assert 0 < timeout <= 0.01
        raise ForvenAPIError(403, "Unauthorized", "GET", sid)

    monkeypatch.setattr(client, "get_status", unauthorized)
    with pytest.raises(ForvenAPIError):
        client.wait_for_paper(["S1"], timeout=0.01, interval=0.001)


def test_failed_promotion_keeps_structured_steps_and_does_not_count_pending_work(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import strategy_lifecycle
    from forven.mcp_server.server import build_server

    _strategy("gauntlet")
    monkeypatch.setattr("forven.brain.transition_stage", lambda **kw: {
        "from": "gauntlet", "to": "gauntlet", "reason_code": "gate_failure",
        "blocked_reason": "Waiting for a new validation result", "gate_reason_code": "stale_validation",
        "validation_steps": ["walk_forward"],
    })
    blocked = strategy_lifecycle.promote_strategy("S1", strategy_lifecycle.StrategyPromoteBody(to_status="paper"))
    assert blocked["gate_reason_code"] == "stale_validation" and blocked["validation_steps"] == ["walk_forward"]
    stub = StubClient(responses={
        "/api/strategies/S1/promote": blocked,
        "/api/lifecycle/strategies/S1/gate-report": {
            "ok": True, "strategy_id": "S1", "agent_may_promote": False, "target_stage": "paper",
            "failed_gates": [], "blockers": [{"reason_code": "stale_validation"}],
            "next_actions": ["Refresh walk-forward validation"],
        },
    })
    _, result = asyncio.run(build_server(client=stub).call_tool(
        "forven_promote_strategy", {"strategy_id": "S1", "to_status": "paper"},
    ))
    assert not result["passed"] and result["failed_gates"] == []
    assert result["blockers"] == [{"reason_code": "stale_validation"}]
    assert result["next_actions"] == ["Refresh walk-forward validation"]


def test_queue_preserves_session_provenance_and_rejects_unknown_session(forven_db: Path) -> None:
    from forven.ai_dropzone_sessions import create_session

    _strategy()
    assert "session" in _enqueue(session_id="invalid")["error"].lower()
    assert store.get_latest_workflow_for_strategy("S1") is None
    session = create_session(label="Queue test")
    assert _enqueue(session_id=session["id"])["enqueued"]
    with get_db() as conn:
        assert conn.execute("SELECT dropzone_session_id FROM strategies WHERE id='S1'").fetchone()[0] == session["id"]


@pytest.mark.parametrize(("workflow_status", "gate_status"), [
    ("failed_gate", "blocked_merit"), ("blocked_operator", "awaiting_operator"),
])
def test_wait_stops_on_a_decision_without_a_stage_change(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    workflow_status: str, gate_status: str,
) -> None:
    from forven.gauntlet.engine import block_step, claim_next_step

    _strategy()
    workflow = store.create_or_get_workflow(strategy_id="S1")
    step = claim_next_step(workflow["id"])
    block_step(step["id"], workflow_status, message="Review the measured evidence", retryable=False)

    def get(self: ForvenAgentClient, path: str, *, timeout: float) -> dict:
        assert path == "/api/lifecycle/strategies/S1/gate-report"
        assert 0 < timeout <= 2
        return lifecycle.read_strategy_gate_report("S1")

    monkeypatch.setattr(ForvenAgentClient, "get", get)
    monkeypatch.setattr("forven.agent.client.time.sleep", lambda _: pytest.fail("decision already available"))
    assert cli.main(["wait-paper", "--strategies", "S1", "--timeout", "2"]) == 0
    row = json.loads(capsys.readouterr().out)["S1"]
    assert row["stage"] == row["status"] == "quick_screen"
    assert row["gate_status"] == gate_status and row["next_actions"]
    assert row["workflow"] == {"id": workflow["id"], "status": workflow_status,
                               "current_step": step["step_key"], "collecting": False}
    assert "timed_out" not in row


def test_wait_timeout_never_drops_an_id_or_fakes_success(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    budget = [0.0]
    monkeypatch.setattr("forven.agent.client.time.monotonic", lambda: budget[0])

    def get_status(self: ForvenAgentClient, sid: str, *, timeout: float) -> dict:
        assert sid == "S1" and timeout == 0.5
        budget[0] += timeout
        raise TimeoutError

    monkeypatch.setattr(ForvenAgentClient, "get_status", get_status)
    assert cli.main(["wait-paper", "--strategies", "S1,S2", "--timeout", "0.5"]) == 1
    snapshot = json.loads(capsys.readouterr().out)
    assert set(snapshot) == {"S1", "S2"}
    assert snapshot["S1"]["timed_out"] and snapshot["S2"]["timed_out"]
    assert "Diagnostics" in snapshot["S1"]["error"] and snapshot["S2"]["next_actions"]


def test_status_preserves_legacy_configuration_without_inventing_a_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = ForvenAgentClient()
    stub = StubClient(responses={
        "/api/strategies/S1/container": {"configuration": {"stage": "paper", "status": "active"}},
        "/api/lifecycle/strategies/S1/paper-live-readiness": {"ready": False},
    })
    monkeypatch.setattr(client, "get", stub.get)
    row = client.get_status("S1")
    assert row["stage"] == "paper" and row["status"] == "active" and row["gate_status"] is None
