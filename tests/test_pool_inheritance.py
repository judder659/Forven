"""A balance change is not a new strategy and an old label confers no rights."""

from __future__ import annotations

from decimal import Decimal as D
from typing import Any

import pytest

from forven.live_pool import admit
from forven.portfolio import pool_engine as engine
from forven.portfolio import pool_lifecycle as life
from forven.portfolio import pool_rollout as roll
from forven.portfolio.examples import T
from forven.portfolio.ledger import Conflict
from forven.portfolio.ownership import authorize
from forven.portfolio.pool_inheritance import History, census, inherit
from forven.portfolio.pool_paper import Prerequisites
from tests.pool_book import book
from tests.pool_fixtures import make_batch
from tests.pool_release import ACTOR, approved, control, proposal, switch
from tests.test_pool_lifecycle import _cycle


def proof(a: life.Access, **changes: Any) -> History:
    return History(
        **{
            "scope": a.scope,
            "binding": a.binding,
            "legacy_mandate": "prior-policy",
            "first_enrollment_ms": T - 30000,
            "reviewed_ms": T - 505,
            "through_ms": T - 510,
            "review_expires_ms": T,
            "reviewer": "independent-test",
            "tier": "1",
            "drawdown_usd": 100,
            "ceiling_usd": 100000,
            "stage_attestation": "incumbent-check",
            "ledger_source": "historical-cursor",
            "matched": True,
            "complete": True,
            "settled": (
                _cycle(a, -20000, gross_return="-.0007"),
                _cycle(a, -10000, gross_return=".0001"),
            ),
            **changes,
        }
    )


def gate() -> Prerequisites:
    return Prerequisites(
        blockers=(),
        fit="trial",
        backtest_coverage=2,
        matching_cost_trades=0,
        paper_coverage=None,
        min_cost_multiple=2,
        min_paper_alternative=10,
        current_policy_pass=True,
        sealed="pass",
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"complete": False},
        {"scope": "other"},
        {"settled": ()},
        {"binding": "stale"},
        {"reviewer": ACTOR},
        {"matched": False},
        {"tier": D(".25")},
        {"review_expires_ms": T - 500},
    ],
)
def test_legacy_label_or_incomplete_review_is_held(changes: dict[str, Any]) -> None:
    b, s = make_batch(equity="2000", stage="select", cap=".01")
    c, w, rights = book(b, s, enroll_now=False)
    a = rights["S1"].model_copy(update={"migrated_normal": True})
    prior = proof(a, **changes)
    req = approved(c, w, "inherit", a.binding, (prior, a, gate()), T - 500)
    with pytest.raises(Conflict, match="inheritance_unproven"):
        inherit(c, w, req, ACTOR, a, prior, gate(), T - 500)
    assert life.get(c, w.account, "S1") is None
    assert not c.execute("SELECT 1 FROM pool_cycles").fetchone()


def test_inheritance_preserves_history_ceiling_and_no_pilot_credit() -> None:
    b, s = make_batch(equity="2000", stage="select", cap=".01")
    c, w, rights = book(b, s, enroll_now=False)
    a = rights["S1"].model_copy(update={"migrated_normal": True})
    prior = proof(a)
    req = approved(c, w, "inherit", a.binding, (prior, a, gate()), T - 500)
    receipt = inherit(c, w, req, ACTOR, a, prior, gate(), T - 500)
    assert receipt == inherit(c, w, req, ACTOR, a, prior, gate(), T - 500)
    state = life.get(c, w.account, "S1")
    assert (
        state.inherited_from == prior.key
        and state.stage == "normal"
        and state.total_r == -1
    )
    assert state.inherited_ceiling_usd == 100000 and state.credited == 0
    assert life.gross_history(c, w.account, state, T - 12000) == (D("-.0007"),)
    p = proposal(w, b, s, rights)
    switch(c, w, b, p)
    control(c, w, b, "resume", T - 1)
    assert roll.cycles(c, p, T) == 0
    adjusted, terms = engine.prepare(c, w, b, s, rights, p, T)
    (normal,) = admit(adjusted, terms)
    assert normal.fit.selected.tier == 1 and normal.status == "accepted"
    assert not c.execute("SELECT 1 FROM pool_orders").fetchone()


def test_inherited_trial_pin_survives_a_top_up_and_withdrawal() -> None:
    b, s = make_batch(equity="2000", stage="select", cap=".01")
    c, w, rights = book(b, s, enroll_now=False)
    a = rights["S1"]
    prior = proof(a, tier=".25")
    req = approved(c, w, "inherit", a.binding, (prior, a, gate()), T - 500)
    inherit(c, w, req, ACTOR, a, prior, gate(), T - 500)
    original = c.total_changes
    fits = census(c, w.account, b, s, tuple(map(D, ["2000", "1000", "4000", "20"])))
    assert fits[0].selected == fits[2].selected == D(".25")
    assert fits[1].normal and fits[1].smaller and fits[1].selected is None
    assert fits[1].reasons == ("pinned_tier_unavailable",)
    assert fits[3].status == "neither"
    (missing,) = census(
        c, w.account, b, s.model_copy(update={"requests": {}}), (D(2000),)
    )
    assert missing.status == "unknown" and missing.normal is None
    assert c.total_changes == original and life.get(c, w.account, "S1").pinned == D(
        ".25"
    )


def test_one_missing_permission_leaves_all_room_to_other_candidates() -> None:
    b, s = make_batch(
        equity="8000",
        signals=(("A", "BTC", "long"), ("B", "BTC", "long")),
        stage="select",
        cap=".01",
    )
    c, w, rights = book(b, s)
    p = proposal(w, b, s, rights)
    switch(c, w, b, p)
    control(c, w, b, "resume", T - 1)
    first = admit(b, s)[0].strategy
    del rights[first]
    # An input claiming normal size must not get it.
    terms = {
        key: t.model_copy(update={"stage": "normal"}) for key, t in s.requests.items()
    }
    chosen, approved_settings = engine.prepare(
        c, w, b, s.model_copy(update={"requests": terms}), rights, p, T
    )
    denied, accepted = admit(chosen, approved_settings)
    assert (
        denied.reasons == ("missing_strategy_authority",) and not accepted.competitors
    )
    assert accepted.status == "accepted" and accepted.fit.selected.tier == D(".25")


@pytest.mark.parametrize("right,enabled", [(True, True), (False, True), (True, False)])
def test_demotion_requires_both_rights_and_preserves_holds(
    right: bool, enabled: bool
) -> None:
    b, s = make_batch(equity="2000", stage="select", cap=".01")
    c, w, access = book(b, s)
    p = proposal(w, b, s, access, automatic_demotion=enabled)
    switch(c, w, b, p)
    control(c, w, b, "resume", T - 1)
    a = access["S1"].model_copy(
        update={"demotion_allowed": right, "entry_allowed": False}
    )
    life.settle(c, w, "S1", _cycle(a, 1, "-5"), T + 1)
    engine.govern(c, w, p, {"S1": a}, T + 2)
    state = life.get(c, w.account, "S1")
    assert (state.stage == "paper") == bool(right and enabled)
    assert "loss_five_r" in state.holds and state.total_r == -5
    assert authorize(c, w, T + 2)["state"] == "running"
    with pytest.raises(Conflict, match="lifecycle_hold"):
        life.require(c, w, "S1", access["S1"], T + 2)
