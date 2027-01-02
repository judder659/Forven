"""Initial feasibility never changes the account or constitutes an entry decision."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from forven.exchange.pool_live import (
    authority,
    capacity,
    cli,
    controls,
    custody,
    signals,
)
from forven.portfolio.ledger import Conflict
from tests.pool_pilot import Pilot
from tests.pool_private import BUILD
from tests.pool_service import posix_custody
from tests.test_pool_live_consent import Small
from tests.test_pool_live_offsets import Pair


@pytest.fixture(autouse=True)
def pool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")


@pytest.mark.parametrize(
    "equity,cls,result",
    [
        (20, Pilot, "paper"),
        (250, Pilot, "paper"),
        (2_000, Small, "normal_only"),
        (2_000, Pilot, "trial"),
        (10_000, Pilot, "trial"),
    ],
)
def test_reprice_reviewed_templates_at_every_balance(
    equity: int, cls: type[Pilot], result: str
) -> None:
    l = cls()
    l.v.equity = Decimal(equity)
    view = l.runner.inspect().view
    table = capacity.survey(l.m, view)
    assert not table.activation_allowed
    row = table.directions[0]
    assert row.eligibility == result
    assert row.fit.normal and len(row.fit.trials) == 3
    if equity == 20:
        assert (
            row.fit.normal.notional == 3
            and "minimum_entry" in row.holds
            and not row.fit.selected
        )
    if equity == 2000:
        assert table.eligible() == {"example": result}
        if cls is Small:
            assert row.fit.normal.notional == 13 and not row.fit.selected
    else:
        with pytest.raises(Conflict, match="initial_account_held"):
            table.eligible()
    assert not l.v.posts and not l.c.execute("SELECT 1 FROM pool_lifecycle").fetchone()


def test_survey_handles_separate_notional_and_exchange_leverage() -> None:
    l = Pair()
    v = l.runner.inspect().view
    both = capacity.survey(l.m, v)
    assert both.eligible() == {"alpha": "trial", "beta": "trial"}
    assert [x.side for x in both.directions] == ["long", "short"]
    assert l.v.level == 1 and [c.template.leverage for c in l.m.cohort] == [1, 2]
    cap = v.capacity["BTC"].model_copy(update={"short_usd": Decimal("1")})
    bad = capacity.survey(l.m, v.model_copy(update={"capacity": {"BTC": cap}}))
    assert bad.directions[1].holds == ("venue_margin_limit",)
    with pytest.raises(Conflict, match="initial_size_unavailable"):
        bad.eligible()
    assert not l.v.posts


def test_approval_cannot_arm_a_cohort_too_small_to_trade() -> None:
    l = Pilot()
    s = l.session
    assert signals.enroll(s, l.paper()).qualified
    first = l.runner.once()
    controls.checkpoint(s, first.cut)
    l.tick(61000)
    # Even if the approved balance is still in range, a shallower book
    # can make the strategy infeasible. No resizing or paper override.
    l.v.changes["l2Book"] = lambda rec: {
        **rec,
        "levels": [rec["levels"][0], [{"px": "100001", "sz": "0.00001"}]],
    }
    second = l.runner.once()
    with pytest.raises(Conflict, match="initial_size_unavailable"):
        controls.execute(s, l.command("arm"), second.cut)
    assert not l.v.posts and controls.state(l.c, s.p.account)["prior_state"] == "paused"


@posix_custody
def test_inspect_exports_scoped_redacted_observation_and_replays_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    l = Pilot()
    m = l.m
    custody.publish(tmp_path / "trust", l.trust)
    custody.publish(tmp_path / "mandate", m)
    records = tmp_path / "reports"
    records.mkdir(mode=0o700)
    monkeypatch.setattr(authority, "build_id", lambda: BUILD)
    monkeypatch.setattr(cli, "utc_ms", l.v.clock)
    monkeypatch.setattr(cli, "tls_client", lambda: l.v.client)
    common = [
        "--trust",
        str(tmp_path / "trust"),
        "--mandate",
        str(tmp_path / "mandate"),
        "--records",
        str(records),
    ]
    assert (
        cli.main(
            [
                "inspect",
                *common,
                "--read-only",
                "--network",
                "testnet",
                "--account",
                m.proposal.account,
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["capacity"]["directions"][0]["eligibility"] == "trial"
    assert not l.v.posts and l.v.logs
    for f in records.iterdir():
        text = f.read_text()
        assert l.target.owner not in text and l.target.agent not in text
    monkeypatch.setattr(cli, "tls_client", lambda: pytest.fail("unexpected connection"))
    assert cli.main(["capacity", *common]) == 0
    assert json.loads(capsys.readouterr().out) == result["capacity"]
