"""The dashboard must fail closed and keep account failures isolated."""
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from fastapi.testclient import TestClient

from forven import db, propr_scorecard
from forven.control_plane import credentials, propr_overview
from forven.routers import propr


@pytest.fixture
def adapter(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.delenv("FORVEN_PROPR_API_KEY", raising=False)
    monkeypatch.setenv("FORVEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(propr, "propr_enabled", lambda: True)
    venue = Mock()
    venue.get_status.return_value = {"enabled": True, "connected": False}
    venue.resolve_account.return_value = ("account-one", "first")
    venue.close_position.return_value = {"filled_size": 1}
    venue.cancel_order.return_value = {"cancelled": True}
    monkeypatch.setattr(propr, "_propr", lambda: venue)
    return venue


def test_disabled_local_status_never_reads_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    venue = Mock()
    venue.get_status.return_value = {"enabled": False}
    monkeypatch.setattr(propr, "_propr", lambda: venue)
    monkeypatch.setattr(propr, "propr_connection_info", lambda: pytest.fail("hidden surface"))
    monkeypatch.setattr(propr, "propr_enabled", lambda: False)
    assert propr.propr_status(remote=False) == {"enabled": False}
    with pytest.raises(HTTPException) as exc:
        propr.propr_scorecard(background=True)
    assert exc.value.status_code == 404


def test_local_capability_and_atomic_revision_rotation(adapter: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    invalidate = Mock()
    monkeypatch.setattr(propr_scorecard, "invalidate_scorecard", invalidate)
    initial = propr.propr_status(remote=False)
    assert initial["background_scorecard"] and not initial["environment_key"] and initial["credential_revision"] == ""
    adapter.get_status.assert_called_once_with(include_remote=False)
    revisions = set()
    for text in ["fixture-secret", "fixture-secret", None]:
        credentials.change_propr_key(text)
        response = propr.propr_status(remote=False)
        assert "fixture-secret" not in str(response)
        revisions.add(UUID(response["credential_revision"]))
    assert len(revisions) == 3 and invalidate.call_count == 3
    monkeypatch.setenv("FORVEN_PROPR_API_KEY", "private-fixture")
    status = propr.propr_status(remote=False)
    assert status["environment_key"] is True and "private-fixture" not in str(status)


def test_revision_and_secret_roll_back_together(adapter: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    credentials.change_propr_key("original")
    old = credentials.propr_connection_info()
    invalidate = Mock()
    monkeypatch.setattr(propr_scorecard, "invalidate_scorecard", invalidate)

    def fail_revision(key: str, value: object) -> None:
        if key == credentials._PROPR_REVISION:
            raise OSError("synthetic failure")
        db.kv_set(key, value)

    monkeypatch.setattr(credentials, "kv_set", fail_revision)
    with pytest.raises(HTTPException) as exc:
        credentials.change_propr_key("replacement")
    assert exc.value.status_code == 503 and "synthetic failure" not in exc.value.detail
    assert credentials.propr_connection_info() == old
    assert db.kv_get("forven:settings:secrets")["propr_api_key"] == "original"
    invalidate.assert_not_called()


def test_overview_and_remote_status_use_bounded_helpers(adapter: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    overview = Mock(return_value={"status": {"enabled": True}, "orders": None})
    status = Mock(return_value={"enabled": True, "orders_allowed": False})
    monkeypatch.setattr(propr_overview, "load_overview", overview)
    monkeypatch.setattr(propr_overview, "load_status", status)
    assert propr.propr_overview() == overview.return_value
    assert propr.propr_status() == status.return_value
    overview.assert_called_once_with(adapter)
    status.assert_called_once_with(adapter)
    adapter.get_status.assert_not_called()


def test_scorecard_query_optimizes_the_page_without_breaking_existing_clients(
    adapter: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.api import app

    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 30128))
    read = Mock(return_value={"pending": True})
    monkeypatch.setattr(propr_scorecard, "get_scorecard", read)
    url = "/api/propr/scorecard"
    assert client.get(url + "?background=true&include_track_record=false").json() == {"pending": True}
    read.assert_called_once_with(background=True, force=False, include_track_record=False)
    read.return_value = {"strategies": [], "trades": []}
    assert client.get(url).json() == read.return_value
    read.assert_called_with(background=False, force=False, include_track_record=True)
    read.side_effect = propr_scorecard.ProprScorecardUnavailable("private upstream data")
    failed = client.get(url + "?background=true")
    assert failed.status_code == 503
    assert "private" not in failed.text and "retry" in failed.text
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "fixture-operator")
    assert client.get(url).status_code in (401, 403)
    assert read.call_count == 3


@pytest.mark.parametrize("action", ["close", "cancel"])
@pytest.mark.parametrize("changed", ["account", "revision", "attempt", "outage", "current"])
def test_review_is_bound_to_account_attempt_and_credentials(adapter: Mock, action: str, changed: str) -> None:
    from forven.api import app

    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 30128))
    review = {"account_id": "account-one", "credential_revision": "", "attempt_id": "first"}
    if changed == "account":
        adapter.resolve_account.return_value = ("other", "first")
    elif changed == "attempt":
        adapter.resolve_account.return_value = ("account-one", "second")
    elif changed == "revision":
        credentials.change_propr_key("fixture-key")
    elif changed == "outage":
        adapter.resolve_account.side_effect = RuntimeError("private failure")
    if action == "close":
        url = "/api/propr/positions/close"
        body = {"asset": "BTC", "quantity": 1, "position_side": "short", "review": review}
        assert client.post(url, json=body).status_code == 400
        reply = client.post(url, json={**body, "confirm": True})
    else:
        reply = client.post("/api/propr/orders/fixture-id/cancel", json=review)
    assert "private" not in reply.text
    if changed != "current":
        assert reply.status_code == (503 if changed == "outage" else 409)
        adapter.close_position.assert_not_called()
        adapter.cancel_order.assert_not_called()
        return
    assert reply.status_code == 200
    adapter.resolve_account.assert_called_once_with(force_refresh=True)
    if action == "close":
        adapter.close_position.assert_called_once_with("BTC", 1, "buy")
    else:
        adapter.cancel_order.assert_called_once_with("", "fixture-id")
