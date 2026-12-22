"""Only recorded costs on matched orders can justify a larger live allocation."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from forven import db, probation
from forven import probation_costs as costs
from forven.api_security import require_operator_access
from forven.routers.probation import router
from tests.test_probation_review_history import _REVIEW, _close
from tests.test_probation_review_history import reviewed as reviewed


def _record(sid: str) -> dict:
    return probation.live_record(sid, probation.get_record(sid))


@pytest.fixture
def netted(reviewed: tuple[str, str], monkeypatch: pytest.MonkeyPatch) -> tuple[str, list[dict], list[dict]]:
    sid = reviewed[0]
    _close(sid, "new-report", 1, 0.94)
    start = (_REVIEW + timedelta(hours=3)).replace(minute=5, second=4)
    end = start + timedelta(minutes=70)
    with db.get_db() as c:
        sd = json.loads(c.execute("SELECT signal_data FROM trades WHERE id='1'").fetchone()[0])
        sd.update(netting=True, netting_account="a", netting_close_account="a", netting_close_mode="reduce",
                  entry_exchange_order_id="10", exit_exchange_order_id="12")
        sd.pop("funding_complete")
        sd.pop("funding_usd")
        c.execute("UPDATE trades SET signal_data=?,opened_at=?,closed_at=? WHERE id='1'",
                  (json.dumps(sd), start.isoformat(), end.isoformat()))
    fills = [{"coin": "ETH", "oid": oid, "tid": oid + 200, "side": side, "time": int(t.timestamp()*1000),
              "sz": "1", "px": px, "fee": "0.04", "feeToken": "USDC"}
             for oid, side, t, px in [(10, "B", start, "100"), (12, "A", end, "101")]]
    hourly = end.replace(minute=0, second=0, microsecond=0)
    funding = [{"time": int(hourly.timestamp()*1000) + 20,
                "delta": {"type": "funding", "coin": "ETH", "szi": "1", "usdc": "-0.20", "fundingRate": "0.002"}}]
    monkeypatch.setattr(costs, "_account", lambda: (True, "a"))
    monkeypatch.setattr(costs, "_read_account", lambda *a: (fills, funding))
    monkeypatch.setattr(probation, "blocks_new_entries", lambda sid: None)
    return sid, fills, funding


def test_flat_hour_receipt_depends_on_the_offsetting_peer(netted: tuple[str, list, list]) -> None:
    sid, fills, funding = netted
    funding.clear()
    fills[0]["startPosition"], fills[1]["startPosition"] = "-1", "0"
    with db.get_db() as conn:
        conn.execute("""INSERT INTO trades(id,strategy,strategy_id,execution_type,asset,opened_at,status,
                        direction,size,fill_entry_price,signal_data)
                        SELECT 'hedge','other','other','live',asset,datetime(opened_at,'-1 hour'),'OPEN','short',1,100,?
                        FROM trades WHERE id='1'""",
                     (json.dumps({"netting": True, "netting_account": "a", "entry_exchange_order_id": "11"}),))
    result = costs.review(sid, _record(sid)["evidence_version"])
    assert result["cost_review"] == {"verified": 1, "held": []}
    assert result["live"]["live_net_usd"] == pytest.approx(0.92)
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET size=2 WHERE id='hedge'")
    assert _record(sid)["cost_reviews_pending"] == 1


def test_net_costs_are_separate_and_bound_to_the_book(netted: tuple[str, list, list]) -> None:
    sid, _, _ = netted
    before = _record(sid)
    assert before["cost_reviews_pending"] == before["unresolved_trades"] == 1
    assert before["live_trades"] == 0 and before["live_net_usd"] is None
    with db.get_db() as c:
        raw = tuple(c.execute("SELECT * FROM trades").fetchone())
        stage = tuple(c.execute("SELECT * FROM strategy_probation").fetchone())
    result = costs.review(sid, before["evidence_version"])
    assert result["cost_review"] == {"verified": 1, "held": []}
    after = result["live"]
    assert after["live_trades"] == after["cost_reviews_verified"] == 1
    assert after["unresolved_trades"] == after["cost_reviews_pending"] == 0
    assert after["live_net_usd"] == pytest.approx(0.72)
    assert after["live_return_pct"] == pytest.approx(1.44)
    assert after["evidence_version"] != before["evidence_version"]
    with pytest.raises(probation.ProbationError):
        costs.review(sid, before["evidence_version"])
    with db.get_db() as c:
        assert tuple(c.execute("SELECT * FROM trades").fetchone()) == raw
        assert tuple(c.execute("SELECT * FROM strategy_probation").fetchone()) == stage
        c.execute("""INSERT INTO trades(id,strategy,strategy_id,execution_type,asset,opened_at,status,direction)
                     SELECT 'second','other','other','live',asset,opened_at,'OPEN','long' FROM trades WHERE id='1'""")
    assert _record(sid)["unresolved_trades"] == 1


@pytest.mark.parametrize("change", ["size=2", "direction='short'", "fill_entry_price=99",
                                    "signal_data=json_set(signal_data,'$.entry_exchange_order_id','20')",
                                    "signal_data=json_set(signal_data,'$.partial_close',1)"])
def test_open_peer_marks_preserve_receipt_but_fills_invalidate_it(
    netted: tuple[str, list, list], change: str,
) -> None:
    sid, fills, funding = netted
    with db.get_db() as conn:
        conn.execute("""INSERT INTO trades(id,strategy,strategy_id,execution_type,asset,opened_at,status,
                        direction,size,fill_entry_price,signal_data)
                        SELECT 'peer','other','other','live',asset,opened_at,'OPEN','long',1,100,?
                        FROM trades WHERE id='1'""",
                     (json.dumps({"netting": True, "netting_account": "a", "entry_exchange_order_id": "11"}),))
    fills.append({**fills[0], "oid": 11, "tid": 211})
    funding[0]["delta"].update(szi="2", usdc="-0.40")
    result = costs.review(sid, _record(sid)["evidence_version"])["live"]
    assert result["live_net_usd"] == pytest.approx(0.72)
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=json_set(signal_data,'$.trailing_stop',95) WHERE id='peer'")
    assert _record(sid)["evidence_version"] == result["evidence_version"]
    assert _record(sid)["cost_reviews_verified"] == 1
    with db.get_db() as conn:
        conn.execute(f"UPDATE trades SET {change} WHERE id='peer'")
    assert _record(sid)["unresolved_trades"] == 1
    assert _record(sid)["cost_reviews_verified"] == 0


@pytest.mark.parametrize("fault", ["receipt", "wallet", "fill", "unreconciled"])
def test_stale_costs_cannot_clear_an_increase(
    netted: tuple[str, list, list], monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    sid, _, _ = netted
    checked = costs.review(sid, _record(sid)["evidence_version"])["live"]
    assert checked["live_trades"] == 1
    if fault == "wallet":
        monkeypatch.setattr(costs, "_account", lambda: (False, "another"))
    elif fault == "receipt":
        saved = db.kv_get(costs._KEY + sid)
        saved["1"]["costs"]["net_usd"] = 999
        db.kv_set(costs._KEY + sid, saved)
    else:
        with db.get_db() as c:
            if fault == "fill":
                c.execute("UPDATE trades SET fill_exit_price=888")
            else:
                c.execute("UPDATE trades SET signal_data=json_set(signal_data,'$.partial_close',1)")
    after = _record(sid)
    assert after["evidence_version"] != checked["evidence_version"]
    assert not after["live_trades"] and after["unresolved_trades"] == 1
    with pytest.raises(probation.ProbationError):
        probation._save(sid, expected=probation.get_record(sid), evidence_version=checked["evidence_version"],
                        size_pct=50, action="review", actor="api", reason="Test")


@pytest.mark.parametrize("fault", ["fees", "funding", "missing_id", "estimated", "simulated"])
def test_review_never_imputes_missing_costs(netted: tuple[str, list, list], fault: str) -> None:
    sid, fills, funding = netted
    if fault == "fees":
        fills[0].pop("fee")
    elif fault == "funding":
        funding.clear()
    else:
        key = {"missing_id": "exit_exchange_order_id", "estimated": "netting_fill_price_estimated",
               "simulated": "netting_unbacked_close"}[fault]
        with db.get_db() as c:
            c.execute("UPDATE trades SET signal_data=json_set(signal_data,?,?)",
                      ("$." + key, None if fault == "missing_id" else 1))
    record = _record(sid)
    if fault in ("fees", "funding"):
        result = costs.review(sid, record["evidence_version"])
        assert result["cost_review"]["held"] and not result["cost_review"]["verified"]
    else:
        assert not record["cost_reviews_pending"]
    assert _record(sid)["unresolved_trades"] == 1
    assert not db.kv_get(costs._KEY + sid)


@pytest.mark.parametrize("change", ["fee", "state", "account", "network"])
def test_external_call_is_outside_writer_and_result_is_rechecked(
    netted: tuple[str, list, list], monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    sid, fills, funding = netted

    def race(*args: Any) -> tuple[list, list]:
        with db.get_db_immediate(timeout_seconds=0.1) as conn:
            if change == "fee":
                conn.execute("UPDATE trades SET fees_pct=0.3")
            elif change == "state":
                conn.execute("UPDATE strategy_probation SET state='demoting'")
            elif change == "account":
                monkeypatch.setattr(costs, "_account", lambda: (True, "changed"))
            else:
                raise RuntimeError("sensitive")
        return fills, funding

    monkeypatch.setattr(costs, "_read_account", race)
    with pytest.raises(probation.ProbationError) as error:
        costs.review(sid, _record(sid)["evidence_version"])
    assert "sensitive" not in str(error.value)
    assert not db.kv_get(costs._KEY + sid)


def test_negative_verified_funding_drives_loss_monitor(netted: tuple[str, list, list]) -> None:
    sid, _, funding = netted
    funding[0]["delta"]["usdc"] = "-1.20"
    record = costs.review(sid, _record(sid)["evidence_version"])["live"]
    assert record["live_net_usd"] == pytest.approx(-0.28)
    assert record["live_drawdown_pct"] > 0 and probation._live_profit_block(record)


def test_operator_only_and_stale_request_never_queries_history(
    netted: tuple[str, list, list], monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid, _, _ = netted
    monkeypatch.setattr(costs, "_read_account", lambda *a: pytest.fail("stale history request"))
    app = FastAPI()
    app.include_router(router)
    path = f"/api/probation/strategies/{sid}/reconcile-costs"

    def reject() -> None:
        raise HTTPException(status_code=403)

    with TestClient(app) as client:
        app.dependency_overrides[require_operator_access] = reject
        assert client.post(path, json={"evidence_version": "old"}).status_code == 403
        app.dependency_overrides[require_operator_access] = lambda: None
        assert client.post(path, json={}).status_code == 422
        assert client.post(path, json={"evidence_version": "old"}).status_code == 400


@pytest.mark.parametrize("missing", ["fees_pct", "funding_usd", "net_pnl_pct", "fill_exit_price",
                                     "fill_entry_price", "inconsistent", "partial_close"])
def test_current_direct_trades_need_measured_costs(
    reviewed: tuple[str, str], missing: str,
) -> None:
    sid = reviewed[0]
    _close(sid, "new-report", 2, -2.0)
    assert _record(sid)["live_trades"] == 1
    with db.get_db() as conn:
        if missing == "funding_usd":
            conn.execute("UPDATE trades SET signal_data=json_remove(signal_data,'$.funding_usd')")
        elif missing == "inconsistent":
            conn.execute("UPDATE trades SET net_pnl_pct=0.93")
        elif missing == "partial_close":
            conn.execute("UPDATE trades SET signal_data=json_set(signal_data,'$.partial_close',1)")
        else:
            conn.execute(f"UPDATE trades SET {missing}=NULL")
    after = _record(sid)
    assert not after["live_trades"] and after["unresolved_trades"] == 1
    if missing != "inconsistent":
        assert after["live_drawdown_pct"] > 0


def test_missing_cost_coverage_cannot_earn_probation(forven_db: Path) -> None:
    from tests.test_paper_cohort import _START, _admit
    from tests.test_paper_cohort import _close as paper_close

    with db.get_db() as conn:
        _admit(conn, "S1")
        paper_close(conn, "S1", 1, 0.3)
        paper_close(conn, "S1", 2, None)
        paper_close(conn, "S1", 3, 0.2)
        conn.execute("UPDATE trades SET signal_data=json_remove(signal_data,'$.funding_complete') WHERE id='S1-3-'")
        rows = probation._paper_rows(conn, "S1", "ETH")
    contract = {"engine_version": 14, "result_id": "confirmed-S1", "trade_mode": "long_only", "timeframe": "1h"}
    sample = probation._paper_sample(rows, _START.isoformat(), contract)
    assert sample["unresolved"] == 2 and sample["confirmation"]["matched"] == 1
    assert sample["return_pct"] is None


def test_close_metadata_uses_only_an_unambiguous_filled_order() -> None:
    from forven.execution_results import netted_close_metadata

    nested = {"response": {"data": {"statuses": [{"filled": {"oid": 92}}]}},
              "netting_close_mode": "reduce", "netting_fill_price_estimated": True}
    result = netted_close_metadata(nested, "a")
    assert result == {"netting_close_account": "a", "exit_exchange_order_id": "92",
                      "netting_fill_price_estimated": True, "netting_close_mode": "reduce"}
    assert netted_close_metadata({**nested, "exit_order_id": 93}, "a")["netting_ambiguous_order"]
    nested["response"]["data"]["statuses"] = [{"resting": {"oid": 92}}]
    assert "exit_exchange_order_id" not in netted_close_metadata(nested, "a")


def test_only_the_configured_account_is_read_and_pagination_is_disjoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.exchange import hyperliquid as hl

    account = hashlib.sha256(b"True:address").hexdigest()
    calls: list[dict] = []
    info = hl._HyperliquidDirectInfoClient(hl.constants.TESTNET_API_URL)

    def read(body: dict) -> list[dict]:
        calls.append(body)
        assert body["user"] == "Address"
        return []

    monkeypatch.setattr(info, "_post", read)
    monkeypatch.setattr(hl, "_get_account_info_client", lambda **kw: (info, "Address"))
    first, last = _REVIEW, _REVIEW + timedelta(hours=2)
    assert costs._read_account(True, account, first, last) == ([], [])
    assert [c["type"] for c in calls] == ["userFillsByTime", "userFunding"]
    assert calls[0]["startTime"] == int(first.timestamp() * 1000) - 120000
    assert calls[1]["endTime"] == int(last.timestamp() * 1000) + 120000
    with pytest.raises(ValueError):
        costs._read_account(False, hashlib.sha256(b"False:address").hexdigest(), first, last)
    with pytest.raises(ValueError):
        costs._read_account(True, "wrong", first, last)
    assert len(calls) == 2
    pages = costs._history(lambda a, b: [{"t": t} for t in range(a, b+1)], 5, 12, 3)
    assert sorted(p["t"] for p in pages) == list(range(5, 13))
    with pytest.raises(ValueError):
        costs._history(lambda a, b: [{}] * 3, 1, 1, 3)


def test_scanner_persists_shared_fill_identity_and_estimate(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import live_netting, scanner

    with db.get_db() as c:
        c.execute("""INSERT INTO trades(id,asset,strategy,strategy_id,direction,size,entry_price,status,execution_type,
                     signal_data) VALUES ('t','ETH','S1','S1','long',1,100,'OPEN','live',
                     '{"netting":true,"netting_account":"a","entry_exchange_order_id":"11"}')""")
    monkeypatch.setattr(scanner, "_resolve_trade_vault_address", lambda *a, **kw: None)
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: True)
    monkeypatch.setattr(live_netting, "active_for", lambda _: True)
    monkeypatch.setattr(live_netting, "_stop_account", lambda _: "a")
    reply = {"response": {"data": {"statuses": [{"filled": {"oid": 12}}]}},
             "status": "ok", "exit_price": 110.0, "filled_size": 1, "requested_size": 1,
             "netting_fill_price_estimated": True, "netting_close_mode": "through_zero"}
    monkeypatch.setattr(live_netting, "close_position", lambda *a, **kw: reply)
    result = scanner._execute_direct("close", "t", "S1", "ETH", "long", 1, 110.0)
    assert result["_close_reconcile_state"] == "confirmed"
    with db.get_db() as c:
        sd = json.loads(c.execute("SELECT signal_data FROM trades WHERE id='t'").fetchone()[0])
    assert sd["entry_exchange_order_id"] == "11" and sd["exit_exchange_order_id"] == "12"
    assert sd["netting_close_account"] == "a" and sd["netting_fill_price_estimated"]
    assert "close_funding_usd" not in sd


def test_same_coin_trade_closes_after_review_without_reusing_old_evidence(
    netted: tuple[str, list, list],
) -> None:
    sid, fills, funding = netted
    opened = datetime.fromtimestamp(fills[0]["time"]/1000, _REVIEW.tzinfo)
    with db.get_db() as c:
        c.execute("""INSERT INTO trades(id,strategy,strategy_id,execution_type,asset,opened_at,status,direction,
                     signal_data,fill_entry_price,entry_price,size) VALUES
                     ('peer','S2','S2','live','ETH',?,'OPEN','long',?,100,100,1)""",
                  ((opened + timedelta(seconds=1)).isoformat(), json.dumps({
                      "netting": True, "netting_account": "a", "entry_exchange_order_id": "44"})))
    fills.append({**fills[0], "time": fills[0]["time"] + 1000, "oid": 44, "tid": 400})
    funding[0]["delta"]["szi"] = "2"
    result = costs.review(sid, _record(sid)["evidence_version"])["live"]
    assert result["live_net_usd"] == pytest.approx(0.82)
    with db.get_db() as c:
        c.execute("UPDATE trades SET size=2 WHERE id='peer'")
    assert _record(sid)["unresolved_trades"] == 1


@pytest.mark.parametrize("prior_engine, expected", [(10, 0), (14, 1)])
def test_cost_queue_obeys_approval_at_entry(
    reviewed: tuple[str, str], monkeypatch: pytest.MonkeyPatch, prior_engine: int, expected: int,
) -> None:
    sid, old = reviewed
    monkeypatch.setattr(costs, "_account", lambda: (True, "a"))
    _close(sid, old, -1, -1, end=1)
    with db.get_db() as conn:
        conn.execute("""UPDATE strategy_events SET details_json=json_set(details_json,
                      '$.execution_validation.contract.engine_version', ?) WHERE reason='First report'""",
                     (prior_engine,))
        conn.execute("""UPDATE trades SET signal_data=json_set(signal_data, '$.netting',json('true'),
                        '$.netting_account','a','$.netting_close_account','a','$.netting_close_mode','reduce',
                        '$.entry_exchange_order_id','41','$.exit_exchange_order_id','42') WHERE id='-1'""")
    record = _record(sid)
    assert record["cost_reviews_pending"] == record["unresolved_trades"] == expected
    assert record["prior_live_trades"] == 1 - expected
    assert record["live_trades"] == record["cost_reviews_verified"] == 0
    assert record["live_drawdown_pct"] > 0
    if not expected:
        monkeypatch.setattr(costs, "_read_account", lambda *a: pytest.fail("no modern cost review due"))
        with db.get_db() as conn:
            for suffix, ids in (("old", ["-1"]), ("mixed", ["-1", "other"])):
                conn.execute("""INSERT INTO notifications(event_type,title,dedupe_key,metadata)
                                VALUES ('probation_cost_held','Held',?,?)""",
                             (f"probation_cost_held:{sid}:{suffix}", json.dumps({"strategy_id": sid, "trade_ids": ids})))
        assert costs.review_all_pending(notify=lambda *a: None)["checked_strategies"] == 0
        assert not db.kv_get(costs._KEY + sid)
        with db.get_db() as conn:
            states = [r[0] for r in conn.execute("SELECT status FROM notifications WHERE title='Held' ORDER BY id")]
            assert states == ["acknowledged", "new"]
            conn.execute("UPDATE trades SET signal_data=json_set(signal_data,'$.validation_result_id','unknown')")
        assert _record(sid)["cost_reviews_pending"] == 1


@pytest.mark.parametrize("carried", [False, True])
def test_peer_history_includes_exposure_proof_and_public_clock_is_network_bound(
    monkeypatch: pytest.MonkeyPatch, carried: bool,
) -> None:
    from forven.exchange import hyperliquid as hl

    trade = {"asset": "ETH", "opened_at": _REVIEW.isoformat(), "closed_at": (_REVIEW + timedelta(hours=1)).isoformat()}
    earlier = _REVIEW - timedelta(hours=10)
    peer_sd = {"netting_close_account": "a"}
    if carried:
        peer_sd.update(netting_account="a", netting_close_mode="carried")
    peer = {**trade, "opened_at": earlier.isoformat(), "signal_data": peer_sd}
    assert costs._history_start([trade], {"ETH": [peer]}, "a") == earlier
    info = hl._HyperliquidDirectInfoClient(hl.constants.TESTNET_API_URL)
    calls = []
    monkeypatch.setattr(hl, "_get_public_info_client", lambda **kw: info)
    monkeypatch.setattr(info, "_post", lambda body: calls.append(body) or [])
    assert costs._market_funding(True, trade) == []
    assert calls[0]["type"] == "fundingHistory" and calls[0]["coin"] == "ETH" and "user" not in calls[0]
    with pytest.raises(ValueError, match="Network changed"):
        costs._market_funding(False, trade)
    assert len(calls) == 1
