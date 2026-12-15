"""Private provider details must stay on the server, including on failed probes."""

from __future__ import annotations

import secrets
from typing import Any

import httpx
import pytest
from fastapi import HTTPException

from forven import api_core, model_selection
from forven.providers import discovery


@pytest.fixture
def profile(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    for name in ("LMSTUDIO_API_KEY", "ZAI_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ZAI_BASE_URL", "ANTHROPIC_BASE_URL", "LMSTUDIO_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    saved: dict[str, Any] = {"access": secrets.token_hex(), "base_url": "http://127.0.0.1:1234"}
    for module in (api_core, discovery):
        monkeypatch.setattr(module, "get_profile", lambda _: dict(saved))
    monkeypatch.setattr(api_core, "upsert_profile", lambda _, data: saved.update(data))
    monkeypatch.setattr(model_selection, "mark_provider_connected", lambda _: None)
    monkeypatch.setattr(model_selection, "provider_is_connected", lambda _: False)
    monkeypatch.setattr(model_selection, "list_connected_providers", lambda: [])
    monkeypatch.setattr(discovery, "_AGENT_MODEL_LIST_CACHE", {})
    return saved


@pytest.mark.parametrize("provider", ["lmstudio", "zai"])
@pytest.mark.parametrize("address", [
    "https://u:{}@host.invalid",
    "https://host.invalid/api?token={}",
    "http://host.invalid/#{}",
    "https://host.invalid/private/{}",
    "http://[bad{}",
])
def test_status_never_echoes_address_or_refresh_secrets(
    profile: dict[str, Any], provider: str, address: str
) -> None:
    private = secrets.token_hex()
    error_id = secrets.token_hex()
    original = address.format(private)
    profile.update(base_url=original, last_refresh_error=f"Authorization: Bearer {error_id}")
    status = api_core._build_auth_provider_payload(provider)
    assert status["configured"]
    assert status["status"] == "needs_reauth"
    assert all(secret not in str(status) for secret in (private, profile["access"], error_id))
    assert "sign in" in status["last_refresh_error"].lower()
    assert status["base_url"] is None
    api_core.upsert_auth_provider(provider, api_core.AuthProviderProfileBody(base_url=status["base_url"]))
    assert profile["base_url"] == original


@pytest.mark.parametrize("url", ["http://127.0.0.1:1234", "http://[::1]:8080/v1", "https://api.z.ai/api/paas/v4"])
def test_plain_addresses_remain_visible(profile: dict[str, Any], url: str) -> None:
    profile["base_url"] = url
    assert api_core._build_auth_provider_payload("lmstudio")["base_url"] == url


@pytest.mark.parametrize("provider", ["lmstudio", "zai"])
@pytest.mark.parametrize("address", [
    "https://another-host.invalid",
    "https://host.invalid?key={}",
    "https://***@host.invalid",
    "https://host.invalid/***REDACTED***",
])
def test_address_edits_cannot_forward_a_saved_key_or_store_masks(
    profile: dict[str, Any], provider: str, address: str
) -> None:
    before = dict(profile)
    marker = secrets.token_hex()
    with pytest.raises(HTTPException) as err:
        api_core.upsert_auth_provider(provider, api_core.AuthProviderProfileBody(base_url=address.format(marker)))
    assert err.value.status_code in (400, 409)
    assert marker not in err.value.detail
    assert profile == before


def test_explicit_server_and_key_replacement_works(profile: dict[str, Any]) -> None:
    replacement = secrets.token_hex()
    address = "https://another-host.invalid/models"
    api_core.upsert_auth_provider(
        "lmstudio", api_core.AuthProviderProfileBody(base_url=address, api_key=replacement)
    )
    assert profile["base_url"] == address
    assert profile["access"] == replacement


@pytest.mark.parametrize("provider", ["lmstudio", "openrouter", "gemini"])
def test_probe_failures_do_not_expose_headers_or_urls(
    profile: dict[str, Any], provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = secrets.token_hex()
    token = profile["access"]
    monkeypatch.setattr(api_core, "get_token", lambda _: token)
    monkeypatch.setattr(discovery, "get_token", lambda _: token)

    def failure(*args: Any, **kwargs: Any) -> None:
        raise httpx.RequestError(f"Cannot access https://host.invalid?key={marker} with Bearer {token}")

    monkeypatch.setattr(httpx.Client, "get", failure)
    with pytest.raises(HTTPException) as err:
        api_core.test_auth_provider(provider)
    assert err.value.status_code == 400
    for _ in range(2):
        _, detail = discovery._discover_provider_models(provider)
        assert detail
        for out in [detail, err.value.detail, str(discovery._AGENT_MODEL_LIST_CACHE)]:
            assert marker not in out
            assert token not in out


@pytest.mark.parametrize("provider,env", [
    ("lmstudio", "LMSTUDIO_API_KEY"), ("zai", "ZAI_API_KEY"), ("zai", "ANTHROPIC_AUTH_TOKEN")
])
def test_environment_key_cannot_follow_a_new_profile_address(
    profile: dict[str, Any], monkeypatch: pytest.MonkeyPatch, provider: str, env: str
) -> None:
    original = dict(profile)
    monkeypatch.setenv(env, profile["access"])
    with pytest.raises(HTTPException) as err:
        api_core.upsert_auth_provider(
            provider,
            api_core.AuthProviderProfileBody(base_url="https://another-host.invalid", api_key=secrets.token_hex()),
        )
    assert err.value.status_code == 409
    assert profile == original
    assert "environment" in err.value.detail


def test_bad_address_rejected_without_a_saved_key(
    profile: dict[str, Any],
) -> None:
    profile.clear()
    with pytest.raises(HTTPException) as err:
        api_core.upsert_auth_provider(
            "lmstudio", api_core.AuthProviderProfileBody(base_url="https://host.invalid/***REDACTED***")
        )
    assert err.value.status_code == 400
    assert profile == {}


def test_refresh_failure_stays_private_in_connection_and_discovery(
    profile: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def load_token(_: str) -> str:
        raise ValueError(f"authorization rejected {profile['access']}")

    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setattr(api_core, "get_token", load_token)
    monkeypatch.setattr(discovery, "get_token", load_token)
    with pytest.raises(HTTPException) as err:
        api_core.test_auth_provider("groq")
    _, detail = discovery._discover_provider_models("groq")
    assert err.value.status_code == 400
    assert detail and "sign in" in detail.lower()
    assert profile["access"] not in detail + err.value.detail
