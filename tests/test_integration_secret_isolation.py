"""A Propr key change must not downgrade storage for other connected services."""

import asyncio
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from fastapi.testclient import TestClient

from forven import api, api_core, db
from forven.routers import propr
from forven.secret_storage import is_encrypted_secret


@pytest.fixture
def enabled(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(propr, "propr_enabled", lambda: True)
    adapter = Mock()
    adapter.get_status.return_value = {"enabled": True}
    monkeypatch.setattr(propr, "_propr", lambda: adapter)


def _stored() -> dict:
    with db.get_db() as conn:
        return json.loads(conn.execute("SELECT value FROM kv WHERE key=?", (api_core._SETTINGS_SECRET_STORAGE_KEY,)).fetchone()[0])


@pytest.mark.parametrize("action", ["add", "replace", "clear"])
def test_propr_edit_keeps_all_credentials_encrypted(enabled: None, action: str) -> None:
    expected = {"hyperliquid_private_key": "synthetic-venue-secret", "discord_webhook_url": "synthetic-hook"}
    previous = {} if action == "add" else {"propr_api_key": "synthetic-old"}
    api_core._save_settings_secrets({**expected, **previous})
    original = _stored()
    assert all(is_encrypted_secret(value) for value in original.values())
    if action == "clear":
        response = propr.propr_clear_api_key()
    else:
        response = propr.propr_set_api_key(propr.ApiKeyRequest(api_key="synthetic-new"))
        expected["propr_api_key"] = "synthetic-new"
    assert response["ok"] is True
    assert "synthetic-" not in json.dumps(response)
    assert api_core._load_settings_secrets() == expected
    raw = _stored()
    assert set(raw) == set(expected)
    assert all(is_encrypted_secret(value) for value in raw.values())
    for field in ("hyperliquid_private_key", "discord_webhook_url"):
        assert raw[field] == original[field]
    assert "synthetic-" not in json.dumps(raw)


@pytest.mark.parametrize("operation", ["replace", "clear"])
def test_corrupt_store_is_not_overwritten(enabled: None, operation: str) -> None:
    sentinel = ["unexpected legacy data"]
    db.kv_set(api_core._SETTINGS_SECRET_STORAGE_KEY, sentinel)
    with pytest.raises(HTTPException) as exc:
        if operation == "clear":
            propr.propr_clear_api_key()
        else:
            propr.propr_set_api_key(propr.ApiKeyRequest(api_key="synthetic-new"))
    assert exc.value.status_code == 503
    assert "restore" in str(exc.value.detail).lower()
    assert "synthetic" not in str(exc.value.detail)
    assert db.kv_get(api_core._SETTINGS_SECRET_STORAGE_KEY) == sentinel


def test_startup_reprotects_mixed_legacy_credentials_once_without_rotating_siblings(enabled: None) -> None:
    from forven.control_plane.credentials import protect_legacy_settings

    api_core._save_settings_secrets({"propr_api_key": "synthetic-active"})
    original = _stored()
    db.kv_set(api_core._SETTINGS_SECRET_STORAGE_KEY, {**original, "discord_webhook_url": "synthetic-old"})
    assert protect_legacy_settings()
    protected = _stored()
    assert protected["propr_api_key"] == original["propr_api_key"]
    assert is_encrypted_secret(protected["discord_webhook_url"])
    assert not protect_legacy_settings()
    assert _stored() == protected
    assert api_core._load_settings_secrets() == {
        "propr_api_key": "synthetic-active", "discord_webhook_url": "synthetic-old",
    }


def test_database_boot_failure_stops_before_recovery(
    enabled: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import config, preflight, warning_throttle
    from forven.gauntlet import engine

    monkeypatch.setattr(api, "_configure_runtime_logging", lambda: None)
    monkeypatch.setattr(api, "_spawn_zombie_reaper", lambda: None)
    monkeypatch.setattr(warning_throttle, "install", lambda: None)
    monkeypatch.setattr(preflight, "check_dependencies", lambda: [])
    monkeypatch.setattr(config, "ensure_seed_data_bootstrapped", lambda: 0)
    monkeypatch.setattr(db, "init_db", Mock(side_effect=OSError("synthetic I/O failure")))
    monkeypatch.setattr(engine, "recover_stale_running_steps",
                        lambda **kw: pytest.fail("Recovery started after an unsuccessful database bootstrap"))
    with pytest.raises(RuntimeError, match="Database initialization failed"):
        with TestClient(api.app):
            pytest.fail("API accepted traffic on a broken database")


def test_normal_startup_repairs_legacy_records_with_integration_disabled(
    enabled: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(propr, "propr_enabled", lambda: False)
    monkeypatch.setattr(api_core, "_bootstrap_scheduler_jobs", lambda: None)
    monkeypatch.setattr(api_core, "_API_EVENT_LOOP", api_core._API_EVENT_LOOP)
    db.kv_set(api_core._SETTINGS_SECRET_STORAGE_KEY, {"discord_webhook_url": "synthetic-hook"})
    api._initialize_local_storage()
    asyncio.run(api_core._on_startup())
    assert is_encrypted_secret(_stored()["discord_webhook_url"])
    assert "rotate affected credentials" in caplog.text
    assert "synthetic-hook" not in caplog.text


def test_undecryptable_store_is_never_partially_rewritten(
    enabled: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.control_plane.credentials import protect_legacy_settings

    api_core._save_settings_secrets({"propr_api_key": "synthetic-active"})
    mixed = {**_stored(), "discord_webhook_url": "synthetic-other"}
    db.kv_set(api_core._SETTINGS_SECRET_STORAGE_KEY, mixed)
    monkeypatch.setenv("FORVEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    for change in (protect_legacy_settings, propr.propr_clear_api_key, api_core._load_settings_secrets):
        with pytest.raises(HTTPException) as failure:
            change()
        assert failure.value.status_code == 503
        assert "synthetic" not in str(failure.value.detail)
        assert "restore" in str(failure.value.detail).lower()
        assert _stored() == mixed


def test_unreadable_profile_blocks_unrelated_setting_overwrite(enabled: None) -> None:
    invalid = ["synthetic-corrupt"]
    db.kv_set(api_core._SETTINGS_SECRET_STORAGE_KEY, invalid)
    with pytest.raises(HTTPException) as failure:
        api_core.put_settings_section("ui", {"setup_wizard_completed_at": None})
    assert failure.value.status_code == 503
    assert db.kv_get(api_core._SETTINGS_SECRET_STORAGE_KEY) == invalid


def test_malformed_ciphertext_input_cannot_break_future_credential_reads(enabled: None) -> None:
    api_core._save_settings_secrets({"propr_api_key": "synthetic-active"})
    previous = _stored()
    with pytest.raises(HTTPException) as failure:
        propr.propr_set_api_key(propr.ApiKeyRequest(api_key="fernet:synthetic-malformed"))
    assert failure.value.status_code == 422
    assert _stored() == previous
