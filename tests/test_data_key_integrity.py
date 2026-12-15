"""Data provider probes cannot replace keys or manufacture a successful test."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException, FastAPI
from fastapi.testclient import TestClient

from forven import api_core as core, config, db
from forven.polygon_client import PolygonClient, PolygonError
from forven.routers.auth import router
from forven.secret_storage import is_encrypted_secret

KEY = "synthetic-polygon-credential"
STORE = "forven:settings:api-keys"
URL = "/api/settings/api-keys"


@pytest.fixture
def data_keys(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.delenv("POLYGON_API_KEY", raising=False)
    monkeypatch.setenv("FORVEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def save(client: TestClient, value: str = KEY) -> None:
    result = client.post(URL, json={"source": "polygon", "api_key": value})
    assert result.status_code == 200 and result.json()["status"] == "ok"
    assert value not in result.text


def test_key_roundtrip_shows_safe_current_status(
    data_keys: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert core.get_settings()["polygon_has_key"] is False
    save(data_keys)
    assert config.get_polygon_api_key() == KEY
    assert is_encrypted_secret(db.kv_get(STORE)["polygon"]["value"])
    monkeypatch.setattr(PolygonClient, "validate_key", lambda self: self._api_key == KEY)
    response = data_keys.post(f"{URL}/polygon/test")
    assert response.status_code == 200 and response.json()["test_status"] == "success"
    monkeypatch.setenv("POLYGON_API_KEY", "synthetic-override")
    snapshot = core.get_settings()
    assert snapshot["polygon_has_key"] is True and snapshot["polygon_env_override"] is True
    assert snapshot["polygon_test_status"] == "success" and snapshot["polygon_last_tested"]
    assert KEY not in json.dumps(snapshot) and "synthetic-override" not in json.dumps(snapshot)
    save(data_keys, "replacement")
    assert core.get_settings()["polygon_test_status"] is None
    assert data_keys.delete(f"{URL}/polygon").status_code == 200
    assert core.get_settings()["polygon_has_key"] is False
    assert config.get_polygon_api_key() == "synthetic-override"


@pytest.mark.parametrize("action", ["delete", "replace", "recreate", "other"])
def test_late_key_probe_rechecks_current_record(
    data_keys: TestClient, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    save(data_keys)

    def race(self: PolygonClient) -> bool:
        # If the probe is holding a database writer, this legitimate edit fails.
        if action in {"delete", "recreate"}:
            core.delete_settings_api_key("polygon")
        if action == "other":
            store = core._load_api_keys_payload()
            core._save_api_keys_payload({**store, "tiingo": {"value": "preserve-me"}})
        elif action != "delete":
            core.post_settings_api_key(core.SettingsApiKeyBody(
                source="polygon", api_key=KEY if action == "recreate" else "replacement",
            ))
        return True

    monkeypatch.setattr(PolygonClient, "validate_key", race)
    result = data_keys.post(f"{URL}/polygon/test")
    assert KEY not in result.text
    store = core._load_api_keys_payload()
    if action == "other":
        assert result.status_code == 200 and store["polygon"]["test_status"] == "success"
        assert store["tiingo"]["value"] == "preserve-me"
    else:
        assert result.status_code == 409 and "changed" in result.json()["detail"].lower()
        if action == "delete":
            assert "polygon" not in store
        else:
            assert store["polygon"]["test_status"] is None
            assert store["polygon"]["value"] == (KEY if action == "recreate" else "replacement")


@pytest.mark.parametrize("failure", [PolygonError(KEY), {"status": "ERROR"}, [], None])
def test_unavailable_or_invalid_response_never_passes(
    data_keys: TestClient, monkeypatch: pytest.MonkeyPatch, failure: object,
) -> None:
    save(data_keys)
    probe = Mock(side_effect=failure) if isinstance(failure, Exception) else Mock(return_value=failure)
    monkeypatch.setattr(PolygonClient, "_request", probe)
    result = data_keys.post(f"{URL}/polygon/test")
    assert result.status_code == 200 and result.json()["test_status"] == "unavailable"
    assert "retry" in result.json()["message"].lower()
    assert KEY not in result.text + json.dumps(db.kv_get(STORE))
    assert data_keys.get(URL).json()[0]["test_status"] == "unavailable"


def test_probe_error_never_persists_raw_exception(
    data_keys: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    save(data_keys)
    monkeypatch.setattr(PolygonClient, "validate_key", Mock(side_effect=RuntimeError(KEY)))
    response = data_keys.post(f"{URL}/polygon/test")
    assert KEY not in response.text + json.dumps(db.kv_get(STORE))
    assert response.json()["test_status"] == "unavailable"


def test_legacy_key_can_be_checked_but_unsupported_source_cannot_pass(
    data_keys: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    core._save_api_keys_payload({"polygon": KEY, "tiingo": {"value": "other-key"}})
    monkeypatch.setattr(PolygonClient, "validate_key", lambda self: False)
    unsupported = data_keys.post(f"{URL}/tiingo/test")
    assert unsupported.status_code == 422 and "cannot test" in unsupported.json()["detail"].lower()
    assert "test_status" not in db.kv_get(STORE)["tiingo"]
    denied = data_keys.post(f"{URL}/polygon/test")
    assert denied.status_code == 200 and denied.json()["test_status"] == "failed"
    assert KEY not in denied.text + json.dumps(db.kv_get(STORE))


@pytest.mark.parametrize("record", [[], {"polygon": ["unexpected"]}, {"polygon": {"value": {"k": 1}}}])
def test_damaged_key_store_survives_read_and_edit_attempts(data_keys: TestClient, record: object) -> None:
    db.kv_set(STORE, record)
    for operation in (
        core.get_settings_api_keys,
        lambda: core.post_settings_api_key(core.SettingsApiKeyBody(source="polygon", api_key=KEY)),
        lambda: core.delete_settings_api_key("polygon"),
    ):
        with pytest.raises(HTTPException) as failure:
            operation()
        assert failure.value.status_code == 503
        assert db.kv_get(STORE) == record


def test_invalid_pre_encrypted_input_does_not_break_the_store(data_keys: TestClient) -> None:
    save(data_keys)
    before = db.kv_get(STORE)
    fake = before["polygon"]["value"][:13] + "corrupt"
    result = data_keys.post(URL, json={"source": "polygon", "api_key": fake})
    assert result.status_code == 422 and fake not in result.text
    assert db.kv_get(STORE) == before
