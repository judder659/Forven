from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

from fastapi import HTTPException
from pydantic import ValidationError
import pytest

from forven import db
from forven.bot_factory.models import BotGoLiveRequest
from forven.control_plane import ops
from forven.control_plane.models import ApprovalDecisionBody, ConfirmBody, ExecutionModeBody, RecoveryRollbackBody
from forven.routers.strategies import LiveCeilingBody
from forven.strategy_lifecycle import LifecycleTransitionBody, StrategyPromoteBody
from forven.system_pause import is_system_paused, set_system_paused


@pytest.mark.parametrize("value", ["yes", "1", 1, 1.0, [], {}, "false", 0])
def test_confirmation_is_never_coerced(value: object) -> None:
    for model, fields in (
        (ConfirmBody, {}), (ExecutionModeBody, {"mode": "paper"}), (RecoveryRollbackBody, {"batch_id": "review"}),
    ):
        with pytest.raises(ValidationError):
            model.model_validate({"confirm": value, **fields})


@pytest.mark.parametrize("enabled", [0, 1, "false", "yes", {}, [], None])
def test_malformed_switch_value_cannot_change_the_kill_switch(
    monkeypatch: pytest.MonkeyPatch, enabled: object,
) -> None:
    toggle = Mock()
    monkeypatch.setattr(ops, "set_kill_switch_enabled", toggle)
    result = ops.post_kill_switch_toggle({"enabled": enabled})
    assert result["ok"] is False
    toggle.assert_not_called()
    assert ops.post_kill_switch_toggle({"enabled": True})["ok"] is True
    toggle.assert_called_once_with(True)


@pytest.mark.parametrize("value", [True, False, "1000", float("inf"), float("nan"), -1, 0, 0.001, 10.005, 0.01100001])
def test_capital_controls_require_finite_positive_json_numbers(value: object) -> None:
    for model, fields in (
        (ApprovalDecisionBody, {}), (StrategyPromoteBody, {"to_status": "live_graduated"}),
        (LifecycleTransitionBody, {"strategy_id": "S0001", "to_state": "live_graduated"}),
        (BotGoLiveRequest, {"confirm": "GO LIVE"}),
    ):
        with pytest.raises(ValidationError):
            model.model_validate({"live_notional_ceiling_usd": value, **fields})
        assert model.model_validate({"live_notional_ceiling_usd": 250, **fields}).live_notional_ceiling_usd == 250
        for valid in (0.01, 0.29, 250.05):
            assert model.model_validate({"live_notional_ceiling_usd": valid, **fields}).live_notional_ceiling_usd == valid
    with pytest.raises(ValidationError):
        LiveCeilingBody.model_validate({"ceiling_usd": value})


def test_clearing_an_existing_cap_requires_explicit_null() -> None:
    for data in ({}, {"celing_usd": 250}, {"clear": True}):
        with pytest.raises(ValidationError):
            LiveCeilingBody.model_validate(data)
    assert LiveCeilingBody.model_validate({"ceiling_usd": None}).ceiling_usd is None


@pytest.mark.parametrize("overrides", [
    {"accountValue": True}, {"accountValue": "bad"}, {"accountValue": float("inf")},
    {"degraded": True}, {"source": "paper"}, {"source": "estimated"}, {"source": ""},
    {"account_scope": "different"},
])
def test_equity_reset_cannot_use_an_unverified_balance(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, overrides: dict,
) -> None:
    row = {"accountValue": 1500, "account_scope": "original", "source": "exchange", **overrides}
    monkeypatch.setattr("forven.daemon._book_aware_account_value", lambda testnet: row)
    monkeypatch.setattr("forven.api_domains.trading.current_account_scope", lambda: "original")
    baseline = {"high_water_mark": 1700, "daily_loss_halt": True}
    db.kv_set("risk_state", baseline)
    with pytest.raises(HTTPException) as exc:
        ops.post_equity_rebaseline(ConfirmBody(confirm=True))
    assert exc.value.status_code in {409, 502}
    assert db.kv_get("risk_state") == baseline


def test_halt_pauses_first_and_never_counts_failures_or_leaks_receipts(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def close() -> list[dict]:
        assert is_system_paused()
        return [
            {"coin": "BTC", "size": 1.0, "side": "sell", "attempts": 1,
             "result": {"filled_size": 1.0, "exit_price": 100, "secret": "private-receipt"}},
            {"coin": "ETH", "error": "private-error", "close_pending": True},
            {"error": "private-trace"}, {},
        ]

    attempt = Mock(side_effect=close)
    monkeypatch.setattr(ops, "close_all_positions", attempt)
    assert ops.post_emergency_halt(ConfirmBody(confirm=False))["ok"] is False
    attempt.assert_not_called()
    assert not is_system_paused()
    result = ops.post_emergency_halt(ConfirmBody(confirm=True))
    attempt.assert_called_once()
    assert result["ok"] is False and result["system_paused"] is True
    assert result["requires_reconciliation"] is True
    assert [row["coin"] for row in result["closed"]] == ["BTC"]
    assert result["unconfirmed_count"] == 3
    assert "private" not in str(result)
    assert "venue" in result["error"].lower()


@pytest.mark.parametrize("returned", [None, {}, TimeoutError("secret"), [None]])
def test_ambiguous_stop_cannot_look_successful(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, returned: object,
) -> None:
    monkeypatch.setattr(ops, "close_all_positions", Mock(side_effect=[returned]))
    result = ops.post_emergency_halt(ConfirmBody(confirm=True))
    assert result["ok"] is False and is_system_paused()
    assert result["system_paused"] is True and result["closed"] == []
    assert result["requires_reconciliation"] is True
    assert "secret" not in str(result)


@pytest.mark.parametrize("kind", ["live", "paper"])
def test_remaining_live_positions_need_review_but_local_paper_rows_are_untouched(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO trades(id, strategy, asset, direction, status, execution_type, size, opened_at)
               VALUES ('remaining', 'S1', 'BTC', 'long', 'OPEN', ?, 1, datetime('now'))""", (kind,),
        )
    monkeypatch.setattr(ops, "close_all_positions", lambda: [])
    result = ops.post_emergency_halt(ConfirmBody(confirm=True))
    assert result["system_paused"] is True and result["ok"] is (kind == "paper")
    assert result["open_live_rows"] == int(kind == "live")
    assert result["requires_reconciliation"] is (kind == "live")
    assert result["closed"] == []


def test_halt_does_not_claim_pause_if_someone_resumed_while_closing(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def concurrent_resume() -> list[dict]:
        assert is_system_paused()
        set_system_paused(False)
        return []

    monkeypatch.setattr(ops, "close_all_positions", concurrent_resume)
    result = ops.post_emergency_halt(ConfirmBody(confirm=True))
    assert result["ok"] is False and result["system_paused"] is False
    assert "pause" in result["error"].lower()


def test_failed_pause_or_audit_cannot_silence_an_explicit_emergency_exit(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops, "set_system_paused", Mock(side_effect=RuntimeError("private storage error")))
    monkeypatch.setattr(ops, "log_activity", Mock(side_effect=RuntimeError("private audit error")))
    exit_now = Mock(return_value=[])
    monkeypatch.setattr(ops, "close_all_positions", exit_now)
    result = ops.post_emergency_halt(ConfirmBody(confirm=True))
    exit_now.assert_called_once()
    assert result["ok"] is False and result["system_paused"] is False
    assert "pause" in result["error"].lower()
    assert "private" not in str(result)


@pytest.mark.parametrize("path,handler", [
    ("system/trading/reset", "post_trading_halt_reset"), ("risk/equity/rebaseline", "post_equity_rebaseline"),
])
def test_risk_controls_cannot_apply_a_review_from_another_account(
    monkeypatch: pytest.MonkeyPatch, path: str, handler: str,
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from forven.routers.ops import router

    monkeypatch.delenv("FORVEN_API_KEY", raising=False)
    monkeypatch.delenv("FORVEN_OPERATOR_KEY", raising=False)
    monkeypatch.setenv("FORVEN_BIND_HOST", "127.0.0.1")
    monkeypatch.setattr("forven.api_domains.trading.current_account_scope", lambda: "current")
    apply = Mock(return_value={"ok": True})
    monkeypatch.setattr(ops, handler, apply)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        url = f"/api/{path}"
        assert client.post(url, json={"confirm": True}, headers={"X-Forven-Account-Scope": "old"}).status_code == 409
        assert client.post(url, json={"confirm": "yes"}).status_code == 422
        apply.assert_not_called()
        assert client.post(url, json={"confirm": True}, headers={"X-Forven-Account-Scope": "current"}).is_success
        apply.assert_called_once()
