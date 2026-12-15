"""Agents seeded on a credential-less provider are surfaced and repaired.

Regression guard for the fresh-install failure where the wizard connected only
MiniMax but every agent stayed pinned to the seed default ``openai`` and failed
every task.
"""
from __future__ import annotations

from forven.agents import provider_health
from forven.db import get_db


def _insert_agent(agent_id: str, provider: str = "openai") -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO agents (id, name, role, model, model_id, enabled) "
            "VALUES (?, ?, ?, ?, ?, 1)",
            (agent_id, agent_id, "strategy-developer", provider, ""),
        )


def test_warnings_and_reconcile_repoint_to_configured_provider(forven_db, monkeypatch):
    _insert_agent("sd-test-1", "openai")
    _insert_agent("risk-test-1", "openai")

    # Only MiniMax is configured.
    monkeypatch.setattr(provider_health, "_provider_has_credentials", lambda p: p == "minimax")
    monkeypatch.setattr(provider_health, "_first_configured_provider", lambda: ("minimax", "MiniMax-M2.5"))

    flagged = {w["agent_id"] for w in provider_health.list_agent_provider_warnings()}
    assert {"sd-test-1", "risk-test-1"} <= flagged

    result = provider_health.reconcile_agent_providers()
    assert result["provider"] == "minimax"
    assert result["updated"] >= 2

    with get_db() as conn:
        rows = {r["id"]: r["model"] for r in conn.execute("SELECT id, model FROM agents").fetchall()}
    assert rows["sd-test-1"] == "minimax"
    assert rows["risk-test-1"] == "minimax"

    # Idempotent: the repaired agents no longer warn.
    flagged_after = {w["agent_id"] for w in provider_health.list_agent_provider_warnings()}
    assert "sd-test-1" not in flagged_after
    assert "risk-test-1" not in flagged_after


def test_reconcile_noop_when_nothing_configured(forven_db, monkeypatch):
    _insert_agent("sd-test-2", "openai")
    monkeypatch.setattr(provider_health, "_provider_has_credentials", lambda p: False)
    monkeypatch.setattr(provider_health, "_first_configured_provider", lambda: None)

    result = provider_health.reconcile_agent_providers()
    assert result == {"updated": 0, "provider": None, "model_id": None, "agents": []}

    with get_db() as conn:
        row = conn.execute("SELECT model FROM agents WHERE id = ?", ("sd-test-2",)).fetchone()
    assert row["model"] == "openai"  # untouched


def test_repair_never_offers_a_keyless_or_env_only_provider_without_connection(forven_db, monkeypatch) -> None:
    from forven import model_selection
    from forven.agents import runner

    _insert_agent("unconfigured-agent")
    _insert_agent("disconnected-agent", "claude-code")
    model_selection.enable_enforcement()
    monkeypatch.setattr(runner, "_provider_has_credentials", lambda p: p in {"gemini", "claude-code"})
    monkeypatch.setattr(model_selection, "_provider_has_token", lambda p: p in {"gemini", "claude-code"})
    assert runner._first_configured_provider()[0] == "gemini"
    assert model_selection.list_connected_providers() == set()
    warnings = {w["agent_id"]: w for w in provider_health.list_agent_provider_warnings()}
    for agent in ("unconfigured-agent", "disconnected-agent"):
        assert warnings[agent]["fallback"] is None
    assert provider_health.reconcile_agent_providers()["updated"] == 0
    with get_db() as conn:
        assert conn.execute("SELECT model FROM agents WHERE id='unconfigured-agent'").fetchone()[0] == "openai"


def test_repair_requires_a_selected_model_and_only_moves_an_unusable_assignment(forven_db, monkeypatch) -> None:
    from forven import model_selection, model_routing
    from forven.agents import runner

    _insert_agent("no-provider")
    _insert_agent("keep-current", "gemini")
    model_selection.mark_provider_connected("gemini")
    model_selection.enable_enforcement()
    monkeypatch.setattr(runner, "_provider_has_credentials", lambda p: p == "gemini")
    monkeypatch.setattr(model_selection, "_provider_has_token", lambda p: p == "gemini")
    original = model_selection.allowed_pairs
    monkeypatch.setattr(model_selection, "allowed_pairs", set)
    assert provider_health.reconcile_agent_providers()["updated"] == 0
    monkeypatch.setattr(model_selection, "allowed_pairs", original)
    warnings = {w["agent_id"]: w for w in provider_health.list_agent_provider_warnings()}
    assert warnings["no-provider"]["fallback"] == "gemini"
    assert "keep-current" not in warnings
    result = provider_health.reconcile_agent_providers()
    assert "no-provider" in result["agents"] and "keep-current" not in result["agents"]
    assert result["model_id"] == model_routing.get_default_model_for_provider("gemini")


def test_reviewed_move_rejects_new_destination_and_new_agents_before_any_write(forven_db, monkeypatch) -> None:
    from fastapi.testclient import TestClient
    from forven.api import app

    client = TestClient(app, base_url="http://127.0.0.1")
    _insert_agent("demo-unconnected")
    monkeypatch.setattr(provider_health, "_provider_has_credentials", lambda p: p == "gemini")
    monkeypatch.setattr(provider_health, "_first_configured_provider", lambda: ("gemini", "candidate-model"))
    warnings = client.get("/api/agents/provider-health").json()["warnings"]
    assert warnings[0]["fallback_model"] == "candidate-model"
    review = {"provider": "gemini", "model_id": "candidate-model", "agent_ids": [w["agent_id"] for w in warnings]}
    endpoint = "/api/agents/reconcile-providers"
    assert client.post(endpoint, json={**review, "model_id": "changed-model"}).status_code == 409
    _insert_agent("new-agent")
    assert client.post(endpoint, json=review).status_code == 409
    with get_db() as conn:
        assert conn.execute("SELECT count(*) FROM agents WHERE id IN ('new-agent', 'demo-unconnected') AND model='openai'").fetchone()[0] == 2
    review["agent_ids"].append("new-agent")
    moved = client.post(endpoint, json=review)
    assert moved.status_code == 200
    assert set(moved.json()["agents"]) == set(review["agent_ids"])
    assert client.post(endpoint, json=review).status_code == 409
    assert client.post(endpoint).json()["updated"] == 0  # wizard flow
