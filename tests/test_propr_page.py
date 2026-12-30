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
    venue.close_position.return_value = {"filled_size": 1, "exit_price": 102}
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


@pytest.fixture
def desk(adapter: Mock, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from forven.api import app
    from forven.exchange import propr as exchange

    adapter._position_quantity = exchange._position_quantity
    adapter.position_side = exchange.position_side
    adapter._ACTIVE_ATTEMPT_STATUSES = exchange._ACTIVE_ATTEMPT_STATUSES
    adapter.get_api_key.return_value = "fixture-key"
    adapter.raw_positions.return_value = [
        {"accountId": "account-one", "asset": "BTC", "quantity": "-1", "positionId": "p1", "markPrice": 101}
    ]
    adapter.get_order.return_value = {
        "accountId": "account-one", "orderId": "order:1", "status": "open",
        "side": "buy", "asset": "BTC", "type": "stop_market", "reduceOnly": True, "triggerPrice": "115",
    }
    snapshot = {
        "status": {"connected": True, "enabled": True, "account_id": "account-one", "attempt_id": "first",
                   "account_value": 5100, "user_id": "sensitive-profile", "orders_allowed": True,
                   "closes_allowed": True, "account_type": "paper", "attempt_status": "active"},
        "attempts": [{"accountId": "account-one", "id": "first", "challengeId": "ch1", "status": "active"}],
        "challenges": [{"id": "ch1", "initialBalance": 5000, "phases": [
            {"maxDailyLossPercent": 3, "maxDrawdownPercent": 6, "profitTargetPercent": 10, "drawdownType": "static"}
        ]}],
        "positions": adapter.raw_positions.return_value,
        "orders": [adapter.get_order.return_value],
        "trades": [],
    }
    monkeypatch.setattr(propr_overview, "load_overview", lambda _: snapshot)
    return TestClient(app, base_url="http://localhost", client=("127.0.0.1", 30128))


def test_connection_probe_has_no_remote_payload_and_never_accepts_an_empty_user(
    desk: TestClient, adapter: Mock,
) -> None:
    response = desk.post("/api/propr/connection-test")
    assert response.json() == {"ok": True, "checks": [
        {"name": label, "ok": True} for label in ("user", "attempts", "account", "positions")
    ]}
    assert "sensitive" not in response.text and "account-one" not in response.text
    data = propr_overview.load_overview(adapter)
    data["status"]["user_id"] = None
    data["status"]["connection_error"] = "sensitive"
    response = desk.post("/api/propr/connection-test")
    assert not response.json()["ok"] and "sensitive" not in response.text
    adapter.close_position.assert_not_called()
    adapter.cancel_order.assert_not_called()


def test_first_connection_previews_real_challenge_limits_without_changing_the_daily_anchor(
    desk: TestClient, adapter: Mock,
) -> None:
    from forven import propr_mirror as mirror

    preview = desk.get("/api/propr/overview").json()["limits"]
    assert preview["preview"] and preview["daily_loss_limit_usd"] == 150
    assert preview["profit_target_usd"] == 500 and preview["profit_progress_usd"] == 100
    assert preview["day_start_equity"] is None and preview["daily_loss"] is None
    assert not mirror.get_halt_state() and not mirror.challenge_halt("account-one", "first")
    propr_overview.load_overview(adapter)["status"]["attempt_status"] = "failed"
    blocked = desk.get("/api/propr/overview").json()["status"]
    assert not blocked["orders_allowed"] and blocked["closes_allowed"] and blocked["entry_block"]


@pytest.mark.parametrize("change", ["quantity", "identity", "price", "lost", "current"])
def test_browser_exit_rechecks_position_and_rejects_ambiguous_receipts(
    desk: TestClient, adapter: Mock, change: str,
) -> None:
    read = desk.get("/api/propr/overview").json()
    review = {"account_id": "account-one", "attempt_id": "first", "credential_revision": "",
              "snapshot": read["positions"][0]["review_snapshot"]}
    row = adapter.raw_positions.return_value[0]
    row["markPrice"] = 99  # healthy market movement does not invalidate the review
    if change == "quantity":
        row["quantity"] = "-2"
    if change == "identity":
        row["positionId"] = "replacement"
    if change == "price":
        adapter.close_position.return_value = {"filled_size": 1, "close_price": 100}
    if change == "lost":
        adapter.close_position.side_effect = TimeoutError("sensitive")
    response = desk.post("/api/propr/positions/close", json={
        "asset": "BTC", "quantity": 1, "position_side": "short", "confirm": True, "review": review,
    })
    assert "sensitive" not in response.text
    if change in {"quantity", "identity"}:
        assert response.status_code == 409
        adapter.close_position.assert_not_called()
    elif change == "current":
        assert response.json()["ok"] and response.json()["result"]["exit_price"] == 102
        adapter.close_position.assert_called_once_with("BTC", 1, "buy")
    else:
        assert response.status_code == 502


@pytest.mark.parametrize("change", ["partial", "owner", "unknown", "wrong_id", "current"])
def test_cancel_rechecks_reviewed_resting_order_and_demands_confirmation(
    desk: TestClient, adapter: Mock, change: str,
) -> None:
    row = desk.get("/api/propr/overview").json()["orders"][0]
    review = {"account_id": "account-one", "attempt_id": "first", "credential_revision": "",
              "snapshot": row["review_snapshot"]}
    if change == "partial":
        adapter.get_order.return_value.update(status="partially_filled", cumulativeQuantity=0.1)
    if change == "owner":
        adapter.get_order.return_value.update(account_id="foreign")
    if change == "unknown":
        adapter.cancel_order.return_value = {"already_filled_or_cancelled": True, "error": "sensitive"}
    if change == "wrong_id":
        adapter.cancel_order.return_value = {"order_id": "other", "cancelled": True}
    response = desk.post("/api/propr/orders/order%3A1/cancel", json=review)
    assert "sensitive" not in response.text
    if change in {"partial", "owner"}:
        assert response.status_code == 409
        adapter.cancel_order.assert_not_called()
    elif change == "current":
        assert response.json()["ok"] and response.json()["result"]["cancelled"]
    else:
        assert response.status_code == 502


def test_credential_edits_are_serialized_with_orders_and_reject_stale_revisions(
    desk: TestClient, adapter: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.propr_mirror import mirror_lock

    url = "/api/propr/api-key"
    edit = {"api_key": "reviewed-key", "credential_revision": ""}
    with mirror_lock():
        assert desk.put(url, json=edit).status_code == 409
        assert desk.post("/api/propr/orders/order:1/cancel").status_code == 409
    adapter.cancel_order.assert_not_called()
    assert desk.put(url, json=edit).status_code == 200
    assert desk.put(url, json={**edit, "api_key": "stale-key"}).status_code == 409
    assert desk.delete(url + "?credential_revision=").status_code == 409
    monkeypatch.setenv("FORVEN_PROPR_API_KEY", "environment-key")
    assert desk.delete(url).status_code == 409
    assert db.kv_get("forven:settings:secrets")["propr_api_key"] == "reviewed-key"


def test_mirror_revision_covers_risk_and_enabled_state_and_discloses_no_key(
    desk: TestClient, adapter: Mock,
) -> None:
    from forven import propr_mirror as mirror

    url = "/api/propr/mirror"
    revision = desk.get(url).json()["revision"]
    review = {"account_id": "account-one", "credential_revision": "", "attempt_id": "first"}
    change = {"enabled": True, "revision": revision, "review": review}
    db.kv_set("forven:settings", {mirror.MIRROR_RISK_SETTING_KEY: 1})
    assert desk.put(url, json=change).status_code == 409
    assert not mirror.mirror_enabled()
    change["revision"] = desk.get(url).json()["revision"]
    assert desk.put(url, json=change).status_code == 200
    assert desk.post(url + "/tick", json=change).status_code == 409
    payload = desk.get(url).json()
    assert payload["account_id"] == "account-one" and payload["attempt_id"] == "first"
    assert payload["risk_pct"] == 1 and "fixture-key" not in str(payload)
    adapter.resolve_account.return_value = ("other", "first")
    assert desk.post(url + "/tick", json={"review": review}).status_code == 409
    assert desk.put(url, json={"enabled": False}).status_code == 200
    skipped = desk.post(url + "/tick").json()
    assert skipped["ok"] is False and skipped["report"]["outcome"] == "skipped"


@pytest.mark.parametrize("damage", [None, [], {"T1": "bad leg"}, {"T1": {}}, {"T1": {"status": ["open"]}}])
def test_invalid_ledger_surfaces_a_warning_and_preserves_operator_stop(
    desk: TestClient, adapter: Mock, damage: object,
) -> None:
    from forven import propr_mirror as mirror

    url = "/api/propr/mirror"
    mirror.set_mirror_config(enabled=True, strategy_ids=["S1"])
    db.kv_set(mirror.STATE_KEY, damage)
    payload = desk.get(url).json()
    assert "ledger" in payload["ledger_error"] and payload["enabled"]
    assert desk.put(url, json={"enabled": False, "revision": payload["revision"]}).is_success
    assert desk.put(url, json={"enabled": True}).status_code == 409
    assert not mirror.mirror_enabled() and db.kv_get(mirror.STATE_KEY) == damage
