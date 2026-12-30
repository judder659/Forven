"""Old approvals are bounded by their exact account, archive and current protections."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from decimal import Decimal
import json
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from forven import db, policy, probation, transition_evidence
from forven.exchange.pool_live import feed
from forven.portfolio import pool_account, pool_continuity as continuity, read_model
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import identity
from forven.util import params_fingerprint
from tests.pool_pilot import Pilot
from tests.test_probation import admission_env as admission_env

BEGIN = "2025-12-01T00:00:00+00:00"
END = "2026-01-01T00:00:00+00:00"
GATE = "prior-v1." + "1" * 64


def history(**kw: Any) -> continuity.Archive:
    args: dict[str, Any] = dict(
        strategy="example",
        asset="BTC",
        start=BEGIN,
        end=END,
        contract={
            "result_id": "old",
            "engine_version": 10,
            "trade_mode": "long_only",
            "timeframe": "4h",
        },
        current="source",
        gate=GATE,
        tier_pct="25",
        holdout="seal",
        tests=dict.fromkeys(continuity.TESTS, "pass"),
        workflow="passed",
        matched=5,
        unresolved=0,
        positive=True,
        digest="2" * 64,
    )
    return continuity.Archive(**{**args, **kw})


@pytest.mark.parametrize(
    "problem",
    [
        "fail",
        "missing",
        "duplicate",
        "different",
        "timing",
        "deleted",
        "other_contract",
        "other_engine",
        "absent",
        "regime_failure",
        "regime_missing",
        "optional_regime",
        "none",
    ],
)
def test_exact_archived_workflow(problem: str, monkeypatch: pytest.MonkeyPatch) -> None:
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript("""
        CREATE TABLE gauntlet_steps(workflow_id,step_key,status,result_id);
        CREATE TABLE gauntlet_workflows(id,strategy_id,status,settings_snapshot_json);
        CREATE TABLE backtest_results(strategy_id,result_id,result_type,timeframe,created_at,config_json,metrics_json,deleted_at);
        INSERT INTO gauntlet_workflows VALUES (1,'example','passed','{}');
        INSERT INTO gauntlet_steps VALUES(1,'confirmation_backtest','passed','old');
        INSERT INTO backtest_results VALUES('example','old','backtest','4h','2025-10-01T00:00:00Z','{}','{}',NULL);
    """)
    required = ["parameter_jitter", "monte_carlo", "cost_stress", "walk_forward"]
    if problem != "optional_regime":
        required.append("regime_split")
    c.execute(
        "UPDATE gauntlet_workflows SET settings_snapshot_json=?",
        (json.dumps({"gauntlet": {"required_tests": required}}),),
    )
    old = dict(
        history().contract, execution_identity={"runtime": "source"}, params={"n": 17}
    )
    ref = {k: v for k, v in old.items() if k != "result_id"}
    binding = SimpleNamespace(
        config={"execution_contract": ref},
        validated_metrics=lambda r, j: (
            json.loads(r["metrics_json"]) if j.get("link") == "old" else None
        ),
    )
    monkeypatch.setattr(transition_evidence, "_validation_binding", lambda *a: binding)
    for name in continuity.TESTS:
        cfg = dict(
            status="succeeded",
            engine_version=10,
            execution_identity=old["execution_identity"],
            params_hash=params_fingerprint(old["params"]),
            completed_at="2025-11-01T09:00:00Z",
            link="old",
        )
        verdict = "PASS"
        deleted = None
        if name == "regime_split":
            if problem == "regime_missing":
                continue
            if problem in ("regime_failure", "optional_regime"):
                verdict = "FAIL"
        if name == "walk_forward":
            if problem == "missing":
                continue
            if problem == "absent":
                verdict = None
            if problem == "fail":
                verdict = "FAIL"
            if problem == "different":
                cfg["link"] = "foreign"
            if problem == "other_contract":
                cfg["params_hash"] = "changed"
            if problem == "other_engine":
                cfg["engine_version"] = 14
            if problem == "timing":
                cfg["completed_at"] = END
            if problem == "deleted":
                deleted = END
        for i in range(2 if name == "walk_forward" and problem == "duplicate" else 1):
            c.execute(
                "INSERT INTO backtest_results VALUES(?,?,?,'4h','2025-11-01T08:00:00Z',?,?,?)",
                (
                    "example",
                    name + str(i),
                    name,
                    json.dumps(cfg),
                    json.dumps(dict(verdict=verdict)),
                    deleted,
                ),
            )
    c.execute("PRAGMA query_only=ON")
    state, tests, digest = continuity._measured(
        c, dict(strategy="example"), old, continuity.pool_upgrade._time(BEGIN)
    )
    assert state == "passed" and len(digest) == 64
    if problem == "optional_regime":
        assert "regime_split" not in tests
    else:
        assert tests["regime_split"] == {
            "regime_failure": "fail",
            "regime_missing": "unknown",
        }.get(problem, "pass")
    if problem not in ("regime_failure", "regime_missing", "optional_regime"):
        assert tests["walk_forward"] == {"none": "pass", "fail": "fail"}.get(
            problem, "unknown"
        )
    if problem in ("none", "optional_regime"):
        history(tests=tests).require_clean()
    else:
        with pytest.raises(Conflict, match="prior_tests_need_review"):
            history(tests=tests).require_clean()
    c.close()


@pytest.mark.parametrize(
    "raw",
    [
        "{}",
        "null",
        '{"gauntlet":{"required_tests":["unknown"]}}',
        '{"gauntlet":{"required_tests":null}}',
    ],
)
def test_no_invented_historical_scope(raw: str) -> None:
    with pytest.raises(Conflict, match="prior_workflow_scope_unknown"):
        continuity._review_scope(raw)


def test_historical_enforce_all_still_includes_regime_split() -> None:
    assert continuity._review_scope('{"gauntlet":{"required_tests":[]}}') == continuity.TESTS


def test_no_borrowing_account_or_reusing_changed_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wallet = "0x" + "1" * 40
    alias = identity("hl-owner-v1", "mainnet", wallet)[:32]
    acct = continuity.Account(network="mainnet", owner=alias).key
    saved = {"hyperliquid_wallet": wallet, "hyperliquid_testnet": False}
    monkeypatch.setattr(continuity.book, "kv", lambda *a: saved)
    archive = history()
    mock = object()
    monkeypatch.setattr(
        continuity.pool_upgrade,
        "inventory",
        lambda *a, **kw: {"prior": [dict(strategy="example")]},
    )
    monkeypatch.setattr(continuity, "archive", lambda *a: archive)
    assert continuity.read(mock, "example", "mainnet", acct, 123) is archive
    with pytest.raises(Conflict):
        continuity.read(mock, "new", "mainnet", acct, 123)
    with pytest.raises(Conflict):
        continuity.read(mock, "example", "testnet", acct, 123)
    with pytest.raises(Conflict):
        continuity.read(mock, "example", "mainnet", "unrelated", 123)
    saved["live_books_enabled"] = True
    with pytest.raises(Conflict):
        continuity.read(mock, "example", "mainnet", acct, 123)


@pytest.mark.parametrize(
    "fault",
    [
        "new",
        "wrong",
        "negative",
        "unresolved",
        "current",
        "increase",
        "normal",
        "graduation",
        "source",
        "dsr",
        "version",
        "seal",
        "pause",
        "label",
        "changed",
        "fresh",
    ],
)
def test_scanner_existing_scope(fault: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    lab = Pilot()
    c = lab.m.cohort[0]
    raw = {"result_id": c.tracking.result}
    t = c.tracking.model_copy(update={"source": identity("accepted-execution-v1", raw)})
    proof = history(
        current=t.source,
        holdout=c.holdout,
        positive=fault != "negative",
        unresolved=int(fault == "unresolved"),
    )
    terms = c.terms.model_copy(update={"tiers": (Decimal(".25"),)})
    tier = Decimal(".5" if fault == "increase" else ".25")
    access = c.access.model_copy(
        update=dict(
            gate_revision="new" if fault == "wrong" else GATE,
            authorized_tiers=(tier,),
            normal_allowed=fault == "normal",
            graduation_allowed=fault == "graduation",
            migrated_normal=False,
        )
    )
    version = proof.version("3" * 64)
    c = c.model_copy(
        update=dict(
            tracking=t,
            terms=terms,
            access=access,
            report_version=version if fault != "version" else "changed",
            holdout="wrong" if fault == "seal" else c.holdout,
        )
    )
    b = lab.review().basis.model_copy(update={"source": t.source})
    if fault != "new":
        b.checks["prior_research"] = "pass"
    if fault == "dsr":
        del b.checks["deflated_sharpe"]
    reads = []

    def source(*args: Any) -> continuity.Archive:
        reads.append(1)
        if len(reads) == 2 and fault == "pause":
            raise Conflict("prior_approval_unverified")
        return proof

    monkeypatch.setattr(continuity, "read", source)
    monkeypatch.setattr(feed, "genuine", lambda: None)
    monkeypatch.setattr(read_model, "read", lambda: nullcontext(object()))
    monkeypatch.setattr(db, "kv_read_scope", lambda **kw: nullcontext())
    monkeypatch.setattr(continuity.book, "kv", lambda *a: {})
    monkeypatch.setattr(policy, "_normalize_pipeline_config", lambda c: c)
    monkeypatch.setattr(
        probation,
        "entry_check",
        lambda *a, **kw: pytest.fail("ordinary admission invoked"),
    )
    monkeypatch.setattr(
        probation,
        "_entry_report",
        lambda *a, **kw: dict(
            eligible=fault == "label",
            strategy_id=t.strategy,
            pool_basis=b,
            pool_evidence_version=None if fault == "current" else "3" * 64,
            holdout_submitted=False,
            failing=[dict(key="engine_fresh")],
        ),
    )
    monkeypatch.setattr(probation, "_strategy_row", lambda sid: {"id": sid})
    monkeypatch.setattr(
        probation, "_binding", lambda row: ({} if fault == "source" else raw, None)
    )
    monkeypatch.setattr(
        probation,
        "admission_version",
        lambda *args, **kw: "different" if fault == "changed" else "3" * 64,
    )

    def screen() -> Any:
        return feed.inspect_existing(
            t.strategy, "mainnet", c.access.scope, lab.v.clock, candidate=c
        )

    if fault == "fresh":
        review, contract, key = screen()
        assert (
            review.held_result == proof.holdout
            and review.version == version
            and key == GATE
            and contract == raw
        )
        assert len(reads) == 2
        review.check(c, lab.now, 1000)
        with pytest.raises(Conflict):
            review.check(
                c.model_copy(
                    update={
                        "access": access.model_copy(update={"gate_revision": "new"})
                    }
                ),
                lab.now,
                1000,
            )
    else:
        with pytest.raises(Conflict):
            screen()
    assert not lab.v.posts and not lab.v.logs


def test_account_history_hides_digests_and_rejects_wallet_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wallet = pool_account.Wallet("mainnet", "0x" + "1" * 40)
    monkeypatch.setattr(read_model, "read", lambda: nullcontext(object()))
    monkeypatch.setattr(pool_account, "_wallet", lambda: wallet)
    prior = {"strategy": "example", "asset": "BTC", "gate_revision": GATE}
    monkeypatch.setattr(
        continuity.pool_upgrade,
        "inventory",
        lambda *a: dict(
            prior=[prior, {"strategy": "other", "asset": "ETH"}],
            reason="observed",
            observed_ms=1,
        ),
    )
    monkeypatch.setattr(continuity, "archive", lambda *a: history())
    data = continuity.snapshot()
    output = json.dumps(data)
    assert data["activation_allowed"] is False and data["counts"] == {
        "recorded_pass": 1,
        "review": 1,
    }
    assert all(x not in output for x in (GATE, wallet.address, history().digest))
    monkeypatch.setattr(
        continuity,
        "archive",
        lambda *a: replace(history(), tests={"cost_stress": "fail"}),
    )
    assert continuity.snapshot()["counts"]["recorded_failure"] == 1
    wallets = iter([wallet, pool_account.Wallet("mainnet", "0x" + "2" * 40)])
    monkeypatch.setattr(pool_account, "_wallet", lambda: next(wallets))
    with pytest.raises(Conflict, match="wallet_changed"):
        continuity.snapshot()


@pytest.mark.parametrize(
    "fault",
    ["clear", "wrong_tier", "stale", "current_risk", "ordinary", "changed", "retest"],
)
def test_existing_entry_report_keeps_all_current_checks(
    admission_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    """Actual paper selection, versioning and gate aggregation. Only external checks are fakes."""
    from datetime import timedelta
    from tests.test_probation import NOW, _strategy, _trade
    from forven.strategies import execution_contract

    sid = "S1"
    _strategy(
        stage="paper" if fault == "ordinary" else "live_graduated", days_in_stage=1
    )
    for _ in range(5):
        _trade(sid, opened_days_ago=4)
    _trade(sid, opened_days_ago=0.5)
    raw = {
        "execution_model": "shared_kernel",
        "params_hash": "params",
        "execution_identity": {"strategy": "rsi"},
        "asset": "BTC",
        "result_id": "new",
        "engine_version": 14,
        "timeframe": "4h",
        "trade_mode": "both",
    }
    original = {**raw, "engine_version": 10, "result_id": "validated"}
    proof = history(
        strategy=sid,
        current=identity("accepted-execution-v1", raw),
        contract=original,
        start=(NOW - timedelta(days=30)).isoformat(),
        end=(NOW - timedelta(days=1)).isoformat(),
    )
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    monkeypatch.setattr(
        execution_contract, "execution_binding", lambda *a, **kw: (raw, None)
    )
    monkeypatch.setattr(
        policy,
        "holdout_gate_reason",
        lambda *a, **kw: pytest.fail("used a new holdout"),
    )
    monkeypatch.setattr(
        probation,
        "_edge_measurements",
        lambda s, contract, coin, rows: (
            6.0,
            3.0,
            dict(coin=coin, trades=0, coverage=None),
        ),
    )

    monkeypatch.setattr(continuity.Archive, "verify_holdout", lambda self, row: None)

    def dsr(*a: Any, **kw: Any) -> None:
        assert kw["confirmation_result_id"] == "validated"
        assert len(a[1]) == 5
        kw["comparison"].update(current=0.99, required=0.9)

    monkeypatch.setattr(policy, "_live_dsr_reason", dsr)
    if fault == "current_risk":
        admission_env["refusal"] = "no capacity"
    if fault == "stale":
        monkeypatch.setattr(
            policy, "_check_engine_artifact_freshness", lambda s: (False, "stale")
        )
    if fault == "wrong_tier":
        proof = replace(proof, tier_pct="100")
    if fault == "changed":
        raw["params_hash"] = "other"
    if fault in {"retest", "ordinary", "changed", "wrong_tier"}:
        with pytest.raises((Conflict, probation.ProbationError)):
            probation._entry_report(
                sid, prior=proof, submit_holdout_when_clear=fault == "retest"
            )
        return
    config = policy._normalize_pipeline_config({})
    config.setdefault("robustness_thresholds", {})["deflated_sharpe_gate_enabled"] = (
        True
    )
    report = probation._entry_report(sid, config, prior=proof)
    assert (
        report["eligible"] is False
        and not report["version"]
        and not report["holdout_submitted"]
    )
    assert report["confirmation"]["matched"] == 5
    assert not admission_env["transitions"]
    assert report["pool_basis"]["engine"] == "14"
    assert report["pool_basis"]["checks"]["prior_research"] == "pass"
    if fault == "clear":
        assert [x["key"] for x in report["failing"]] == ["execution_owner"], report[
            "failing"
        ]
        assert report.get("pool_evidence_version")
    else:
        assert not report.get("pool_evidence_version")
        assert ("engine_fresh" if fault == "stale" else "live_admission") in {
            x["key"] for x in report["failing"]
        }


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "double",
        "deleted",
        "stale",
        "data",
        "id",
        "version",
        "verdict",
        "invalid",
        "params",
        "market",
        "other",
        "unfinished",
        "invalid_cutoff",
    ],
)
def test_prior_seal_is_not_a_status_label(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forven import data_provenance
    from forven.strategies import identity as source
    from forven.robustness import engine

    code = {"runtime_type": "rsi"}
    params = {"period": 14}
    arm = history(
        contract=dict(execution_identity=code, params=params, engine_version=10)
    )
    cfg = dict(
        request={"strategy_id": "example"},
        engine_version=14 if case == "version" else 10,
        params_hash="other" if case == "params" else params_fingerprint(params),
        execution_identity=code,
        status="running" if case == "unfinished" else "succeeded",
        data_fingerprint="a" * 64,
    )
    record = dict(
        result_id="another" if case == "id" else arm.holdout,
        hidden=case == "deleted",
        symbol="BTC/USDT",
        timeframe="4h",
        config=cfg,
        metrics=dict(
            verdict="PASS" if case != "verdict" else "FAIL",
            out_of_sample=dict(
                total_trades=1 if case == "invalid" else 53, total_return=0.07
            ),
            baseline_hurdle={"status": "pass"},
        ),
    )
    monkeypatch.setattr(
        engine, "holdout_rows", lambda sid: [record] * (2 if case == "double" else 1)
    )
    settings = {"min_trades": 5}
    if case == "invalid_cutoff":
        settings.update(enabled=True, roll="manual", cutoff="")
    monkeypatch.setattr(engine, "holdout_settings", lambda: settings)
    monkeypatch.setattr(
        engine, "ensure_holdout", lambda *a: pytest.fail("never draw a new test")
    )
    monkeypatch.setattr(source, "stale_source_identity", lambda c: case == "stale")
    monkeypatch.setattr(
        data_provenance,
        "data_fingerprint",
        lambda *a: (("b" if case == "data" else "a") * 64, {}),
    )
    row = dict(
        id="different" if case == "other" else "example",
        runtime_type="rsi",
        symbol="ETH/USDT" if case == "market" else "BTC/USDT",
        timeframe="4h",
    )
    if case == "ok":
        arm.verify_holdout(row)
    else:
        with pytest.raises(Conflict):
            arm.verify_holdout(row)


@pytest.mark.parametrize(
    ("pace", "n", "days", "enough"),
    [
        (3.0, 4, 31, False),
        (3.0, 5, 1, True),
        (2.9, 2, 21, True),
        (2.9, 2, 20, False),
        (2.9, 1, 28, False),
        (None, 2, 35, False),
        (None, 5, 1, True),
    ],
)
def test_existing_size_review_uses_bound_current_pace(
    monkeypatch: pytest.MonkeyPatch,
    pace: float | None,
    n: int,
    days: int,
    enough: bool,
) -> None:
    from datetime import datetime, timedelta
    from forven import probation_rules

    c = sqlite3.connect(":memory:")
    current = {"version": 2, "result_id": "now", "asset": "BTC"}
    prior = history(
        matched=n,
        current=identity("accepted-execution-v1", current),
        end=(datetime.fromisoformat(BEGIN) + timedelta(days=days)).isoformat(),
    )
    c.execute(
        "create table backtest_results(strategy_id TEXT,result_id TEXT,config_json TEXT)"
    )
    c.execute(
        "insert into backtest_results values('example','now',?)",
        (json.dumps({"execution_contract": {"version": 2, "asset": "BTC"}}),),
    )
    c.execute("pragma query_only=ON")

    def ref(sid: str, contract: dict) -> dict:
        with db.kv_read_scope() as check:
            assert check is c
        assert contract == current and sid == prior.strategy
        return {"metrics_json": "{}"}

    monkeypatch.setattr(probation, "_confirmation_reference", ref)
    monkeypatch.setattr(policy, "_backtest_pace", lambda _: (pace, None))
    cfg = probation_rules.settings(
        {
            "probation": {
                "confirm_trades": 5,
                "slow_confirm_trades": 2,
                "slow_confirm_days": 21,
                "slow_pace_per_month": 3,
            }
        }
    )
    v = continuity._sample(c, prior, "now", cfg)
    assert v["sufficient"] is enough and v["days"] == days
    assert v["required_closes"] == (2 if pace is not None and pace < 3 else 5)
    assert (
        continuity._sample(
            c, prior, "now", dict(cfg, confirm_trades=6, slow_confirm_trades=6)
        )["sufficient"]
        is False
    )
    with pytest.raises(Conflict, match="confirmation_changed"):
        continuity._sample(c, replace(prior, current="changed"), "now", cfg)
    with pytest.raises(Conflict, match="confirmation_unavailable"):
        continuity._sample(c, prior, "missing", cfg)
    monkeypatch.setattr(probation, "_confirmation_reference", lambda *args: None)
    with pytest.raises(Conflict, match="confirmation_unavailable"):
        continuity._sample(c, prior, "now", cfg)
    c.close()
