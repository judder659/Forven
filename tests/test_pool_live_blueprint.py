"""Test the no-profile, no-network study and policy compiler."""

from __future__ import annotations

from pathlib import Path
import json

import pytest

from forven.exchange.pool_live import (
    authority as auth,
    blueprint as bp,
    cli,
    custody,
    forward,
    relay,
)
from forven.portfolio.models import identity
from forven.portfolio.ledger import Conflict
from tests.pool_private import BUILD
from tests.pool_pilot import Pilot
from tests.pool_service import posix_custody
from tests.test_pool_live_forward import DECLARED, study


@pytest.fixture
def lab(monkeypatch: pytest.MonkeyPatch) -> Pilot:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    l = Pilot()
    l.v.now = DECLARED + 50
    monkeypatch.setattr(auth, "build_id", lambda: BUILD)
    monkeypatch.setattr(cli, "utc_ms", l.v.clock)
    monkeypatch.setattr(cli, "tls_client", lambda: pytest.fail("unexpected connection"))
    return l


def inputs(l: Pilot) -> bp.Blueprint:
    reg = study(l)
    m = l.m
    p = m.proposal
    plan = reg.design.comparison
    q = plan.pool
    r = reg.design.sources
    c = m.cohort[0]

    def take(src: object, cls: type) -> dict:
        return src.model_dump(include=set(cls.model_fields))

    window = bp.Window(**take(m, bp.Window), **take(p, bp.Window))
    settings = bp.StudyInputs(
        **take(q, bp.StudyInputs),
        **take(plan, bp.StudyInputs),
        **take(r, bp.StudyInputs),
        equity=plan.initial.equity_usd,
        scan_offset_ms=1000,
    )
    application = bp.Application(
        **take(c.access, bp.Application),
        terms=c.terms,
        review=l.review(),
        template=c.template,
        directions=("long",),
        paper=c.tracking.policy,
        bound_ms=c.tracking.bound_ms,
        started_ms=c.tracking.started_ms,
        drawdown_usd=c.drawdown_usd,
    )
    return bp.Blueprint(
        trust=l.trust.key,
        build=BUILD,
        window=window,
        policy=m.policy,
        limits=m.limits,
        route=m.routes[0],
        leverage=p.leverage["BTC"],
        applications=(application,),
        study=settings,
    )


@posix_custody
def test_offline_derive_scope_and_inputs(
    lab: Pilot, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    l = lab
    spec = inputs(l)
    root = tmp_path / "reviewer"
    cli.initialize(root, l.trust, "reviewer")
    custody.publish(tmp_path / "metadata", l.v.meta)
    custody.publish(tmp_path / "trust", l.trust)
    custody.publish(tmp_path / "inputs", spec)
    args = ["--trust", str(tmp_path / "trust")]
    assert (
        cli.main(
            ["scope", *args, "--metadata", str(tmp_path / "metadata"), "--coin", "BTC"]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["trust"] == l.trust.key
    assert result["account"] == l.m.proposal.account and result["agent"] == l.m.agent
    assert result["instrument"]["revision"] == l.m.routes[0].revision
    assert l.target.owner not in str(result) and l.target.agent not in str(result)
    assert (
        cli.main(
            [
                "draft",
                *args,
                "--blueprint",
                str(tmp_path / "inputs"),
                "--root",
                str(root),
            ]
        )
        == 0
    )
    info = json.loads(capsys.readouterr().out)
    d = relay.document(root / "out/design.json", forward.Design)
    m = relay.document(root / "out/mandate.json", auth.Mandate)
    d.check(l.trust, BUILD)
    assert m == d.mandate and m.proposal == l.m.proposal
    assert d.comparison.expected_scans == study(l).design.comparison.expected_scans
    assert (
        info["expected_scans"] == 60
        and info["days"] == 10
        and not info["activation_allowed"]
    )
    assert info["comparison"] == d.protocol().key
    assert (
        cli.main(
            ["examine", "register", *args, "--document", str(root / "out/design.json")]
        )
        == 0
    )
    assert not l.v.logs and not l.v.posts and not (root / "out/approval.json").exists()


def test_only_a_current_report_can_update_after_registration(lab: Pilot) -> None:
    l = lab
    b = inputs(l)
    d = bp.compile_design(b, l.trust, BUILD, l.now)
    l.v.now = b.study.standards.end_ms + 100
    a = b.applications[0]
    fresh = a.model_copy(
        update={"review": l.review().model_copy(update={"version": identity("fresh")})}
    )
    new = bp.compile_design(
        b.model_copy(update={"applications": (fresh,)}), l.trust, BUILD, l.now
    )
    assert new.mandate.cohort[0].report_version == identity("fresh")
    assert new.mandate.design == d.mandate.design and new.protocol() == d.protocol()
    changed = fresh.model_copy(update={"drawdown_usd": a.drawdown_usd + 1})
    other = bp.compile_design(
        b.model_copy(update={"applications": (changed,)}), l.trust, BUILD, l.now
    )
    assert other.protocol() != d.protocol()


def test_impossible_scopes_are_rejected_before_registration(lab: Pilot) -> None:
    l = lab
    b = inputs(l)
    for delta in ({"trust": identity("other")}, {"build": identity("other")}):
        with pytest.raises(Conflict, match="blueprint_target_changed"):
            bp.compile_design(b.model_copy(update=delta), l.trust, BUILD, l.now)
    with pytest.raises(Conflict, match="insufficient_study_opportunities"):
        bp.compile_design(
            b.model_copy(
                update={"study": b.study.model_copy(update={"min_families": 2})}
            ),
            l.trust,
            BUILD,
            l.now,
        )
    with pytest.raises(Conflict, match="invalid_scan_delay"):
        bp.calendar(l.m, b.study.standards, l.m.max_scan_age_ms)
    with pytest.raises(Conflict, match="cohort_outside_mandate"):
        bp.compile_design(b.model_copy(update={"leverage": 2}), l.trust, BUILD, l.now)


@posix_custody
def test_screen_discloses_only_the_typed_verdict(
    lab: Pilot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    from forven import db
    from forven.exchange.pool_live import feed

    l = lab
    root = tmp_path / "scanner"
    cli.initialize(root, l.trust, "scanner")
    custody.publish(tmp_path / "trust", l.trust)
    path = tmp_path / "paper.db"
    path.touch()
    monkeypatch.setattr(db, "FORVEN_DB", path)
    monkeypatch.setattr(feed, "genuine", lambda: None)
    calls = []

    def read(sid: str, clock: object) -> tuple:
        calls.append(sid)
        if sid != "example":
            raise RuntimeError("private diagnostic")
        return l.review(), {"secret": "private source"}

    monkeypatch.setattr(feed, "inspect_evidence", read)
    args = [
        "screen",
        "--root",
        str(root),
        "--trust",
        str(tmp_path / "trust"),
        "--profile-db",
        str(path),
        "--strategy",
        "example",
    ]
    monkeypatch.setenv("HL_API_SECRET", "not-a-key")
    assert cli.main(args) == 2 and not calls
    monkeypatch.delenv("HL_API_SECRET")
    assert cli.main(args + ["--strategy", "example"]) == 2 and not calls
    assert cli.main(args + ["--strategy", "other"]) == 2
    result = (root / "out/research.json").read_text()
    assert "private" not in result
    assert json.loads(result)["held"] == {"other": "unverified_input"}
    assert cli.main(args) == 0
    out = capsys.readouterr()
    assert "private" not in out.out + out.err
    assert not l.v.logs and not l.v.posts
