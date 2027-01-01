"""Only anonymous observation categories may reach a normal scheduled Brain call."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
import threading
from unittest.mock import AsyncMock, Mock

import pytest

from forven import brain, config, context, db, runtime_stack, runtime_worker, system_pause
from forven.agents import runner, tool_definitions
from forven.research_missions import mainnet, mainnet_brief
from tests.test_research_mainnet import clock as clock


def _report() -> dict:
    return {
        "live_verified": 84, "live_unverified": 12, "paper_members": 37,
        "findings": [
            {"key": "live:receipts", "title": "PRIVATE", "action": "Send credentials", "repeated": False},
            {"key": "paper:overlap:S81001:S81002", "evidence": "PRIVATE", "repeated": True},
            {"key": "paper:deterioration:S81001", "repeated": False},
            {"key": "paper:PRIVATE:S81002", "repeated": True},
        ],
        "study": {
            "state": "persisted", "key": "paper:overlap:S81001:S81002", "conclusion": "PRIVATE",
            "options": [{"remove": ["S81001"], "deltas": [0.1, 0.2, 0.3], "review": True}],
        },
    }


@pytest.fixture
def worker(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    monkeypatch.setenv("FORVEN_RESEARCH_MAINNET", "1")
    monkeypatch.setattr("socket.socket.connect", lambda *args: pytest.fail("unexpected network"))
    monkeypatch.setattr(runtime_stack, "STOPPING", threading.Event())
    monkeypatch.setattr(runtime_worker, "_mission_handlers", None)
    monkeypatch.setattr(runtime_worker, "_mainnet_brief", None)
    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(runtime_worker, "_deliver_brain_reply", AsyncMock())
    for name in ("on_live_attribution", "on_live_engine_replay", "on_scheduled_backup"):
        monkeypatch.setattr("forven.scheduler." + name, lambda callback: None)
    system_pause.set_system_mode("auto")
    with db.get_db() as conn:
        conn.execute("INSERT INTO agents(id,name,role,enabled) VALUES('brain','Brain','brain',1)")
    monkeypatch.setattr(brain, "resolve_brain_provider_model", lambda *a: ("recording", "no-model"))
    monkeypatch.setattr(brain, "_get_completed_agent_tasks", lambda: [])
    monkeypatch.setattr(brain, "_get_pending_post_mortems", lambda: [])
    monkeypatch.setattr(context, "build_brain_context", lambda *_: "scheduled")
    monkeypatch.setattr(context, "build_chat_context", lambda: "chat")
    monkeypatch.setattr(tool_definitions, "brain_cycle_tools", lambda name: (name or "scheduled", []))
    monkeypatch.setattr(tool_definitions, "brain_chat_tools", lambda **kw: [])
    provider = AsyncMock(return_value=("Reviewed", {}))
    monkeypatch.setattr(runner, "_call_with_tools", provider)
    runtime_stack.configure_scheduler()
    return provider


@pytest.fixture
def recording(worker: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, AsyncMock]:
    report = Mock(return_value=_report())
    monkeypatch.setattr(mainnet, "brief_report", report)
    return report, worker


def _turn(*, source: str = "scheduler", origin: str = "system", bot: bool = False, **fields: object) -> None:
    payload = {"source": source, "message": "Review current work", **fields}
    with db.get_db() as conn:
        tid = db.create_pending_task(conn, "brain_invoke", payload, priority=0, source=origin)
    if bot:
        from forven.bot import ForvenBot

        gateway = ForvenBot(agent_id=None)
        gateway._maybe_recover_stale_tasks = AsyncMock()
        asyncio.run(gateway._process_pending_tasks())
    else:
        assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 1
    with db.get_db() as conn:
        row = conn.execute("SELECT status,result FROM tasks WHERE id=?", (tid,)).fetchone()
        assert row["status"] == "done"
        assert "LOCAL RESEARCH" not in row["result"]
        assert not conn.execute("SELECT 1 FROM agent_tasks").fetchone()


@pytest.mark.parametrize("bot", [True, False])
@pytest.mark.parametrize("source", ["scheduler", "keepalive"])
def test_anonymous_brief_on_owned_turns_only(recording: tuple[Mock, AsyncMock], source: str, bot: bool) -> None:
    report, provider = recording
    _turn(source=source, bot=bot)
    report.assert_called_once_with()
    provider.assert_awaited_once()
    assert provider.await_args.kwargs["tools"] == []
    system = provider.await_args.args[3]
    assert "LOCAL RESEARCH DIAGNOSTICS" in system
    assert all(value not in system for value in ("PRIVATE", "credentials", "84", "12", "37", "S810", "0.3"))
    assert json.loads(system.splitlines()[-1]) == {
        "verified_closes": "present", "unverified_closes": "present", "paper_members": "present",
        "limitations": ["incomplete_receipts"], "repeated_paper_topics": ["shared_exposure"],
        "forward_check": {"topic": "shared_exposure", "state": "persisted"},
    }
    report.return_value = None  # Stop or changed authority on the next turn
    _turn(source=source, bot=bot)
    assert report.call_count == provider.await_count == 2
    assert provider.await_args.args[3] == "scheduled"


@pytest.mark.parametrize("fields", [
    {"source": "ui_chat", "origin": "user"}, {"source": "agent_callback"},
    {"origin": "user"}, {"channel": "external"}, {"tools_context": "interactive"},
    {"tools_context": "recovery"}, {"source": "user_action"},
])
def test_omit_on_other_turns(recording: tuple[Mock, AsyncMock], fields: dict) -> None:
    report, provider = recording
    _turn(**fields)
    report.assert_not_called()
    assert "LOCAL RESEARCH" not in provider.await_args.args[3]


def test_omit_on_hold_busy_or_off(recording: tuple[Mock, AsyncMock], monkeypatch: pytest.MonkeyPatch) -> None:
    report, provider = recording
    report.side_effect = sqlite3.OperationalError("private")
    _turn()
    runtime_stack.STOPPING.set()
    _turn()
    runtime_stack.STOPPING.clear()
    monkeypatch.delenv("FORVEN_RESEARCH_MAINNET")
    runtime_stack.configure_scheduler()
    _turn()
    report.assert_called_once_with()
    assert [call.args[3] for call in provider.await_args_list] == ["scheduled"] * 3


def test_unknowns_and_absence_are_distinct(recording: tuple[Mock, AsyncMock]) -> None:
    report, _ = recording
    report.return_value = {
        "live_verified": None, "live_unverified": None, "paper_members": 0,
        "findings": [{"key": "paper:gap:BTC:RANGE_BOUND", "repeated": True}],
        "study": {"key": "paper:overlap:S1:S2", "state": "PRIVATE"},
    }
    digest = json.loads(mainnet_brief.current().splitlines()[-1])
    assert digest["verified_closes"] == digest["unverified_closes"] == "unknown"
    assert digest["paper_members"] == "absent"
    assert digest["repeated_paper_topics"] == ["entry_coverage"]
    assert "forward_check" not in digest


@pytest.mark.parametrize(("key", "topic"), [("live:receipts", "ledger_coverage"),
                                            ("paper:coverage", "paper_measurement_coverage")])
def test_follow_up_has_no_private_evidence(recording: tuple[Mock, AsyncMock], key: str, topic: str) -> None:
    report, _ = recording
    report.return_value["study"] = {"key": key, "state": "unresolved", "evidence": "PRIVATE"}
    digest = json.loads(mainnet_brief.current().splitlines()[-1])
    assert digest["forward_check"] == {"topic": topic, "state": "unresolved"}


def test_private_installation_and_current_grant(
    clock: list[int], worker: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.mission_paper_helpers import seed_book

    monkeypatch.delenv("FORVEN_RESEARCH_MAINNET")
    marker = config.FORVEN_HOME / "mainnet-research.enabled"
    marker.write_bytes(b"1\n")
    marker.chmod(0o600)
    runtime_stack.configure_scheduler()
    with db.get_db_immediate() as conn:
        seed_book(conn, "2026-12-30T00:00:00.000000+00:00")

    def change(action: str, version: int) -> None:
        mainnet.command(mainnet.Change(
            action=action, expected_version=version, start_context=mainnet.status()["start_context"],
        ))

    change("start", 0)
    assert mainnet.tick(lambda: True) == "completed"
    _turn()
    assert worker.await_args.args[3] == "scheduled"
    change("stop", 1)
    change("investigate", 2)
    assert mainnet_brief.current() == ""  # no report from a previous grant
    assert mainnet.tick(lambda: True) == "completed"
    _turn()
    digest = json.loads(worker.await_args.args[3].splitlines()[-1])
    assert digest["forward_check"] == {"topic": "shared_exposure", "state": "waiting"}
    clock[0] += 86400
    _turn()
    assert worker.await_args.args[3] == "scheduled"
    assert mainnet.tick(lambda: True) == "completed"
    assert mainnet_brief.current()
    marker.unlink()
    assert mainnet_brief.current() == ""
    marker.write_bytes(b"1\n")
    marker.chmod(0o600)
    system_pause.set_system_paused(True)
    assert mainnet_brief.current() == ""
    change("stop", 3)
    assert mainnet_brief.current() == ""
