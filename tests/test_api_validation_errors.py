"""Request validation must keep field-level feedback without echoing request data."""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from fastapi.testclient import TestClient
import pytest


@pytest.fixture
def client(forven_db: Path) -> Iterator[TestClient]:
    from forven.api import app

    # The real middleware and router run in-process, without daemon startup.
    client = TestClient(app, raise_server_exceptions=False)
    try:
        yield client
    finally:
        client.close()


@pytest.mark.parametrize(("body", "location"), [
    (b'{"initial_capital":1e999}', ["body", "initial_capital"]),
    (b'{"fee_bps":-1e999}', ["body", "fee_bps"]),
    (b'{"params":"fixture-token-DO-NOT-REPEAT"}', ["body", "params"]),
    (b'{"initial_capital":{"api_key":"fixture-token-DO-NOT-REPEAT"}}', ["body", "initial_capital"]),
    (br'{"slippage_bps":"\ud800"}', ["body", "slippage_bps"]),
])
def test_body_validation_is_actionable_even_for_unserializable_values(
    client: TestClient, body: bytes, location: list[str],
) -> None:
    response = client.post("/api/backtests", content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 422
    [detail] = response.json()["detail"]
    assert detail["loc"] == location and detail["type"] and detail["msg"]
    assert "input" not in detail and "ctx" not in detail and "DO-NOT-REPEAT" not in response.text


def test_undecodable_body_has_a_clean_error_without_echoing_bytes(client: TestClient) -> None:
    response = client.post(
        "/api/backtests", content=b"fixture-token-DO-NOT-REPEAT\xff",
        headers={"Content-Type": "application/octet-stream"},
    )
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body"]
    assert "DO-NOT-REPEAT" not in response.text


def test_query_validation_still_reports_numeric_bound_and_location(client: TestClient) -> None:
    response = client.get("/api/logs", params={"limit": -1})
    assert response.status_code == 422
    [detail] = response.json()["detail"]
    assert detail["loc"] == ["query", "limit"] and "1" in detail["msg"]
    assert "input" not in detail and "ctx" not in detail


def test_query_validation_does_not_repeat_a_token_entered_into_the_wrong_field(client: TestClient) -> None:
    response = client.get("/api/logs", params={"limit": "fixture-token-DO-NOT-REPEAT"})
    assert response.status_code == 422
    [detail] = response.json()["detail"]
    assert detail["loc"] == ["query", "limit"] and detail["msg"]
    assert "DO-NOT-REPEAT" not in response.text


def test_custom_validator_errors_do_not_echo_arbitrary_input_or_context() -> None:
    from forven.api_validation import _validation_detail

    result = _validation_detail({
        "type": "value_error", "loc": ("body", "settings", 0, "model"),
        "msg": "Value error, invalid token fixture-token-DO-NOT-REPEAT",
        "input": {"api_key": "fixture-token-DO-NOT-REPEAT"},
        "ctx": {"error": ValueError("fixture-token-DO-NOT-REPEAT")},
    })
    assert result["loc"] == ["body", "settings", 0, "model"]
    assert "DO-NOT-REPEAT" not in str(result)


@pytest.mark.parametrize("field", ["default_models", "fallback_chains"])
def test_dynamic_map_keys_never_become_field_names(client: TestClient, field: str) -> None:
    # Map keys in Pydantic's loc are raw request values, too.
    response = client.put("/api/model-policy", json={field: {"private-DO-NOT-REPEAT": 3}})
    assert response.status_code == 422
    [detail] = response.json()["detail"]
    assert detail["loc"] == ["body", field]
    assert detail["msg"] and "DO-NOT-REPEAT" not in response.text


def test_unknown_union_tags_are_never_returned_verbatim() -> None:
    from forven.api_validation import _validation_detail

    result = _validation_detail({
        "type": "union_tag_invalid", "loc": ("body", "settings"),
        "msg": "Input tag 'private-DO-NOT-REPEAT' found with kind",
    })
    assert result["loc"] == ["body", "settings"]
    assert result["msg"] and "DO-NOT-REPEAT" not in str(result)
