"""In-process rehearsal on disposable records. No login or transport is available here."""

from dataclasses import replace

import pytest

from forven import agent_billing, agent_context, db
from forven.research_missions import review_route as route, review_state, reviews, worker
from forven.research_missions.models import MissionError
from tests.test_research_finding_evidence import _read
from tests.test_research_reviews import _command, _id
from tests.test_research_reviews import original as original
from tests.test_research_reviews import profile as profile
from tests.test_skeptic_service import NEGATIVE, _candidate


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("socket.socket.connect", lambda *a: pytest.fail("Network forbidden"))


def test_subscription_bound_and_reconciled_once(original: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def infer(packet: dict, timeout: float) -> route.Completion:
        calls.append(packet["source"])
        return route.Completion(NEGATIVE, 1021, 31)

    candidate = replace(_candidate(original, infer), oauth_rehearsal=True)
    eid = _id(original)
    with route.qualification(candidate):
        current = review_state.detail(eid)
        assert current["terms"] == route.OAUTH_TERMS
        cap = current["terms"]["max_cost_microusd"]
        assert cap == 8064
        with pytest.raises(MissionError):
            reviews.execute(eid, _command(current))
        reviews.execute(eid, _command(current, max_cost_microusd=cap))
        with monkeypatch.context() as patch:
            def stop(*args: object) -> None:
                raise RuntimeError("interrupt before settlement")

            patch.setattr(agent_billing, "settle_call", stop)
            assert worker.process_one()
        held = review_state.detail(eid)
        assert not held["review"]["summary"] and held["review"]["usage"]["pending_microusd"] == cap
        decision = _command(held, action="reconcile", max_cost_microusd=cap)
        done = reviews.execute(eid, decision)
        assert done == reviews.execute(eid, decision) and not done["eligible"]
        assert done["review"]["usage"]["cost_microusd"] == 2352
        assert done["review"]["usage"]["tokens"] == 1052
        assert "subscription reviewer" in done["review"]["summary"]
        with db.get_db() as conn:
            row = conn.execute("SELECT * FROM research_reservations WHERE route=?", (route.OAUTH_TERMS["provider"],)).fetchone()
            assert route.verified_receipt(row)
            assert row["provenance"] == "subscription_estimate"
            assert not route.verified_receipt(dict(row, provenance="verified_free"))
            assert not route.verified_receipt(dict(row, settled_microusd=0))
        history = _read(original)
    assert not route.verified_receipt(row)
    assert review_state.detail(eid)["terms"] == route.OAUTH_TERMS
    assert _read(original) == history and history["holds"] and calls == ["synthetic"]
    with pytest.raises(agent_context.BillingHold):
        agent_billing.reserve_call(route.OAUTH_TERMS["provider"], route.OAUTH_TERMS["model"],
                                   agent_id="brain", task_id=0, token="")


def test_price_drift_prevents_rehearsal(original: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = replace(_candidate(original, lambda *_: pytest.fail("unavailable")), oauth_rehearsal=True)
    monkeypatch.setattr("forven.cost_pricing.resolve_rate", lambda *args: (1.0, 1.0))
    with route.qualification(candidate):
        assert "request" not in review_state.detail(_id(original))["allowed_actions"]
