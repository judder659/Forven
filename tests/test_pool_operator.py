"""Protected pool projections and isolated sandbox commands."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from forven.db import get_db, kv_set
from forven.portfolio import pool_operator as op
from forven.portfolio.examples import T
from forven.portfolio.pool_example import example
from forven.portfolio.pool_paper import PaperPolicy
from tests.test_portfolio_api import client as client

API = "/api/portfolio/pool"


def snapshot(client: TestClient) -> dict:
    r = client.get(API + "/snapshot")
    assert r.status_code == 200, r.text
    return r.json()


def preview(
    client: TestClient,
    scope: str,
    *,
    equity: str = "250",
    fraction: str = ".104",
    **other: object,
) -> tuple[dict, dict]:
    body = {
        "scope_id": scope,
        "scenario": {"equity": equity, "fraction": fraction},
        **other,
    }
    r = client.post(API + "/preview", json=body)
    assert r.status_code == 200, r.text
    return body, r.json()


def command(body: dict, result: dict, action: str, identifier: str) -> dict:
    return {
        "request_id": identifier,
        "expected_revision": result["revision"],
        "preview_digest": result["digest"],
        "preview_ms": result["effective_ms"],
        "draft": body,
        "action": action,
        "confirm": "SIMULATION_ONLY",
    }


def test_pure_preview_scope_and_exact_threshold(client: TestClient) -> None:
    with get_db() as conn:
        before = list(conn.iterdump())
    state = snapshot(client)
    scope = state["scope_id"]
    assert state["allocation"] == "slots" and state["week"]["signals"] is None
    assert not state["activation_allowed"] and not state["evidence"]["current"]
    assert client.get(API + "/snapshot?scope_id=other").status_code == 409
    assert client.get(API + "/decisions/removed/a?scope_id=" + scope).status_code == 404
    assert client.get(API + "/decisions/b/a?scope_id=other").status_code == 409
    assert (
        client.get(API + "/snapshot", headers={"X-Operator-Key": "invalid"}).status_code
        == 401
    )
    for endpoint in ("/preview", "/evaluate", "/sandbox/commands"):
        assert (
            client.post(
                API + endpoint, json={}, headers={"X-Operator-Key": "wrong"}
            ).status_code
            == 401
        )
    _, small = preview(client, scope, equity="20", fraction=".20")
    a = small["after"]
    assert (
        a["unrounded_notional"] == "3.6"
        and a["decision"]["fit"]["normal"]["notional"] == "3"
    )
    assert not a["exception_possible"] and not a["trial_equity"]
    _, snapshot250 = preview(client, scope)
    a = snapshot250["after"]
    assert (
        a["trial_equity"] == "1025.65" and a["basis_after_ten"] == a["basis"] == "125"
    )
    assert (
        a["exception_possible"] and a["decision"]["fit"]["normal"]["notional"] == "13"
    )
    for point, status in [("1025.64", "normal_only"), ("1025.65", "trial")]:
        _, p = preview(client, scope, equity=point)
        assert p["after"]["decision"]["fit"]["status"] == status
    b, s = example()
    response = client.post(
        API + "/evaluate",
        json={
            "batch": b.model_dump(mode="json"),
            "settings": s.model_dump(mode="json"),
        },
    )
    assert (
        response.status_code == 200
        and response.json()["decisions"][0]["status"] == "accepted"
    )
    with get_db() as conn:
        assert before == list(conn.iterdump())


def test_commands_expire_are_idempotent_and_do_not_create_orders(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(op, "now_ms", lambda: T)
    scope = snapshot(client)["scope_id"]
    body, p = preview(client, scope)
    example = command(body, p, "normal_example", "optin")
    send = lambda b: client.post(API + "/sandbox/commands", json=b)
    assert send(dict(example, confirm="LIVE")).status_code == 422
    monkeypatch.setattr(op, "now_ms", lambda: T + 120_000)
    assert send(example).status_code == 409
    monkeypatch.setattr(op, "now_ms", lambda: T + 60_000)
    response = send(example)
    assert response.status_code == 200, response.text
    assert response.json()["normal_example"]["notional"] == "13"
    assert send(example).json() == response.json()
    assert send(dict(example, action="publish")).status_code == 409
    assert send(command(body, p, "publish", "expired")).status_code == 409
    body, p = preview(client, scope, equity="20")
    assert send(command(body, p, "normal_example", "wrong")).status_code == 409
    policy = PaperPolicy.preset("faster").model_dump(mode="json")
    body, p = preview(client, scope, policy=policy)
    assert send(command(body, p, "publish", "publish")).json()["version"] == 2
    state = snapshot(client)
    assert state["policy"]["slow"]["days"] == 7
    body, p = preview(
        client,
        scope,
        policy=state["rollback"]["policy"],
        limits=state["rollback"]["limits"],
    )
    assert send(command(body, p, "rollback", "rollback")).json()["version"] == 3
    assert snapshot(client)["policy"]["slow"]["days"] == 14
    with get_db() as conn:
        for table in (
            "pool_owners",
            "pool_orders",
            "pool_legs",
            "pool_reviews",
            "pool_lifecycle",
            "trades",
        ):
            assert not conn.execute(f"SELECT * FROM {table}").fetchall()
    kv_set(
        "daemon_state",
        {"exchange_account": {"network": "mainnet", "account_scope": "changed"}},
    )
    assert send(example).status_code == 409


def test_offline_route_never_issues_live_authority(client: TestClient) -> None:
    payload = client.get(API + "/replay-example").json()
    assert (
        payload["provenance"] == "synthetic"
        and payload["standards"]["primary"] == "pool"
    )
    assert payload["frames"][0]["batch"]["snapshot"]["scope"]["network"] == "simulation"


def test_immutable_signal_pages_and_denominators(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forven.portfolio import ledger

    monkeypatch.setattr(op, "now_ms", lambda: T)
    active = snapshot(client)
    scope = active["scope_id"]

    def add(
        n: int, signal: str, outcome: str, reason: str | None = None, rev: str = "V1"
    ) -> None:
        row = {
            "decision_id": f"D{n}",
            "intent_id": signal,
            "strategy_id": "S1" if signal == "a" else "S2",
            "asset": "BTC",
            "side": "long",
            "stage": "probation",
            "family": "breakout",
            "outcome": outcome,
            "reasons": [reason] if reason else [],
            "timeframe": "4h",
            "result_revision": rev,
        }
        with get_db() as c:
            c.execute("BEGIN IMMEDIATE")
            ledger.write_batch(
                c,
                ledger.prepare_batch(
                    batch_id=f"B{n}",
                    snapshot_id="S",
                    scope=scope,
                    mode="observe",
                    run_id="scanner",
                    revision=None,
                    as_of_ms=T - 100 + n,
                    complete=True,
                    expected=1,
                    received=1,
                    inputs={},
                    summary={},
                    decisions=[row],
                ),
            )

    add(1, "a", "filled")
    add(2, "a", "skipped", "margin")
    add(3, "a", "skipped", "margin", "V2")
    add(4, "b", "held", "minimum_exit")
    week = snapshot(client)["week"]
    assert week["signals"] == 3 and week["repeated"] == 1
    assert week["fill_rate"] is None and week["observed_fill_rate"].startswith("0.333")
    assert week["groups"] == {"filled": 1, "capacity": 1, "order_size": 1}
    params = {"scope_id": scope, "to_ms": T, "version": week["version"], "limit": 2}

    def request(**changes: object) -> dict:
        result = client.get(API + "/signals", params={**params, **changes})
        assert result.status_code == 200, result.text
        return result.json()

    a = request()
    b = request(offset=2)
    assert a["total"] == b["total"] == 3 and [
        i["id"] for i in a["rows"] + b["rows"]
    ] == ["D4", "D3", "D1"]
    assert b["rows"][0]["polls"] == 2 and request(group="filled")["rows"] == b["rows"]
    assert (
        request(search="s1")["total"] == 2
        and request(search="V2")["rows"][0]["id"] == "D3"
    )
    assert request(search="non-matching")["total"] == 0
    for changes, code in [
        ({"offset": -1}, 422),
        ({"scope_id": "other"}, 409),
        ({"version": "stale"}, 409),
        ({"limit": 101}, 422),
        ({"to_ms": T + 100}, 422),
        ({"group": "private"}, 422),
    ]:
        assert (
            client.get(API + "/signals", params={**params, **changes}).status_code
            == code
        )
    add(5, "c", "pending")
    assert client.get(API + "/signals", params=params).status_code == 409
    assert snapshot(client)["week"]["observed_fill_rate"] is None


def test_sixty_candidates_use_the_same_funding_calculation(client: TestClient) -> None:
    scope = snapshot(client)["scope_id"]
    for equity, fraction, counts in [
        ("1000", ".2", [4, 4, 2, 2]),
        ("20", ".2", [0, 0, 0, 0]),
        ("250", ".104", [0, 0, 1, 1]),
    ]:
        _, res = preview(client, scope, equity=equity, fraction=fraction)
        rows = res["competition"]
        assert [d["admitted"] for d in rows] == counts
        assert [d["markets"] for d in rows] == [60, 1, 60, 1]
        assert all(d["signals"] == 60 for d in rows)
        if counts[0]:
            assert (
                rows[0]["tier"] == res["after"]["decision"]["fit"]["selected"]["tier"]
            )
            assert (
                rows[2]["notional"]
                == res["after"]["decision"]["fit"]["normal"]["notional"]
            )
        assert not res["activation_allowed"]


def test_status_requires_operator_and_has_no_mutation_route(client: TestClient) -> None:
    status = client.get(API + "/status")
    assert status.status_code == 200 and status.json()["reason"] == "pilot_off"
    assert status.headers["cache-control"] == "no-store, private"
    assert client.get(
        API + "/status", headers={"X-Operator-Key": "invalid"}
    ).status_code in (401, 403)
    assert client.post(API + "/status", json={"action": "resume"}).status_code == 405
    assert not client.get(API + "/status?allocation=pool").json()["verified"]
