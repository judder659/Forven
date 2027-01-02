"""Exercise the operator API without starting Forven's workers."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from forven import scanner
from forven.db import get_db, get_db_best_effort, get_db_immediate, kv_set
from forven.portfolio import ledger, observation, read_model
from forven.routers.portfolio import router
from tests.portfolio_fixtures import T, account, batch
from tests.test_portfolio_observation import state

API = "/api/portfolio"


@pytest.fixture
def client(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(router)
    monkeypatch.setenv("FORVEN_API_KEY", "local-test")
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "operator-test")
    with TestClient(
        app, headers={"X-API-Key": "local-test", "X-Operator-Key": "operator-test"}
    ) as http:
        yield http


def test_partial_upgrade_hides_capacity_until_the_order_evidence_exists(client: TestClient) -> None:
    with get_db() as conn:
        conn.execute("DROP VIEW scanner_execution_results")
    response = client.get(API + "/snapshot")
    assert response.status_code == 200
    assert response.json()["runtime"]["scanner_receipts"] is False
    with get_db() as conn:
        conn.execute("DROP TABLE portfolio_strict_intents")
    response = client.get(API + "/snapshot")
    assert response.status_code == 503
    assert response.json() == {"detail": "portfolio_schema_incomplete"}


def test_operator_guard_and_unavailable_first_run(client: TestClient) -> None:
    for url in ("/snapshot", "/decisions", "/decisions/x", "/performance"):
        assert (
            client.get(API + url, headers={"X-Operator-Key": "no"}).status_code == 401
        )
    assert (
        client.post(API + "/previews", headers={"X-API-Key": "no"}, json={}).status_code
        == 401
    )
    initial = client.get(API + "/snapshot")
    assert initial.status_code == 200
    result = initial.json()
    assert result["available"] is False and not result["managed"]
    assert result["latest"] is None and result["budget"]["remaining_usd"] is None
    assert client.get(API + "/decisions").json()["total"] == 0
    assert client.get(API + "/decisions/missing").status_code == 404
    assert client.get(API + "/decisions?limit=101").status_code == 422
    assert client.get(API + "/performance").json()["verified_usd"] is None
    assert not any("activat" in path for path in client.app.openapi()["paths"])


def test_live_decision_and_incomplete_scan_do_not_mix_with_research(
    client: TestClient,
) -> None:
    import time

    config = state(int(time.time()))
    wallet = "0x" + "1" * 40
    config["exchange_account"]["account_scope"] = wallet
    kv_set("daemon_state", config)
    with observation.observe({"S1", "S2"}, [], get_db_best_effort):
        observation.note(
            "candidate", "S1", {}, "BTC", "long", "bar", {}, 100, 50, 1, "kernel"
        )
        scanner._open_trade_db(
            "S1", "BTC", "long", 100, 1, 0.01, 1, {"stop_loss_price": 99}
        )
        observation.note("report", "S1", {}, [])
    ledger.persist(batch(), get_db_immediate)
    view = client.get(API + "/snapshot").json()
    assert wallet not in str(view) and "batch_incomplete" in view["reasons"]
    assert view["latest"]["received"] == 1 and view["last_complete"] is None
    assert view["legs"][0]["pending"] and view["budget"]["reserved_usd"] == "1"
    page = client.get(API + "/decisions").json()
    assert page["counts"] == {"pending": 1}
    detail = client.get(API + "/decisions/" + page["items"][0]["decision_id"]).json()
    assert detail["current_trade"]["status"] == "OPEN"
    assert detail["decision"]["snapshot_id"] == detail["snapshot_id"]
    assert wallet not in str(detail)
    config["exchange_account"]["account_scope"] = "b" * 64
    kv_set("daemon_state", config)
    assert (
        client.get(API + "/decisions/" + page["items"][0]["decision_id"]).status_code
        == 409
    )
    assert client.get(API + "/decisions").json()["total"] == 0
    assert client.get(API + "/decisions?scope_id=different").status_code == 409
    assert client.get(API + "/decisions?mode=shadow&run_id=test").json()["total"] == 4
    with get_db() as conn:
        assert conn.execute("SELECT count(*) FROM trades").fetchone()[0] == 1
    with read_model.read() as conn, pytest.raises(Exception, match="readonly"):
        conn.execute("DELETE FROM trades")


def test_pinning_paging_filters_and_policy_previews(client: TestClient) -> None:
    sealed = batch()
    ledger.persist(sealed, get_db_immediate)
    query = {"mode": "shadow", "run_id": "test", "limit": 2}
    first = client.get(API + "/decisions", params=query).json()
    cursor = first["next_cursor"]
    assert first["total"] == 4 and cursor
    ledger.persist(
        batch(snapshot=account(as_of_ms=T + 10, generation=2)), get_db_immediate
    )
    second = client.get(API + "/decisions", params={**query, "cursor": cursor}).json()
    assert not second["next_cursor"] and second["total"] == 4
    assert (
        client.get(
            API + "/decisions", params={**query, "cursor": cursor, "stage": "probation"}
        ).status_code
        == 422
    )
    items = first["items"] + second["items"]
    assert len({d["decision_id"] for d in items}) == 4
    dropped = next(item for item in items if item["strategy_id"] == "A31")
    detail = client.get(API + "/decisions/" + dropped["decision_id"]).json()
    assert detail["competitors"][0]["strategy_id"] == "A23"
    assert detail["intent"]["strategy_id"] == "A31" and not detail["current_trade"]
    assert (
        client.get(API + "/decisions", params={**query, "asset": "ETH"}).json()["total"]
        == 2
    )
    body = dict(
        batch_id=sealed.batch_id,
        snapshot_id=sealed.snapshot.snapshot_id,
        revision=sealed.policy.revision,
        total_usd=0,
        per_order_usd=1,
    )
    assert client.post(API + "/previews", json=body).status_code == 409
    replay = batch(mode="replay")
    ledger.persist(replay, get_db_immediate)
    body.update(batch_id=replay.batch_id)
    result = client.post(API + "/previews", json=body).json()
    assert result["hypothetical"] and result["risk_usd"] == "0"
    for key in ("revision", "snapshot_id"):
        assert (
            client.post(API + "/previews", json={**body, key: "wrong"}).status_code
            == 409
        )
    assert (
        client.post(API + "/previews", json={**body, "activate": True}).status_code
        == 422
    )
    with get_db() as conn:
        assert conn.execute("SELECT count(*) FROM portfolio_batches").fetchone()[0] == 3
        assert (
            conn.execute("SELECT count(*) FROM portfolio_reservations").fetchone()[0]
            == 0
        )
        conn.execute(
            "UPDATE portfolio_inputs SET payload=? WHERE batch_id=?",
            (json.dumps({}), sealed.batch_id),
        )
    assert client.get(API + "/decisions/" + dropped["decision_id"]).status_code == 409


def test_statement_is_an_arithmetic_check_only(client: TestClient) -> None:
    path = API + "/reconciliations"
    payload = client.get(path + "/example").json()
    assert (
        client.post(path, json=payload, headers={"X-Operator-Key": "no"}).status_code
        == 401
    )
    with get_db() as conn:
        before = list(conn.iterdump())
    result = client.post(path, json=payload).json()
    assert (
        result["reconciled"] and not result["stored"] and not result["pilot_evidence"]
    )
    assert result["residual_usd"] == "0" and result["wallet_net_usd"] == "4"
    assert result["ledger"] is None and result["events"] == 7
    assert [row["transfer_usd"] for row in result["by_wallet"]] == ["-9", "9"]
    # Offsetting missing flows must not be hidden by a matched total.
    payload["closing"][0]["equity"] = "536"
    payload["closing"][1]["equity"] = "508"
    mismatch = client.post(path, json=payload).json()
    assert mismatch["residual_usd"] == "0" and not mismatch["reconciled"]
    assert mismatch["reasons"] == ["wallet_residual"]
    assert [row["residual_usd"] for row in mismatch["by_wallet"]] == ["1", "-1"]
    partial = client.post(path, json={**payload, "history_complete": False}).json()
    assert partial["residual_usd"] is None and partial["wallet_net_usd"] is None
    for updates in (
        {"precision_usd": "0"},
        {"precision_usd": 0.01},
        {"history_complete": "true"},
        {"unexpected": "field"},
        {"opening": []},
        {"network": "unknown"},
    ):
        assert client.post(path, json={**payload, **updates}).status_code == 422
    payload["events"][0]["at_ms"] = payload["closing"][0]["at_ms"]
    assert client.post(path, json=payload).status_code == 422
    with get_db() as conn:
        assert list(conn.iterdump()) == before


def test_statement_compares_only_positive_wallet_and_network_matches(
    client: TestClient,
) -> None:
    from tests.test_live_attribution import NOW, _insert_strategy, _insert_trade

    with get_db() as conn:
        _insert_strategy(conn, "A")
        for key, netting_account, network in (
            ("one", "hidden-original", "mainnet"),
            ("other", "other-wallet", "mainnet"),
            ("different", "hidden-original", "testnet"),
            ("unknown", "hidden-original", None),
        ):
            _insert_trade(
                conn,
                key,
                "A",
                extra_signal_data={
                    "netting_account": netting_account,
                    "portfolio_network": network,
                },
            )
    end = int(NOW.timestamp() * 1000)
    history = client.get(API + f"/performance?days=2&end_ms={end}").json()
    aliases = {t["trade_id"]: t["wallet_alias"] for t in history["trades"]}
    assert len(aliases) == 4 and aliases["unknown"] is None
    assert aliases["one"] != aliases["different"]
    mark = {
        "wallet": aliases["one"],
        "equity": "200",
        "unrealized": "0",
        "carry": "0",
        "complete": True,
    }
    response = client.post(
        API + "/reconciliations",
        json={
            "schema_version": 1,
            "precision_usd": "0.01",
            "precision_source": "test",
            "network": "mainnet",
            "opening": [{**mark, "at_ms": end - 2 * 86400000}],
            "closing": [{**mark, "at_ms": end}],
            "history_complete": True,
            "events": [],
        },
    )
    data = response.json()
    assert data["reconciled"] and data["wallet_net_usd"] == "0"
    assert data["ledger"]["closes"] == 1 and data["ledger"]["unattributed"] == 1
    assert data["ledger"]["trades"][0]["trade_id"] == "one"
    assert not data["ledger"]["attribution_complete"]
    assert "hidden-original" not in str(data) + str(history)


def test_rehearsal_is_offline_reproducible_and_cannot_apply_policy(
    client: TestClient,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from forven.portfolio import rehearse
    from forven.portfolio.models import identity

    url = API + "/rehearsals"
    body = {"example": "safety"}
    with get_db() as conn:
        before = list(conn.iterdump())
    assert (
        client.post(url, headers={"X-Operator-Key": "no"}, json=body).status_code == 401
    )
    for malformed in (
        {"example": "pilot"},
        dict(body, activate=True),
        dict(body, wallet="prod"),
    ):
        assert client.post(url, json=malformed).status_code == 422
    result = client.post(url, json=body)
    assert result.status_code == 200
    report = result.json()
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(rehearse.report) for _ in range(2)]
        assert [j.result(timeout=10) for j in jobs] == [report, report]
    example = (
        Path(__file__).resolve().parents[1]
        / "docs"
        / "portfolio-manager-rehearsal.json"
    )
    assert json.loads(example.read_text(encoding="utf-8")) == report
    assert len(report["replay"]["outcomes"]) == 6
    assert report.pop("report_id") == identity(report)
    assert not report["activation_allowed"] and report["provenance"] == "synthetic"
    assert report["comparison"]["result"] == "inconclusive"
    recovery = report["recovery"]
    assert recovery["quantity"] == "100" and recovery["fill"] == "40"
    assert (
        recovery["calls"] == ["leverage", "order"] and not recovery["duplicate_counted"]
    )
    assert [step["reserved_usd"] for step in recovery["steps"]] == [
        "0.8",
        "0.48",
        "0.48",
        "0.48",
        "0",
        "0",
    ]
    assert all(step["protection"] for step in recovery["steps"][1:5])
    assert all(step["owner"] == "management_only" for step in recovery["steps"][2:])
    assert (
        report["target"]["fresh_approval_required"]
        and report["target"]["remainder"] == "-4"
    )
    with get_db() as conn:
        assert list(conn.iterdump()) == before


def test_forward_trials_are_timestamped_simulation_inputs_only(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forven.portfolio import research

    url = API + "/trials"
    monkeypatch.setattr(research, "_now", lambda: 1_800_000_000_000)
    assert (
        client.get(url + "/example", headers={"X-Operator-Key": "wrong"}).status_code
        == 401
    )
    example = client.get(url + "/example").json()
    assert (
        example["policy"]["scope"]["network"] == "simulation"
        and "frames" not in example
    )
    invalid = {
        **example["policy"],
        "scope": {**example["policy"]["scope"], "network": "mainnet"},
    }
    for change in (
        {"activate": True},
        {"trial_id": "override"},
        {"policy": invalid},
        {"expected_scans": []},
        {"profiles": []},
        {"adverse_fee_bps": example["fee_bps"]},
    ):
        assert client.post(url, json={**example, **change}).status_code == 422
    assert (
        client.post(url, headers={"X-Operator-Key": "wrong"}, json=example).status_code
        == 401
    )
    assert client.get(url).json()["items"] == []
    created = client.post(url, json=example)
    assert created.status_code == 200
    trial = created.json()
    assert trial["activation_allowed"] is False
    assert trial["registered_ms"] < trial["evaluation_ms"]
    assert client.get(url + "/" + trial["trial_id"]).json() == example
    monkeypatch.setattr(research, "_now", lambda: trial["evaluation_ms"])
    assert client.post(url, json=example).json() == trial
    assert client.post(url, json={**example, "fee_bps": "4.1"}).status_code == 422
    (recent,) = client.get(url).json()["items"]
    assert recent["trial_id"] == trial["trial_id"] and recent["input_id"] is None
    with get_db() as conn:
        for table in (
            "portfolio_runs",
            "portfolio_owners",
            "portfolio_policies",
            "trades",
        ):
            assert not conn.execute(f"SELECT 1 FROM {table}").fetchone()


def test_measured_minimum_checks_include_skips_and_distinguish_unmeasured(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forven.exchange import hyperliquid

    monkeypatch.setattr(scanner, "_live_size_step", lambda *args: 0.1)
    cases = {
        "S1": (4, 4, 100),
        "S2": (14, 3.5, 25),
        "S3": (50, 4.82, 25),
        "S4": (20, 5.0, 25),
        "S5": (6, 4.99, None),
        "S6": (0, None, None),
    }
    capture = observation.Capture({*cases, "MISSING"}, [], get_db_best_effort)
    for strategy, (_, _, scale) in cases.items():
        if scale:
            capture.stages[strategy] = ("active", str(scale))
    monkeypatch.setattr(observation, "Capture", lambda *a: capture)
    with observation.observe(set(cases), [], get_db_best_effort):
        for sid, (full, request, _) in cases.items():
            observation.note(
                "candidate", sid, {}, "BTC", "long", "bar", {}, 2, 40, 1, "kernel"
            )
            if request is not None:
                scanner._strict_live_size(
                    "BTC",
                    request,
                    full,
                    2,
                    probation={},
                    sid=sid,
                    side="long",
                    stop=1.8,
                    venue_url=hyperliquid.constants.TESTNET_API_URL,
                )
            observation.note("report", sid, {}, [])
    url = API + "/decisions"
    body = client.get(url, params={"limit": 1}).json()
    assert body["total"] == body["incomplete_observations"] == 6
    assert body["lot_checks"] == {
        k: 1
        for k in (
            "full_short",
            "stage_short",
            "bound_short",
            "unknown_short",
            "fits",
            "unchecked",
        )
    }
    assert (
        client.get(
            url, params={"cursor": body["next_cursor"], "lot_check": "unchecked"}
        ).status_code
        == 422
    )
    assert client.get(url, params={"lot_check": "broken"}).status_code == 422
    for check in body["lot_checks"]:
        detail = client.get(url, params={"lot_check": check}).json()
        assert detail["lot_checks"] == {check: 1} and detail["total"] == 1
        row = detail["items"][0]
        if check == "stage_short":
            assert row["fitted_units"] == "3.5" and row["minimum_gap_units"] == "1.5"
            assert row["fitted_risk_usd"] == "0.7" and row["minimum_gap_usd"] == "0.3"
            assert row["approved_units"] is row["rounded_units"] is None
        if check == "fits":
            assert row["fitted_units"] == row["rounded_units"] == "5"
            assert row["minimum_gap_usd"] == "0" and row["outcome"] == "observed"
        if check == "bound_short":
            assert row["fitted_units"] == "4.8" and row["minimum_gap_usd"] == "0.04"
        if check == "unchecked":
            assert "fitted_units" not in row
    assert client.get(url, params={"outcome": "skipped"}).json()["total"] == 4
    ledger.persist(batch(), get_db_immediate)
    params = {"mode": "shadow", "run_id": "test"}
    assert client.get(url, params=params).json()["lot_checks"] is None
    assert client.get(url, params={**params, "lot_check": "fits"}).status_code == 422


def test_observed_pages_match_raw_details_across_time_ties_gaps_and_filters(
    forven_db: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forven.portfolio.models import identity

    scope = read_model.snapshot()["scope_id"]
    # Tied scan timestamps, sparse results and other scopes exercise both
    # cursor edges. Use hashes so the ID order interleaves tied batches.
    with get_db_immediate() as conn:
        for index, at in enumerate((10, 11, 12, 12, 13, 15, 15, 15, 17, 20, 21)):
            items = []
            for slot in range((index * 5) % 7):
                code = ("stage_short", "full_short", "fits", None)[(index + slot) % 4]
                skipped = code in {"stage_short", "full_short"}
                items.append(
                    {
                        "decision_id": identity(index, slot),
                        "intent_id": identity(slot),
                        "asset": "DOGE",
                        "side": "short",
                        "stage": "probation",
                        "family": "trend",
                        "strategy_id": f"test{slot}",
                        "outcome": "skipped" if skipped else "observed",
                        "reasons": ["below_minimum"] if skipped else [],
                        "lot_check": code,
                    }
                )
            data = ledger.prepare_batch(
                batch_id=identity("scan", index),
                snapshot_id=identity(at),
                scope=scope if index != 6 else "other",
                mode="observe",
                run_id="scanner",
                revision=None,
                as_of_ms=at,
                complete=index % 3 != 1,
                expected=6,
                received=len(items),
                inputs={},
                summary={},
                decisions=items,
            )
            ledger.write_batch(conn, data)

    def pages(filters: dict) -> list[dict]:
        cursor = None
        result = []
        seen = set()
        while True:
            page = read_model.decisions(cursor=cursor, **filters)
            result.append(page)
            for row in page["items"]:
                assert row["decision_id"] not in seen
                seen.add(row["decision_id"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
            assert len(result) <= 50
        assert len(seen) == result[0]["total"]
        assert all(r["counts"] == result[0]["counts"] for r in result)
        return result

    queries = [
        {"as_of_ms": 22, "limit": 1},
        {"as_of_ms": 15, "limit": 3, "since_ms": 12},
        {"as_of_ms": 15, "limit": 4, "since_ms": 15, "outcome": "skipped"},
        {"as_of_ms": 20, "limit": 3, "lot_check": "unchecked"},
        {
            "as_of_ms": 20,
            "limit": 2,
            "reason": "below_minimum",
            "lot_check": "full_short",
        },
        {"as_of_ms": 20, "limit": 1, "reason": "absent"},
        {"as_of_ms": 21, "since_ms": 12, "limit": 4, "lot_check": "stage_short"},
        {"as_of_ms": 21, "limit": 1, "strategy_id": "test1"},
    ]
    summarized = [pages(q) for q in queries]
    # A single old scan in the selected window must force a lossless fallback.
    with get_db_immediate() as conn:
        conn.execute(
            "UPDATE portfolio_batches SET summary=json_remove(summary,'$.observation_groups') WHERE as_of_ms=15"
        )
    assert [pages(q) for q in queries] == summarized
    monkeypatch.setattr(read_model, "_observation_window", lambda *args: None)
    assert [pages(q) for q in queries] == summarized
