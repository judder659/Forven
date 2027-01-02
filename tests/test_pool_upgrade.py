"""An incumbent admission survives only for that account, cut and exact contract."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from decimal import Decimal as D
from typing import Any

import pytest

from forven.portfolio import pool_upgrade as upgrade
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import identity

WALLET = "0x" + "1" * 40
AT = 1_767_225_600_000
CUT = "2026-01-01T00:00:01Z"


@pytest.fixture
def profile(monkeypatch: pytest.MonkeyPatch) -> Iterator[sqlite3.Connection]:
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript("""
        CREATE TABLE schema_migrations(name,applied_at);
        CREATE TABLE strategies(id,stage,status,symbol,timeframe,stage_changed_at);
        INSERT INTO strategies VALUES('S1','live_graduated','live_graduated','BTC/USDT','4h','2025-12-25T12:00:00Z');
        CREATE TABLE strategy_events(id,strategy_id,from_state,to_state,actor,created_at,details_json);
        INSERT INTO strategy_events VALUES
            (1,'S1','paper','live_graduated','api','2025-12-25T12:00:00Z','{"force":false}'),
            (2,'S1','live_graduated','live_graduated','ui','2025-12-30T12:00:00Z','{"event":"live_execution_baseline"}');
        CREATE TABLE strategy_probation(strategy_id,state,entered_by,entered_at,size_pct,history_json,bypassed_json,size_locked,demotion_count);
        INSERT INTO strategy_probation VALUES('S1','active','api','2025-12-25T12:00:01Z',25,
            '[{"event":"started","actor":"api","at":"2025-12-25T12:00:01Z","size_pct":25}]','[]',0,0);
        CREATE TABLE portfolio_batches(batch_id,snapshot_id,as_of_ms,mode,run_id,scope,expected,received,complete,summary);
        CREATE TABLE portfolio_inputs(batch_id,payload,digest);
        CREATE TABLE portfolio_decisions(batch_id,strategy_id,as_of_ms,reason,payload,decision_id);
        CREATE TABLE kv(key,value);
        CREATE TABLE trades(id,strategy_id,opened_at,closed_at,pnl_usd,status,signal_data,execution_type);
        INSERT INTO trades VALUES('t1','S1','2025-12-26T08:00:00Z','2025-12-26T12:00:00Z',2,'CLOSED','{}','live');
    """)
    c.execute("INSERT INTO schema_migrations VALUES(?,?)", (upgrade.MIGRATION, CUT))
    scope = upgrade.wallet_scope("mainnet", WALLET)
    key = identity(scope)
    batch = identity("scan", key, AT, ["S1"], "snap")
    body = json.dumps(
        dict(
            expected=["S1"],
            members={"S1": {}},
            signals={"S1": {"asset": "BTC"}},
            snapshot=dict(snapshot_id="snap", as_of_ms=AT, scope=scope),
        )
    )
    decision = dict(
        strategy_id="S1",
        decision_id="d1",
        source="scanner",
        mode="observe",
        asset="BTC",
        outcome="skipped",
        reasons=["below_minimum"],
        result_revision="R1",
        stage_pct="25",
        reference_usd="40",
        sizing_mode="fraction",
        leverage="1",
        side="long",
        timeframe="4h",
        step="0.00001",
        minimum_units="0.0001",
        reference_price="100000",
    )
    c.execute(
        "INSERT INTO portfolio_inputs VALUES(?,?,?)", (batch, body, identity(body))
    )
    c.execute(
        "INSERT INTO portfolio_batches VALUES(?,?,?,'observe','scanner',?,1,1,1,?)",
        (batch, "snap", AT, key, json.dumps({"decision_digest": identity([decision])})),
    )
    c.execute(
        "INSERT INTO portfolio_decisions VALUES(?,?,?,'below_minimum',?,'d1')",
        (batch, "S1", AT, json.dumps(decision)),
    )
    binding = dict(
        asset="BTC",
        timeframe="4h",
        leverage=1,
        execution_controls={
            "sizing_mode": "fraction",
            "risk_per_trade": 0.01,
            "stop_loss_pct": 3,
        },
    )
    monkeypatch.setattr(
        upgrade,
        "accepted_live_baseline",
        lambda *a: {
            "verified": True,
            "result_id": "R1",
            "scope": "existing_live_execution",
            "contract": binding,
        },
    )
    monkeypatch.setattr(
        upgrade,
        "execution_binding",
        lambda *a, **k: ({**binding, "result_id": "R1"}, None),
    )
    c.commit()
    try:
        yield c
    finally:
        c.close()


def report(c: sqlite3.Connection, **changes: Any) -> dict:
    account = {
        "network": "mainnet",
        "account_mode": "unified",
        "positions": [],
        "orders": [],
        "margin": "0",
        "screen_equity": "1004.395633",
        "account_tag": identity("pool-account-view", "mainnet", WALLET)[:12],
    }
    return upgrade.assessment(
        c, "mainnet", WALLET, AT + 2000, {**account, **changes}, details=True
    )


def test_migration_preserves_proof_and_tier_but_does_not_arm(
    profile: sqlite3.Connection,
) -> None:
    profile.execute("PRAGMA query_only=ON")
    a = report(profile)
    assert a == report(profile)
    assert a["matched"] == a["closed"] == 1 and a["tier_counts"] == {"25": 1}
    assert a["wallet_result_closes"] == 0
    assert a["blockers"] == [
        "unified_proof_required",
        "prior_research_review",
        "signed_handoff_required",
    ]
    assert a["activation_allowed"] is False and WALLET not in json.dumps(a)
    assert a["minimums"][0]["status"] == "meets_floor"
    assert a["minimums"][0]["units"] == "0.00012"
    assert a["minimums"][0]["first_pct"] == "25"
    assert [x["pct"] for x in a["minimums"][0]["levels"]] == ["25", "50", "75", "100"]
    assert (
        report(profile, screen_equity="600")["minimums"][0]["status"] == "higher_trial"
    )
    assert report(profile, screen_equity="600")["minimums"][0]["first_pct"] == "50"
    assert (
        "account_mode_unsupported"
        in report(profile, account_mode="portfolio")["blockers"]
    )
    assert a["proposed_trial_reviews"] == []
    assert report(profile, screen_equity="20")["minimums"][0]["status"] == "below_floor"
    assert report(profile, positions=None)["minimums"][0]["status"] == "unknown"
    assert (
        "account_mode_unsupported"
        not in report(profile, account_mode="standard")["blockers"]
    )
    assert report(profile, orders=[1])["basis_usd"] is None
    with pytest.raises(Conflict):
        report(profile, account_tag="wrong")


@pytest.mark.parametrize(
    "edit",
    [
        "UPDATE strategy_probation SET size_pct=100",
        "UPDATE strategy_probation SET state='paused'",
        "UPDATE strategy_probation SET bypassed_json='[1]'",
        "UPDATE strategies SET stage='paper'",
        "UPDATE strategy_events SET details_json='{}' WHERE id=1",
        "UPDATE strategy_events SET created_at='2026-01-01T12:00:01Z' WHERE id=2",
        "UPDATE strategy_events SET actor='system' WHERE id=1",
        "UPDATE portfolio_inputs SET payload='{}'",
        "UPDATE portfolio_batches SET complete=0",
        "UPDATE portfolio_batches SET scope='other'",
        "UPDATE strategies SET symbol='DOGE/USDT'",
        "UPDATE strategies SET id='S2'",
        "DELETE FROM schema_migrations",
        "UPDATE schema_migrations SET applied_at='2025-12-31T11:59:59Z'",
    ],
)
def test_never_inherit_a_new_changed_or_unproven_admission(
    profile: sqlite3.Connection, edit: str
) -> None:
    profile.execute(edit)
    a = report(profile)
    assert not a["matched"] and not a["activation_allowed"]
    assert not a["minimums"]


def test_same_strategy_does_not_carry_to_another_account_or_result(
    profile: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not upgrade.inventory(profile, "testnet", WALLET, AT + 2000)["matched"]
    assert not upgrade.inventory(profile, "mainnet", "0x" + "2" * 40, AT + 2000)[
        "matched"
    ]
    monkeypatch.setattr(
        upgrade, "execution_binding", lambda *a, **kw: ({}, "implementation changed")
    )
    assert report(profile)["reviews"] == [
        {"strategy": "S1", "reason": "contract_changed"}
    ]


def test_new_strategy_never_borrows_the_existing_accounts_review(
    profile: sqlite3.Connection,
) -> None:
    profile.execute(
        "INSERT INTO strategies SELECT 'S2',stage,status,'ETH/USDT',timeframe,stage_changed_at FROM strategies"
    )
    a = report(profile)
    assert (a["strategy_count"], a["matched"], a["market_count"]) == (2, 1, 2)
    assert a["reviews"] == [{"strategy": "S2", "reason": "new_strategy"}]
    assert "select_pilot_market" in a["blockers"]
    profile.execute(
        "UPDATE portfolio_decisions SET payload=replace(payload,'100000','1')"
    )
    assert report(profile)["minimums"][0]["status"] == "unknown"


def test_no_carry_from_preview_alone(profile: sqlite3.Connection) -> None:
    profile.execute("DELETE FROM schema_migrations")
    assert not report(profile)["matched"]
    a = upgrade.inventory(
        profile, "mainnet", WALLET, AT + 2000, basis=D("150"), preview=True
    )
    assert a["matched"] == 1 and a["preview"] and not a["activation_allowed"]


def test_prior_evidence_binds_signed_trial_to_account_source_and_tier(
    profile: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace as NS
    from forven.portfolio.ownership import Account
    from forven.util import params_fingerprint

    c = profile
    c.execute("""CREATE TABLE backtest_results(result_id,strategy_id,result_type,created_at,
              symbol,timeframe,config_json,metrics_json,deleted_at)""")
    _, current = upgrade._admission(
        c,
        dict(c.execute("SELECT * FROM strategies").fetchone()),
        upgrade.census(c, "mainnet", WALLET, AT + 2000),
        {},
    )
    current.update(
        execution_model="shared_kernel",
        execution_identity={"runtime": "source"},
        params={"period": 12},
        engine_version=14,
    )
    approved = {k: v for k, v in current.items() if k != "result_id"}
    old = {**approved, "engine_version": 10}
    monkeypatch.setattr(upgrade, "execution_binding", lambda *a, **kw: (current, None))
    monkeypatch.setattr(
        upgrade,
        "accepted_live_baseline",
        lambda *a: dict(
            verified=True,
            scope="existing_live_execution",
            result_id="R1",
            contract=approved,
        ),
    )
    details = dict(
        force=False,
        execution_validation=dict(contract=old, verified=True, result_id="paper1"),
    )
    c.execute(
        "INSERT INTO strategy_events VALUES(0,'S1','gauntlet','paper','system','2025-12-01T00:00:00Z',?)",
        (json.dumps(details),),
    )
    cfg = dict(
        params_hash=params_fingerprint(old["params"]),
        status="succeeded",
        execution_identity=old["execution_identity"],
        engine_version=10,
        completed_at="2025-12-24T13:00:00Z",
        request=dict(strategy_id="S1", cutoff="2025-01-01"),
    )
    metrics = dict(
        verdict="PASS",
        out_of_sample=dict(total_trades=55, total_return=0.03),
        cutoff="2025-01-01",
        baseline_hurdle=dict(status="pass"),
    )
    c.execute(
        """INSERT INTO backtest_results VALUES('H1','S1','holdout','2025-12-24T12:00:00Z',
               'BTC/USDT','4h',?,?,NULL)""",
        (json.dumps(cfg), json.dumps(metrics)),
    )
    broken = {"research_settings": {"research_holdout": {"enabled": True, "roll": "manual", "cutoff": ""}}}
    c.execute("INSERT INTO kv VALUES('forven:settings', ?)", (json.dumps(broken),))
    assert report(c)["research_matched"] == 0
    assert c.execute("SELECT count(*) FROM backtest_results WHERE result_type='holdout'").fetchone()[0] == 1
    c.execute("DELETE FROM kv WHERE key='forven:settings'")
    a = report(c)
    assert a["research_matched"] == 1
    prior = a["inventory"]["prior"][0]
    assert prior["research"]["original_engine"] == 10
    assert prior["research"]["reviewed_engine"] == 14
    assert (
        "gate_revision"
        not in upgrade.inventory(c, "mainnet", WALLET, AT + 2000, preview=True)[
            "prior"
        ][0]
    )
    quarter = (D(".25"),)
    candidate = NS(
        tracking=NS(strategy="S1", asset="BTC", result="R1", source=prior["source"]),
        holdout="H1",
        template=NS(sizing_mode="fraction", strategy_cap_usd=D("100")),
        access=NS(
            gate_revision=prior["gate_revision"],
            authorized_tiers=quarter,
            normal_allowed=False,
            graduation_allowed=False,
            migrated_normal=False,
        ),
        terms=NS(tiers=quarter),
    )
    key = Account(
        network="mainnet", owner=identity("hl-owner-v1", "mainnet", WALLET)[:32]
    ).key

    def check(address: str = WALLET) -> None:
        upgrade.check_continuity(
            c,
            dict(hyperliquid_wallet=address, hyperliquid_testnet=False),
            "mainnet",
            key,
            (candidate,),
            AT + 2000,
        )

    check()
    review = upgrade.proposed(prior, key)
    assert (
        review
        and review.previous == D(".25")
        and review.tiers == (D(".25"), D(".5"), D(".75"))
    )
    candidate.access.scope = key
    candidate.access.authorized_tiers = candidate.terms.tiers = review.tiers
    with pytest.raises(Conflict):
        check()
    candidate.trial_review = review
    check()
    for field, wrong in [
        ("account", "other"),
        ("source", "other"),
        ("strategy", "S2"),
        ("ceiling_usd", D("1")),
        ("gate_revision", "prior-v1.changed"),
        ("result", "other"),
    ]:
        candidate.trial_review = review.model_copy(update={field: wrong})
        with pytest.raises(Conflict):
            check()
    for wrong_tiers in [
        (".25", "1"),
        (".25", ".75"),
        (".5", ".75"),
        (".25",),
        (".25", ".50", ".5"),
    ]:
        with pytest.raises(ValueError):
            type(review).model_validate(
                {**review.model_dump(), "tiers": tuple(map(D, wrong_tiers))}
            )
    candidate.trial_review = review
    candidate.access.graduation_allowed = candidate.access.normal_allowed = True
    with pytest.raises(Conflict):
        check()
    candidate.trial_review = review.model_copy(update={"verified_graduation": True})
    check()
    candidate.trial_review = review
    candidate.access.graduation_allowed = candidate.access.normal_allowed = False
    for lock in ("size_locked", "demotion_count"):
        c.execute(f"UPDATE strategy_probation SET {lock}=1")
        assert upgrade.proposed(report(c)["inventory"]["prior"][0], key) is None
        with pytest.raises(Conflict):
            check()
        c.execute(f"UPDATE strategy_probation SET {lock}=0")
    candidate.trial_review = None
    candidate.access.authorized_tiers = candidate.terms.tiers = quarter
    check()
    with pytest.raises(Conflict):
        check("0x" + "3" * 40)
    for obj, name, value in (
        (candidate.access, "authorized_tiers", (D(".5"),)),
        (candidate, "holdout", "other"),
        (candidate.access, "normal_allowed", True),
        (candidate.access, "graduation_allowed", True),
        (candidate.tracking, "source", "changed"),
        (candidate.access, "gate_revision", "ordinary"),
    ):
        saved = getattr(obj, name)
        setattr(obj, name, value)
        with pytest.raises(Conflict):
            check()
        setattr(obj, name, saved)
    c.execute("UPDATE trades SET pnl_usd=-8")
    with pytest.raises(Conflict):
        check()
    c.execute("UPDATE strategy_probation SET state='paused'")
    with pytest.raises(Conflict):
        check()
    c.execute("UPDATE strategy_probation SET state='active'")
    c.execute("UPDATE backtest_results SET metrics_json='{}'")
    assert not report(c)["research_matched"]
    assert "gate_revision" not in report(c)["inventory"]["prior"][0]
    with pytest.raises(Conflict):
        check()
