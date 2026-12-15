"""Real operator API updates must keep private routing data server-side."""

from __future__ import annotations

import secrets
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from forven import api_core, model_routing
from forven.api import app

AUX = "/api/brain/auxiliary"
POLICY = "/api/model-policy"


@pytest.fixture
def client(forven_db, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    api, operator = secrets.token_urlsafe(), secrets.token_urlsafe()
    monkeypatch.setenv("FORVEN_API_KEY", api)
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", operator)
    monkeypatch.setattr(api_core, "_build_auth_provider_payload", lambda p: {"configured": p == "gemini"})
    monkeypatch.setattr(api_core, "_provider_is_connected_safe", lambda _: False)
    return TestClient(
        app,
        base_url="http://127.0.0.1",
        headers={"x-api-key": api, "x-operator-key": operator},
    )


@pytest.fixture
def private(client: TestClient) -> dict:
    entry = {
        "provider": "openai", "model_id": "saved",
        "base_url": f"https://example.invalid/{secrets.token_urlsafe()}",
        "api_key": secrets.token_urlsafe(),
    }
    policy = model_routing.get_model_routing()
    policy["auxiliary"]["recall"] = entry
    policy["default_models"]["deepseek"] = "keep-this-default"
    policy["fallback_chains"]["agent:other"] = [{"provider": "deepseek", "model_id": "keep-this-chain"}]
    model_routing.update_model_routing(policy)
    return entry


def test_auxiliary_public_response_and_unrelated_saves(client: TestClient, private: dict) -> None:
    for path in (AUX, POLICY):
        assert client.get(path, headers={"x-operator-key": ""}).status_code == 401
        assert client.put(path, headers={"x-operator-key": ""}, json={}).status_code == 401
    read = client.get(AUX)
    assert read.status_code == 200
    view = read.json()["auxiliary"]["recall"]
    assert private["api_key"] not in read.text and private["base_url"] not in read.text
    assert view["api_key"] is None and view["api_key_configured"]
    assert view["base_url"] is None and view["base_url_configured"]

    # Older UIs submit all slots with explicit nulls during unrelated saves.
    response = client.put(AUX, json={"auxiliary": {
        "recall": {"provider": "openai", "model_id": "saved", "base_url": None, "api_key": None},
        "approval": {"provider": "gemini", "model_id": "approval"},
    }})
    assert response.status_code == 200
    assert private["api_key"] not in response.text and private["base_url"] not in response.text
    assert model_routing.get_model_routing()["auxiliary"]["recall"] == private
    response = client.put(AUX, json={"auxiliary": {"recall": {"provider": "openai", "model_id": "new"}}})
    assert response.status_code == 200
    assert model_routing.get_model_routing()["auxiliary"]["recall"] == {**private, "model_id": "new"}


@pytest.mark.parametrize("edit", [
    {"provider": "gemini", "model_id": "other"},
    {"provider": "openai", "model_id": "new", "base_url": "https://other.invalid"},
    {"provider": None, "model_id": None},
])
def test_refuse_accidental_loss_or_transfer(client: TestClient, private: dict, edit: dict) -> None:
    before = model_routing.get_model_routing()
    response = client.put(AUX, json={"auxiliary": {
        "approval": {"provider": "gemini", "model_id": "must-not-commit"},
        "recall": edit,
    }})
    assert response.status_code == 409
    assert "clear" in response.text.lower()
    assert private["api_key"] not in response.text and private["base_url"] not in response.text
    assert model_routing.get_model_routing() == before


@pytest.mark.parametrize("edit", [
    {}, {"provider": None}, {"model_id": "stray"}, {"provider": "unknown", "model_id": "unknown"},
    {"provider": "openai", "model_id": None}, {"provider": None, "model_id": None, "api_key": "stray"},
])
def test_malformed_edits_never_delete_a_slot(client: TestClient, private: dict, edit: dict) -> None:
    response = client.put(AUX, json={"auxiliary": {"recall": edit}})
    assert response.status_code == 422
    assert model_routing.get_model_routing()["auxiliary"]["recall"] == private


def test_replace_and_explicit_clear_require_fresh_destination(client: TestClient, private: dict) -> None:
    prev = client.get(AUX).json()["auxiliary"]["recall"]
    rotated = {**private, "api_key": secrets.token_urlsafe(), "base_url": "https://new.invalid"}
    edit = {**rotated, "expected_revision": prev["revision"]}
    response = client.put(AUX, json={"auxiliary": {"recall": edit}})
    assert response.status_code == 200
    assert rotated["api_key"] not in response.text and rotated["base_url"] not in response.text
    assert model_routing.get_model_routing()["auxiliary"]["recall"] == rotated
    clear = {"provider": None, "model_id": None, "clear_credentials": True, "expected_revision": prev["revision"]}
    assert client.put(AUX, json={"auxiliary": {"recall": clear}}).status_code == 409
    assert model_routing.get_model_routing()["auxiliary"]["recall"] == rotated
    clear["expected_revision"] = response.json()["auxiliary"]["recall"]["revision"]
    result = client.put(AUX, json={"auxiliary": {"recall": clear}})
    assert result.status_code == 200
    assert "recall" not in model_routing.get_model_routing()["auxiliary"]


def test_primary_model_persists_without_touching_other_routes(client: TestClient, private: dict) -> None:
    payload = {
        "primary_provider": "openai", "primary_model": "chosen-model", "provider_priority": ["openai", "zai"],
        "fallback_chains": {"agent:brain": [{"provider": "zai", "model_id": "backup"}]},
    }
    result = client.put(POLICY, json=payload)
    assert result.status_code == 200
    for response in (result, client.get(POLICY)):
        policy = response.json()
        assert policy["primary_provider"] == "openai"
        assert policy["primary_model"] == policy["default_models"]["openai"] == "chosen-model"
        assert policy["provider_priority"][:2] == ["openai", "zai"]
        assert len(policy["provider_priority"]) == len(set(policy["provider_priority"]))
        assert policy["default_models"]["deepseek"] == "keep-this-default"
        assert policy["fallback_chains"]["agent:other"][0]["model_id"] == "keep-this-chain"
        assert policy["fallback_chains"]["agent:brain"][0]["model_id"] == "backup"
        assert private["api_key"] not in response.text and private["base_url"] not in response.text
    assert model_routing.get_primary_provider_model() == ("openai", "chosen-model")
    assert model_routing.get_model_routing()["auxiliary"]["recall"] == private


@pytest.mark.parametrize("payload", [
    {"primary_provider": "openai"},
    {"primary_provider": "unknown", "primary_model": "invalid"},
    {"primary_provider": "openai", "primary_model": "a", "default_models": {"openai": "b"}},
    {"primary_provider": "openai", "primary_model": "a", "provider_priority": ["gemini"]},
])
def test_inconsistent_primary_rejected(client: TestClient, private: dict, payload: dict) -> None:
    before = model_routing.get_model_routing()
    assert client.put(POLICY, json=payload).status_code == 422
    assert model_routing.get_model_routing() == before


def test_parallel_updates_preserve_unrelated_slots(client: TestClient, private: dict) -> None:
    barrier = Barrier(2)

    def change_model() -> int:
        barrier.wait(timeout=5)
        return client.put(POLICY, json={"primary_provider": "gemini", "primary_model": "selected"}).status_code

    def change_aux() -> int:
        barrier.wait(timeout=5)
        return client.put(AUX, json={"auxiliary": {"approval": {"provider": "openai", "model_id": "review"}}}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = (pool.submit(change_model), pool.submit(change_aux))
        assert [job.result() for job in jobs] == [200, 200]
    assert model_routing.get_primary_provider_model() == ("gemini", "selected")
    current = model_routing.get_model_routing()
    assert current["auxiliary"]["recall"] == private
    assert current["auxiliary"]["approval"]["model_id"] == "review"


def test_private_values_never_echo_in_validation_or_follow_an_endpoint(client: TestClient, private: dict) -> None:
    old = model_routing.get_model_routing()
    for edit, expected in [
        ({**private, "api_key": [private["api_key"]]}, 422),
        ({**private, "base_url": "https://other.invalid"}, 409),
        ({**private, "clear_credentials": "false"}, 422),
        ({"provider": "gemini", "model_id": "different", "clear_credentials": True}, 409),
    ]:
        response = client.put(AUX, json={"auxiliary": {"recall": edit}})
        assert response.status_code == expected
        assert private["api_key"] not in response.text and private["base_url"] not in response.text
        assert model_routing.get_model_routing() == old


def test_explicit_provider_change_clears_private_fields(client: TestClient, private: dict) -> None:
    revision = client.get(AUX).json()["auxiliary"]["recall"]["revision"]
    edit = {"provider": "gemini", "model_id": "new", "expected_revision": revision, "clear_credentials": True}
    assert client.put(AUX, json={"auxiliary": {"recall": edit}}).status_code == 200
    assert model_routing.get_model_routing()["auxiliary"]["recall"] == {
        "provider": "gemini", "model_id": "new", "api_key": None, "base_url": None,
    }


def test_policy_read_does_not_reread_each_default(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_reread(provider: str) -> str:
        raise AssertionError(f"Default for {provider} should come from the same policy snapshot")

    monkeypatch.setattr(api_core, "get_default_model_for_provider", unexpected_reread)
    assert client.get(POLICY).status_code == 200
