"""The large strategy inventory must work without the optional orjson module."""

import json
from typing import Any

import pytest
from fastapi import responses

from forven.routers import strategies


def test_strategy_list_without_orjson(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(responses, "orjson", None, raising=False)
    rows = [{"id": "S00012", "name": "α\n\"test\" 🪙", "params": {"periods": [1, 8, None]},
             "active": False, "return": 0.0, "score": None, "updated_at": "2026-12-01T00:00:00Z"}]

    def read(**kwargs: Any) -> list[dict[str, Any]]:
        assert kwargs == {"status": "paper", "limit": 7, "offset": 0}
        return rows

    monkeypatch.setattr(strategies.lifecycle, "read_strategies", read)
    response = strategies.read_strategies(status="paper", limit=7, offset=-3)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert json.loads(response.body) == rows


def test_graveyard_cap_skips_read_without_orjson(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(responses, "orjson", None, raising=False)
    monkeypatch.setattr(strategies.core, "configured_graveyard_strategy_limit", lambda: 50)
    monkeypatch.setattr(strategies.lifecycle, "read_strategies", lambda **kw: pytest.fail("query past cap"))
    assert strategies.read_strategies(status="archived", offset=50).body == b"[]"
