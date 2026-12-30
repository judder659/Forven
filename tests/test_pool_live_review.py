"""Separate local reviewer and operator processes. No arm or submission."""

from __future__ import annotations

import json
import hashlib
import sqlite3
from pathlib import Path
import pytest
from forven.exchange.pool_live import (
    authority as auth,
    artifacts,
    cli,
    custody,
    feed,
    forward,
    review,
    relay,
)
from forven.portfolio.models import Frozen, identity
from tests.pool_private import BUILD
from tests.pool_service import Service, copy
from tests.test_pool_live_forward import DECLARED, START, obs, study, pulse, sources


@pytest.fixture
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Service:
    l = Service(tmp_path, monkeypatch)
    custody.publish(tmp_path / "trust", l.trust)
    monkeypatch.setattr(auth, "build_id", lambda: BUILD)
    monkeypatch.setattr(cli, "utc_ms", l.v.clock)
    monkeypatch.setattr(
        cli, "tls_client", lambda: pytest.fail("offline review opened a socket")
    )
    for role in ("reviewer", "operator", "scanner", "recorder"):
        loc = tmp_path / role
        cli.initialize(loc, l.trust, role)
        if role == "scanner":
            continue
        name = "observer" if role == "recorder" else role
        key = loc / (name + ".key")
        key.write_text(l.principals[name].private_bytes_raw().hex())
        key.chmod(0o400)
    return l


def sign(
    l: Service,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
    purpose: auth.Purpose,
    doc: Frozen,
) -> Path:
    custody.publish(tmp_path / "proposal", doc)
    args = [
        purpose,
        "--document",
        str(tmp_path / "proposal"),
        "--trust",
        str(tmp_path / "trust"),
    ]
    if purpose in ("review", "mandate"):
        assert cli.main(["examine", *args]) == 2
        args.extend(["--records", str(tmp_path / "records")])
    capsys.readouterr()
    assert cli.main(["examine", *args]) == 0
    facts = json.loads(capsys.readouterr().out)
    assert not facts["activation_allowed"] and facts["document"] == identity(doc)
    assert facts["role"] == auth.ROLE[purpose] and facts["network"] == "testnet"
    role = tmp_path / facts["role"]
    wrong = tmp_path / ("operator" if facts["role"] == "reviewer" else "reviewer")

    def issue(place: Path, digest: str) -> int:
        return cli.main(
            [
                "sign",
                *args,
                "--root",
                str(place),
                "--confirm-document",
                digest,
                "--account",
                l.m.proposal.account,
            ]
        )

    assert issue(wrong, facts["document"]) == 2
    assert issue(role, "x") == 2
    capsys.readouterr()
    assert issue(role, facts["document"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert not result["delivered"] and not result["activation_allowed"]
    assert not l.v.posts and not l.v.logs
    return role / "out" / (result["signed"] + ".json")


def dossier(l: Service, path: Path) -> artifacts.Dossier:
    path.mkdir(mode=0o700)
    p = l.approved.packet
    m, pilot = p.mandate, p.mandate.proposal
    c = p.certification
    # A private simulated read, produced at the census check and retained
    # separately from the reviewer's interpretation.
    now = l.v.now
    l.v.now = c.checked_ms
    view = l.v.collector.observe({}, (), c.checked_ms - 65000).view
    l.v.now = now
    l.v.logs.clear()
    custody.publish(path / "account.json", view)

    def record(label: str) -> artifacts.Finding:
        raw = ("synthetic test receipt " + label).encode()
        digest = hashlib.sha256(raw).hexdigest()
        loc = path / (digest + ".receipt")
        loc.write_bytes(raw)
        loc.chmod(0o600)
        return artifacts.Finding(
            sha256=digest, reference=label, observed_ms=c.checked_ms, passed=True
        )

    manifest = identity("synthetic_manifest")
    d = artifacts.Dossier(
        network=pilot.network,
        account=pilot.account,
        deployment=m.deployment,
        build=pilot.build,
        release=pilot.key,
        design=m.design,
        agent=m.agent,
        study=p.study.key,
        checked_ms=c.checked_ms,
        reviewed_ms=p.evidence.reviewed_ms,
        expires_ms=c.expires_ms,
        census=artifacts.Census(
            versions=pilot.bindings,
            excluded={},
            eligible={k: "trial" for k in pilot.bindings},
            report_versions={x.tracking.strategy: x.report_version for x in m.cohort},
            economic_legs=0,
            carry=0,
            open_orders=0,
            unknown_effects=0,
            venue_flat=True,
        ),
        recovery=artifacts.Restoration(
            remote_destination=identity("synthetic_destination"),
            sent_manifest=manifest,
            received_manifest=manifest,
            restored_manifest=manifest,
            key_verified=True,
            profile_complete=True,
            sqlite_integrity=True,
            foreign_keys=True,
            wal_recovered=True,
            journal_replayed=True,
            offline=True,
            signer_disabled=True,
            rollback_compatible=True,
        ),
        evidence={k: record(k) for k in artifacts.COMMON},
        venues={
            asset: {k: record(k) for k in checks} for asset, checks in c.routes.items()
        },
        unresolved=(),
        unexplained=0,
        unauthorized=0,
        duplicates=0,
        missed_stops=0,
        mismatches=0,
    )
    custody.publish(path / "dossier.json", d)
    return d


def report(l: Service) -> forward.Report:
    p = l.approved.packet
    return forward.Report(
        declaration=p.declaration,
        registration=p.registration,
        observed=p.observed,
        study=p.study,
    )


def test_signed_review_to_handoff(
    service: Service, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    l = service
    dossier(l, tmp_path / "records")
    custody.publish(tmp_path / "mandate", l.m)
    custody.publish(tmp_path / "report", report(l))
    capsys.readouterr()
    assert (
        cli.main(
            [
                "prepare",
                "--trust",
                str(tmp_path / "trust"),
                "--records",
                str(tmp_path / "records"),
                "--report",
                str(tmp_path / "report"),
                "--mandate",
                str(tmp_path / "mandate"),
                "--root",
                str(tmp_path / "reviewer"),
            ]
        )
        == 0
    )
    summary = json.loads(capsys.readouterr().out)
    h = relay.document(tmp_path / "reviewer/out/handoff.json", review.Handoff)
    assert identity(h) == summary["document"] and not summary["activation_allowed"]
    p = h.packet()
    assert p.key == summary["packet"]
    first = sign(l, tmp_path, capsys, "review", h)
    v = relay.document(first, auth.Reviewed)
    assert v.packet.key == p.key
    l.v.now += 1
    final = sign(l, tmp_path, capsys, "mandate", v)
    a = relay.document(final, auth.Approved)
    a.check(l.trust, BUILD, l.now)
    assert a.packet == p
    bad = a.model_copy(
        update={
            "packet": p.model_copy(
                update={
                    "certification": p.certification.model_copy(
                        update={"restore": identity("other")}
                    )
                }
            )
        }
    )
    with pytest.raises(ValueError):
        bad.check(l.trust, BUILD, l.now)
    assert not list(l.vault.inbox.iterdir())


def test_paper_receipt_requires_account_and_correct_role(
    service: Service, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    l = service
    paper = l.paper().paper
    p = review.PaperReview(
        mandate=l.m,
        prefix=relay.PaperPrefix(
            design=l.m.design,
            binding=paper.binding,
            samples=paper.samples,
            through_ms=l.now,
            fit="trial",
        ),
    )
    file = sign(l, tmp_path, capsys, "paper", p)
    tape = relay.document(file, relay.ContinuingPaper)
    assert not tape.tail and tape.prefix == p.prefix
    tape.review.check(l.trust, "paper", p.prefix.key, l.now)
    assert file.name == "paper-" + p.prefix.binding + ".json"


def test_prospective_scanner_and_recorder(
    service: Service,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    l = service
    d = study(l).design
    first = obs(l, d, 0)
    l.v.now = DECLARED + 5
    registration = sign(l, tmp_path, capsys, "register", d)
    actual = relay.document(registration, forward.Registered)
    assert actual.verify(l.trust, BUILD) == d.protocol()
    recorder = relay.Spool(tmp_path / "recorder")
    scanner = relay.Spool(tmp_path / "scanner")
    args = [
        "--once",
        "--study",
        str(registration),
        "--trust",
        str(tmp_path / "trust"),
        "--root",
    ]
    r = ["record", *args, str(recorder.root)]
    from forven import db

    profile = tmp_path / "paper.sqlite"
    profile.touch()
    monkeypatch.setattr(db, "FORVEN_DB", profile)
    monkeypatch.setenv("FORVEN_EXECUTION_MODE", "paper")
    s = ["scanner", *args, str(scanner.root), "--profile-db", str(profile)]
    assert cli.main(r) == 0
    at = d.comparison.expected_scans[0]
    l.v.now = first.reading.observed_ms
    calls = []

    def observe(*args: object, **kwargs: object) -> feed.Reading:
        calls.append(kwargs)
        return first.reading

    monkeypatch.setattr(feed, "sample", observe)
    with monkeypatch.context() as restricted:
        restricted.setenv("FORVEN_HL_CREDS_PATH", "unexpected")
        assert cli.main(s) == 2 and not calls
    with monkeypatch.context() as restricted:
        restricted.setenv("FORVEN_EXECUTION_MODE", "live")
        assert cli.main(s) == 2 and not calls
    wrong = tmp_path / "wrong.sqlite"
    wrong.touch()
    assert cli.main([*s[:-1], str(wrong)]) == 2 and not calls
    assert cli.main(s) == 0 and cli.main(s) == 0 and len(calls) == 1
    assert calls[0]["review_all"]
    custody.publish(recorder.inbox / ("scan-" + str(at) + ".json"), sources(l, d, 0)[1])
    l.v.now = first.receipt.observed_ms
    assert cli.main(r) == 0
    copy(scanner, "reading-" + str(at), recorder)
    assert cli.main(r) == 0
    with sqlite3.connect(recorder.root / "campaign.sqlite", isolation_level=None) as db:
        q = forward.Recorder(db, l.trust, actual, BUILD, l.principals["observer"])
        assert q.status()["observed"] == 1
        l.v.now = START + 55000
        custody.publish(recorder.inbox / "health.json", pulse(q, l.now))
        assert cli.main(r) == 0
        assert q.status()["last_monitor_ms"] == l.now
        assert cli.main(["score", *args[1:], str(recorder.root)]) == 2
        assert not (recorder.out / "report.json").exists()
        l.v.now += 61000
        assert cli.main(r) == 2
    assert not l.v.posts and not l.v.logs


def test_files_must_still_match_before_signing(
    service: Service, tmp_path: Path
) -> None:
    l = service
    path = tmp_path / "records"
    d = dossier(l, path)
    r = report(l)
    p = artifacts.assemble(path, l.trust, l.m, r, BUILD, l.now)
    h = review.Handoff(
        mandate=l.m, report=r, certification=p.certification, evidence=p.evidence
    )
    review.inspect("review", h, l.trust, BUILD, l.now, records=path)

    def issue() -> None:
        review.sign(
            relay.Spool(tmp_path / "reviewer"),
            l.trust,
            BUILD,
            "review",
            h,
            l.now,
            confirm=identity(h),
            account=l.m.proposal.account,
            records=path,
        )

    b = d.recovery.model_copy(update={"remote_destination": identity("other")})
    custody.publish(path / "dossier.json", d.model_copy(update={"recovery": b}))
    with pytest.raises(ValueError, match="evidence_bundle_changed"):
        issue()
    custody.publish(path / "dossier.json", d)
    f = path / (d.evidence["restore"].sha256 + ".receipt")
    f.write_bytes(b"amended")
    with pytest.raises(ValueError, match="evidence_bytes_changed"):
        issue()
    f.unlink()
    with pytest.raises(ValueError, match="evidence_file_unavailable"):
        issue()
    assert not l.v.posts and not l.v.logs


@pytest.mark.parametrize(
    "field,value,hold",
    [
        (
            "recovery.restored_manifest",
            identity("wrong backup"),
            "unverified_remote_recovery",
        ),
        ("recovery.journal_replayed", False, "unverified_remote_recovery"),
        ("recovery.offline", False, "unverified_remote_recovery"),
        ("census.open_orders", 1, "unresolved_inventory"),
        ("census.unknown_effects", 1, "unresolved_inventory"),
        ("census.report_versions", {}, "unresolved_inventory"),
        ("venues.BTC", {}, "venue_certification_missing"),
        ("evidence.inventory.passed", False, "evidence_check_incomplete"),
        ("agent", identity("other agent"), "handoff_scope_changed"),
        ("unexplained", 1, "handoff_scope_changed"),
    ],
)
def test_absent_or_failed_checks_reject_packet(
    service: Service, tmp_path: Path, field: str, value: object, hold: str
) -> None:
    l = service
    path = tmp_path / "records"
    d = dossier(l, path).model_dump()
    current = d
    *keys, key = field.split(".")
    for name in keys:
        current = current[name]
    current[key] = value
    custody.publish(path / "dossier.json", d)
    with pytest.raises(ValueError, match=hold):
        artifacts.assemble(path, l.trust, l.m, report(l), BUILD, l.now)
