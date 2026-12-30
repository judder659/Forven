"""Run the operator API through the real Propr HTTP adapter against a loopback-only venue."""
from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from forven import db, propr_mirror, propr_scorecard
from forven.control_plane import propr_overview
from forven.control_plane.credentials import change_propr_key
from forven.exchange import liquidity, propr
from forven.propr_runs import scheduler_result
from tests.test_propr_scorecard import _insert_strategy
from tests.test_propr_venue import _insert_trade


class PaperVenue:
    """One challenge with a BTC position and two independent protective orders."""

    def __init__(self) -> None:
        self.key = "fixture-paper-only"
        self.asset_price = 50_000.0
        self.equity = 5000.0
        self.account = "account:paper"
        self.attempt = "attempt:1"
        self.kind = "paper"
        self.active = True
        self.orders: list[dict] = []
        self.trades: list[dict] = []
        self.positions: list[dict] = []
        self.writes: list[str] = []
        self.unexpected: list[str] = []

    def details(self) -> dict:
        return {
            "id": self.attempt, "accountId": self.account, "status": "active" if self.active else "failed",
            "currentPhaseId": "phase:1", "phases": [{"attemptPhaseId": "phase:1", "phaseId": "p1",
                                                      "status": "active", "startingBalance": "5000"}],
            "challenge": {"initialBalance": "5000", "phases": [
                {"phaseId": "p1", "maxDailyLossPercent": "3", "maxDrawdownPercent": "6",
                 "profitTargetPercent": "10", "drawdownType": "static"}
            ]},
            "account": {"id": self.account, "type": self.kind, "marginBalance": str(self.equity),
                        "highWaterMark": "5000"},
        }

    def create(self, batch: dict) -> list[dict]:
        received = batch["orders"]
        if len(received) > 1:
            assert batch["orderGroupId"] and len(received) == 3
        created = []
        for order in received:
            assert order["accountId"] == self.account and order["asset"] == "BTC"
            assert order["positionSide"] == ("long" if order["side"] == "buy" else "short")
            now = datetime.now(timezone.utc).isoformat()
            row = {**order, "orderId": f"order:{len(self.orders) + 1}", "createdAt": now,
                   "positionId": "position:1", "status": "open", "cumulativeQuantity": "0"}
            if order["timeInForce"] == "IOC":
                closing = order["reduceOnly"]
                assert closing == bool(self.positions)
                assert (order["side"] == "sell") == closing
                quantity = order["quantity"]
                realized = 0.0
                if closing:
                    assert quantity == self.positions[0]["quantity"]
                    realized = (self.asset_price - 50_000) * float(quantity)
                    self.positions.clear()
                else:
                    assert self.kind == "paper" and self.active
                    self.positions.append({"positionId": "position:1", "accountId": self.account, "asset": "BTC",
                                           "positionSide": "long", "quantity": quantity, "entryPrice": "50000"})
                self.equity += realized - 0.25
                row.update(status="filled", filledAt=now, averageFillPrice=str(self.asset_price),
                           cumulativeQuantity=quantity)
                self.trades.append({
                    "tradeId": f"fill:{len(self.trades) + 1}", "accountId": self.account,
                    "orderId": row["orderId"], "positionId": row["positionId"], "asset": "BTC",
                    "quantity": quantity, "price": str(self.asset_price), "fee": "0.25",
                    "type": "close" if closing else "open", "side": order["side"],
                    "executedAt": now, "realizedPnl": str(realized),
                })
            else:
                assert order["reduceOnly"] and order["type"] in {"stop_market", "take_profit_market"}
            self.orders.append(row)
            created.append(row)
        return created

    def request(self, method: str, target: str, data: dict) -> object:
        url = urlsplit(target)
        path = url.path
        root = f"/accounts/{self.account}"
        if method == "GET":
            if path == root + "/orders":
                oid = parse_qs(url.query).get("orderId")
                return {"orders": [row for row in self.orders if not oid or row["orderId"] == oid[0]]}
            return {
                "/users/me": {"userId": "paper-user", "email": "private@example.invalid"},
                "/challenge-attempts": {"challengeAttempts": [self.details()]},
                "/challenges": {"challenges": [self.details()["challenge"]]},
                f"/challenge-attempts/{self.attempt}": self.details(),
                "/leverage-limits/effective": [{"asset": "BTC", "maxLeverage": 5}],
                root + "/margin-config/BTC": {"configId": "btc", "leverage": 1, "marginMode": "cross"},
                root + "/trades": {"trades": self.trades},
                root + "/positions": {"positions": self.positions},
            }[path]
        self.writes.append(path)
        if method == "POST" and path == root + "/orders":
            return {"orders": self.create(data)}
        if method == "POST" and path.endswith("/cancel"):
            order = next(row for row in self.orders if path == root + f"/orders/{row['orderId']}/cancel")
            assert order["status"] == "open"
            order["status"] = "cancelled"
            return {"cancelled": True}
        raise ValueError("unexpected write")


@contextmanager
def paper_server(venue: PaperVenue) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def handle_request(self) -> None:
            code = 200
            try:
                if self.headers.get("X-API-Key") != venue.key:
                    code, result = 401, {"message": "private authentication failure"}
                else:
                    data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                    result = venue.request(self.command, self.path, data)
            except Exception:
                venue.unexpected.append(self.path)
                code, result = 400, {"message": "unexpected request"}
            body = json.dumps(result).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PUT = handle_request

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=3)


@pytest.fixture
def paper(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[PaperVenue]:
    venue = PaperVenue()
    for name in ("FORVEN_PROPR_API_KEY", "FORVEN_PROPR_ACCOUNT_ID", "FORVEN_ENV"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FORVEN_PROPR_ENABLED", "1")
    monkeypatch.setenv("FORVEN_ALLOW_PROPR_LIVE", "0")
    monkeypatch.setenv("FORVEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(propr, "_account_cache", {"account_id": None, "attempt_id": None, "at": 0.0})
    monkeypatch.setattr(propr, "_account_type_cache", {"type": None, "at": 0.0})
    monkeypatch.setattr(propr, "_leverage_limits_cache", {"limits": None, "at": 0.0})
    monkeypatch.setattr(propr_overview, "_VERIFIED", None)
    # Only the public Hyperliquid market inputs are synthetic. Run the Propr
    # account, permission, order construction and reconciliation code intact.
    monkeypatch.setattr(propr, "get_all_mids", lambda: {"BTC": venue.asset_price})
    monkeypatch.setattr(propr, "_quantize_size", lambda asset, size: round(size, 5))
    monkeypatch.setattr(propr, "_round_price", lambda price, asset: round(price))
    monkeypatch.setattr(liquidity, "check_order_liquidity", lambda *args: (True, "fixture"))
    propr_scorecard.invalidate_scorecard()
    with paper_server(venue) as base_url:
        monkeypatch.setenv("FORVEN_PROPR_API_BASE", base_url)
        try:
            yield venue
        finally:
            propr_scorecard.invalidate_scorecard()
    assert not venue.unexpected


def test_paper_lifecycle_with_reviewed_roster_and_real_adapter(paper: PaperVenue) -> None:
    from forven.api import app

    _insert_strategy("S-PAPER", "paper")
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 30128))
    root = "/api/propr"
    local = root + "/status?remote=false"
    assert client.get(local).json()["api_key_configured"] is False
    assert client.put(root + "/api-key", json={"api_key": paper.key, "credential_revision": ""}).is_success
    revision = client.get(local).json()["credential_revision"]
    probe = client.post(root + "/connection-test")
    assert probe.json()["ok"] and "private" not in probe.text and paper.key not in probe.text
    overview = client.get(root + "/overview").json()
    assert overview["status"]["orders_allowed"] and not overview["status"]["allow_live"]
    assert overview["limits"]["daily_loss_limit_usd"] == 150
    url = root + "/mirror"
    review = {"account_id": paper.account, "attempt_id": paper.attempt, "credential_revision": revision}
    config = client.get(url).json()
    edit = client.put(url, json={"enabled": True, "strategies": ["S-PAPER"],
                                 "revision": config["revision"], "review": review})
    assert edit.is_success, edit.text
    _insert_trade("T-PAPER", "S-PAPER")
    request = {"review": review, "revision": client.get(url).json()["revision"]}
    assert client.post(url + "/tick", json={**request, "exits_only": True}).json()["ok"]
    assert not paper.writes
    result = client.post(url + "/tick", json=request).json()
    assert result["ok"] and result["report"]["counts"]["opened"] == 1, result
    assert len(paper.orders) == 3 and len(paper.positions) == 1
    assert propr_mirror.mirror_tick()["opened"] == 0 and len(paper.writes) == 1
    assert client.get(url).json()["state"]["T-PAPER"]["quantity"] == 0.05
    card = client.get(root + "/scorecard?include_track_record=false&refresh=true").json()
    assert card["trades"][0]["venue_open"] and card["account"]["trading_net_usd"] == -0.25, card
    paper.asset_price = 51_000
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET status = 'CLOSED', closed_at = ?, exit_price = 51000 WHERE id = 'T-PAPER'",
                     (datetime.now(timezone.utc).isoformat(),))
    paper.kind = "funded"  # existing exits remain available after the paper bypass ends
    result = client.post(url + "/tick", json={**request, "exits_only": True}).json()
    assert result["ok"] and result["report"]["counts"]["closed"] == 1, result
    assert not paper.positions and [o["status"] for o in paper.orders] == ["filled", "cancelled", "cancelled", "filled"]
    assert client.get(url).json()["last_run"]["exits_only"]
    card = client.get(root + "/scorecard?include_track_record=false&refresh=true").json()
    assert card["account"]["trading_net_usd"] == 49.5 and not card["ledger_errors"], card
    assert card["fidelity"] == {"trades": 1, "mirror_sum_r": 0.495, "source_sum_r": 0.5}
    assert client.put(url, json={"enabled": False}).is_success
    assert client.delete(root + "/api-key", params={"credential_revision": revision}).is_success
    assert not client.get(local).json()["api_key_configured"]


def _start_challenge(paper: PaperVenue) -> None:
    change_propr_key(paper.key)
    _insert_strategy("S-PAPER", "paper")
    propr_mirror.set_mirror_config(enabled=True, strategy_ids=["S-PAPER"], account=(paper.account, paper.attempt))
    _insert_trade("T-PAPER", "S-PAPER")


@pytest.mark.parametrize(("active", "kind", "reason"), [
    (False, "paper", "active Propr challenge"), (True, "funded", "verified paper account"),
    (True, "", "verified paper account"),
])
def test_ended_or_unverified_challenge_holds_new_entries(
    paper: PaperVenue, active: bool, kind: str, reason: str,
) -> None:
    _start_challenge(paper)
    paper.active, paper.kind = active, kind
    report = propr_mirror.mirror_tick()
    assert reason in " ".join(report["halted"])
    assert report["deferred"] == 1 and not paper.writes
    assert propr_mirror.get_state()["T-PAPER"]["status"] == "pending"


def test_new_challenge_does_not_inherit_pending_trades_or_old_daily_readings(paper: PaperVenue) -> None:
    _start_challenge(paper)
    paper.kind = "funded"
    assert propr_mirror.mirror_tick()["deferred"] == 1
    original = paper.attempt
    old_ledger = propr_mirror.get_state()
    old_roster = propr_mirror.mirror_roster()
    paper.attempt, paper.kind = "attempt:2", "paper"
    assert propr_mirror.mirror_tick()["errors"] == 1
    with pytest.raises(propr_mirror.MirrorChanged, match="Disable"):
        propr_mirror.set_mirror_config(enabled=True, account=(paper.account, paper.attempt))
    propr_mirror.set_mirror_config(enabled=False)
    propr_mirror.set_mirror_config(enabled=True, account=(paper.account, paper.attempt))
    assert propr_mirror.get_state() == {} and not propr_mirror.get_halt_state()
    assert propr_mirror.mirror_roster()["S-PAPER"] > old_roster["S-PAPER"]
    assert propr_mirror.mirror_tick()["skipped"] == 1 and not paper.writes
    propr_mirror.set_mirror_config(enabled=False)
    propr_mirror.set_mirror_config(enabled=True, account=(paper.account, original))
    assert propr_mirror.get_state() == old_ledger
    assert propr_mirror.get_halt_state()["attempt_id"] == original


def test_replacing_an_unbound_legacy_key_needs_an_account_review(paper: PaperVenue) -> None:
    from forven.api import app

    _insert_strategy("S-PAPER", "paper")
    change_propr_key("old-credential")
    propr_mirror.set_mirror_config(enabled=True, strategy_ids=["S-PAPER"])
    _insert_trade("T-BEFORE-REVIEW", "S-PAPER")
    change_propr_key(paper.key)
    assert propr_mirror.mirror_tick()["errors"] == 1 and not paper.writes
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 30128))
    url = "/api/propr/mirror"
    snapshot = client.get(url).json()
    assert snapshot["account_review_required"] and not snapshot["account_id"]
    request = {"enabled": True, "revision": snapshot["revision"]}
    assert client.put(url, json=request).status_code == 409
    status = client.get("/api/propr/overview").json()["status"]
    request["review"] = {key: status[key] for key in ("account_id", "attempt_id", "credential_revision")}
    assert client.put(url, json=request).is_success
    assert not client.get(url).json()["account_review_required"]
    assert propr_mirror.mirror_tick()["skipped"] == 1 and not paper.writes
    change_propr_key(paper.key)
    assert not client.get(url).json()["account_review_required"]


def test_challenge_cannot_change_under_an_open_copy_even_if_mirror_disabled(paper: PaperVenue) -> None:
    _start_challenge(paper)
    assert propr_mirror.mirror_tick()["opened"] == 1
    original = propr_mirror.mirror_binding()
    change_propr_key(None)
    assert propr_mirror.mirror_tick()["errors"] == 1
    change_propr_key(paper.key)
    paper.attempt = "attempt:2"
    assert propr_mirror.mirror_tick()["errors"] == 1
    propr_mirror.set_mirror_config(enabled=False)
    with pytest.raises(propr_mirror.MirrorChanged, match="outstanding"):
        propr_mirror.set_mirror_config(enabled=True, account=(paper.account, paper.attempt))
    assert propr_mirror.mirror_binding() == original and not propr_mirror.mirror_enabled()
    assert propr_mirror.get_state()["T-PAPER"]["status"] == "open" and len(paper.writes) == 1


def test_same_side_position_outside_mirror_is_never_merged_into_a_new_copy(paper: PaperVenue) -> None:
    _start_challenge(paper)
    paper.positions = [{"accountId": paper.account, "asset": "BTC", "positionSide": "long", "quantity": "1.25"}]
    result = propr_mirror.mirror_tick()
    assert result["deferred"] == 1 and result["unmanaged"] == ["BTC:long"]
    assert "unmanaged position" in propr_mirror.get_state()["T-PAPER"]["reason"]
    assert not paper.writes
    paper.positions.clear()
    assert propr_mirror.mirror_tick()["opened"] == 1 and len(paper.writes) == 1


def test_do_not_add_to_a_netted_position_after_an_unexplained_size_change(paper: PaperVenue) -> None:
    _start_challenge(paper)
    assert propr_mirror.mirror_tick()["opened"] == 1
    paper.positions[0]["quantity"] = "1.25"
    reason = propr_mirror._netting_conflict(propr, propr_mirror.get_state(), "other", "BTC", "long")
    assert reason and "size mismatch" in reason
    paper.positions[0]["quantity"] = "0.05"
    assert propr_mirror._netting_conflict(propr, propr_mirror.get_state(), "other", "BTC", "long") is None


@pytest.mark.parametrize("issue", ["cancelled", "wrong_size", "missing"])
def test_missing_or_undersized_stop_holds_entries_but_never_duplicates_a_stop(
    paper: PaperVenue, issue: str,
) -> None:
    _start_challenge(paper)
    assert propr_mirror.mirror_tick()["opened"] == 1
    stop = paper.orders[1]
    assert stop["type"] == "stop_market"
    original = dict(stop)
    if issue == "wrong_size":
        stop["quantity"] = "0.01"
    elif issue == "missing":
        paper.orders.remove(stop)
    else:
        stop["status"] = "cancelled"
    _insert_trade("T-SECOND", "S-PAPER", asset="ETH")
    result = propr_mirror.mirror_tick()
    assert result["halted"] and result["deferred"] == 1
    assert propr_mirror.get_state()["T-PAPER"]["protection_warning"]
    assert len(paper.writes) == 1
    # An exact, healthy read clears the warning without another venue write.
    if issue == "missing":
        paper.orders.append(original)
    else:
        stop.update(original)
    propr_mirror.set_mirror_config(strategy_ids=[])
    propr_mirror.mirror_tick()
    assert "protection_warning" not in propr_mirror.get_state()["T-PAPER"]
    assert len(paper.writes) == 1


def test_reviewed_one_time_exit_keeps_the_disabled_mirror_off(paper: PaperVenue) -> None:
    from forven.api import app
    from forven.control_plane.credentials import propr_connection_info

    _start_challenge(paper)
    assert propr_mirror.mirror_tick()["opened"] == 1
    propr_mirror.set_mirror_config(enabled=False)
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET status = 'CLOSED' WHERE id = 'T-PAPER'")
    _insert_trade("T-FRESH", "S-PAPER")
    assert propr_mirror.mirror_tick() == {"skipped": "mirror disabled"}
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 30128))
    url = "/api/propr/mirror"
    config = client.get(url).json()
    assert config["has_outstanding"] and not config["enabled"]
    request = {"exits_only": True, "revision": config["revision"]}
    assert client.post(url + "/tick", json=request).status_code == 409
    assert len(paper.writes) == 1
    request["review"] = {"account_id": paper.account, "attempt_id": paper.attempt,
                         "credential_revision": propr_connection_info()["credential_revision"]}
    result = client.post(url + "/tick", json=request)
    assert result.is_success and result.json()["result"]["closed"] == 1
    config = client.get(url).json()
    assert not config["has_outstanding"] and not config["enabled"] and not paper.positions
    assert "T-FRESH" not in config["state"] and len(paper.orders) == 4


@pytest.mark.parametrize("action", ["close", "cancel"])
def test_manual_action_rechecks_the_exact_reviewed_row_and_rejects_replay(
    paper: PaperVenue, action: str,
) -> None:
    from forven.api import app

    _start_challenge(paper)
    assert propr_mirror.mirror_tick()["opened"] == 1
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 30128))
    view = client.get("/api/propr/overview").json()
    review = {key: view["status"][key] for key in ("account_id", "attempt_id", "credential_revision")}
    if action == "close":
        position = view["positions"][0]
        url = "/api/propr/positions/close"
        body = {"asset": position["asset"], "quantity": float(position["quantity"]),
                "position_side": position["positionSide"], "confirm": True,
                "review": {**review, "snapshot": position["review_snapshot"]}}
        original = paper.positions[0]
        field, replacement = "quantity", "0.02"
    else:
        stop = next(row for row in view["orders"] if row["type"] == "stop_market")
        url = f"/api/propr/orders/{stop['orderId']}/cancel"
        body = {**review, "snapshot": stop["review_snapshot"]}
        original = paper.orders[1]
        field, replacement = "triggerPrice", "47100"
    previous = original[field]
    original[field] = replacement
    assert client.post(url, json=body).status_code == 409 and len(paper.writes) == 1
    original[field] = previous
    receipt = client.post(url, json=body)
    assert receipt.is_success and receipt.json()["ok"], receipt.text
    assert client.post(url, json=body).status_code == 409 and len(paper.writes) == 2
    if action == "close":
        assert not paper.positions and receipt.json()["result"]["filled_size"] == 0.05
        for _ in range(propr_mirror._VENUE_MISSING_TICKS):
            propr_mirror.mirror_tick()
        assert propr_mirror.get_state()["T-PAPER"]["status"] == "venue_missing"
        assert [o["status"] for o in paper.orders] == ["filled", "cancelled", "cancelled", "filled"]
    else:
        assert original["status"] == "cancelled" and receipt.json()["result"]["cancelled"]
        assert propr_mirror.mirror_tick()["halted"]
        assert propr_mirror.get_state()["T-PAPER"]["protection_warning"] and len(paper.writes) == 2


def test_scheduler_never_loses_errors_to_skipped_trades_or_partial_success() -> None:
    assert scheduler_result({"skipped": "empty roster"}) == ("ok", None)
    status, detail = scheduler_result({"opened": 1, "skipped": 2, "errors": 1})
    assert status == "error" and "1 opened" in detail and "2 skipped" in detail


@pytest.mark.asyncio
async def test_scheduled_paper_run_has_a_heartbeat_and_an_independent_result(
    paper: PaperVenue, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import scheduler
    from forven.control_plane.propr_desk import mirror_payload
    from forven.system_pause import MODE_MANUAL, MODE_SEMI_AUTO, set_system_mode

    _start_challenge(paper)
    scheduler.seed_forven_jobs()
    job_id = "forven-propr-mirror"
    with db.get_db() as conn:
        conn.execute("UPDATE scheduler_jobs SET next_run_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (job_id,))
    read_jobs = scheduler.get_enabled_jobs
    monkeypatch.setattr(scheduler, "get_enabled_jobs", lambda: [job for job in read_jobs() if job["id"] == job_id])
    monkeypatch.setattr(scheduler, "_SCHEDULER_BACKGROUND_TASKS", set())
    monkeypatch.setattr(scheduler, "_SCHEDULER_BACKGROUND_JOB_IDS", set())
    set_system_mode(MODE_MANUAL)
    await scheduler.tick()
    paused = mirror_payload()
    assert paused["schedule"]["autonomy_paused"] and paused["schedule"]["last_status"] == "paused"
    assert not paused["last_run"] and not paper.writes

    # Changing system mode here affects only this test's disposable database.
    set_system_mode(MODE_SEMI_AUTO)
    with db.get_db() as conn:
        conn.execute("UPDATE scheduler_jobs SET next_run_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (job_id,))
    await scheduler.tick()
    await asyncio.gather(*scheduler._SCHEDULER_BACKGROUND_TASKS)
    result = mirror_payload()
    job = result["schedule"]
    assert job["enabled"] and not job["autonomy_paused"] and job["last_progress_at"] and job["last_status"] == "ok"
    assert not job["running_since"] and job["next_run_at"] > job["last_run_at"]
    assert result["last_run"]["counts"]["opened"] == 1 and len(paper.writes) == 1
    await scheduler.tick()
    assert len(paper.writes) == 1
