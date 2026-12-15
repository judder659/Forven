"""The gateway owns Discord credentials. Historical per-agent fields are inert."""

import secrets
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from forven.agents.manager import inspect_agent, update_agent
from forven.db import get_db

AGENT = "review-agent"


@pytest.fixture
def legacy(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, str]]:
    from forven.api import app

    api, operator, token = (secrets.token_hex(20) for _ in range(3))
    monkeypatch.setenv("FORVEN_API_KEY", api)
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", operator)
    with get_db() as db:
        db.execute("INSERT INTO agents(id,name,role,discord_token) VALUES (?, ?, ?, ?)",
                   (AGENT, "Review agent", "Review", token))
    client = TestClient(app, headers={"x-api-key": api, "x-operator-key": operator})
    try:
        yield client, token
    finally:
        client.close()


def _saved() -> tuple[str, str | None]:
    with get_db() as db:
        row = db.execute("SELECT name, discord_token FROM agents WHERE id=?", (AGENT,)).fetchone()
    return row["name"], row["discord_token"]


def test_inspect_list_and_detail_never_expose_or_lose_legacy_token_state(legacy: tuple[TestClient, str]) -> None:
    client, token = legacy
    rows = [
        inspect_agent(AGENT),
        next(item for item in client.get("/api/agents").json() if item["id"] == AGENT),
        client.get(f"/api/agents/{AGENT}").json(),
        client.get(f"/api/forven/agents/{AGENT}").json(),
    ]
    for row in rows:
        assert "discord_token" not in row
        assert token not in str(row)
        assert row["has_discord_token"] is True


@pytest.mark.parametrize("prefix", ["/api/agents", "/api/forven/agents"])
def test_credentials_cannot_be_saved_by_accident(legacy: tuple[TestClient, str], prefix: str) -> None:
    client, token = legacy
    path = f"{prefix}/{AGENT}"
    candidate = secrets.token_hex(18)
    for body in ({"discord_token": candidate}, {"discord_token": candidate, "clear_discord_token": True}):
        response = client.patch(path, json={"name": "Bad edit", **body})
        assert response.status_code == 409
        assert candidate not in response.text and token not in response.text
        assert "Settings" in response.text
        assert _saved() == ("Review agent", token)
    invalid = client.patch(path, json={"clear_discord_token": "yes"})
    assert invalid.status_code == 422
    for value in ("", None):
        response = client.patch(path, json={"name": "Renamed", "discord_token": value})
        assert response.status_code == 200
        assert response.json()["has_discord_token"] is True
        assert _saved() == ("Renamed", token)
    assert client.patch(path, json={"clear_discord_token": True}, headers={"x-operator-key": ""}).status_code == 401
    assert _saved() == ("Renamed", token)
    removed = client.patch(path, json={"clear_discord_token": True})
    assert removed.status_code == 200 and removed.json()["has_discord_token"] is False
    assert _saved() == ("Renamed", None)


def test_manager_rejects_secret_before_any_other_change(legacy: tuple[TestClient, str]) -> None:
    _, token = legacy
    with pytest.raises(ValueError, match="Discord"):
        update_agent(AGENT, name="Bad edit", discord_token=secrets.token_hex(20))
    assert _saved() == ("Review agent", token)
    update_agent(AGENT, enabled=False)
    assert _saved() == ("Review agent", token)


@pytest.mark.parametrize("kind", ["exception", "refused", "channel"])
def test_channel_test_failure_never_echoes_secret_or_provider_text(
    legacy: tuple[TestClient, str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: str,
) -> None:
    client, token = legacy
    marker = secrets.token_hex(24)
    monkeypatch.setattr("forven.bot._channel_id", lambda name: None if kind == "channel" else "101")

    def send(*args: object, **kwargs: object) -> object:
        if kind == "exception":
            raise RuntimeError(marker)
        return SimpleNamespace(status_code=403, text=marker)

    monkeypatch.setattr("forven.api_core.httpx.post", send)
    result = client.post(f"/api/agents/{AGENT}/test-discord", json={"discord_token": marker})
    assert result.status_code == {"exception": 502, "refused": 400, "channel": 409}[kind]
    assert "Discord" in result.json()["detail"] and marker not in result.text
    assert marker not in caplog.text
    assert _saved() == ("Review agent", token)


def test_channel_test_uses_gateway_or_one_off_token_only(
    legacy: tuple[TestClient, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, token = legacy
    gateway, temporary = (secrets.token_hex(20) for _ in range(2))
    monkeypatch.setattr("forven.bot.get_bot_token", lambda: gateway)
    monkeypatch.setattr("forven.bot._channel_id", lambda name: "101")
    used: list[str] = []

    def send(url: str, headers: dict[str, str], **kwargs: object) -> object:
        assert url == "https://discord.com/api/v10/channels/101/messages"
        used.append(headers["Authorization"])
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr("forven.api_core.httpx.post", send)
    for body in ({}, {"discord_token": temporary}):
        result = client.post(f"/api/agents/{AGENT}/test-discord", json=body)
        assert result.status_code == 200
        assert all(value not in result.text for value in (token, gateway, temporary))
    assert used == [f"Bot {gateway}", f"Bot {temporary}"]
    assert _saved() == ("Review agent", token)
