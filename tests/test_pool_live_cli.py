"""Public/offline commands and explicit isolated bootstrap of private service directories."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from forven.exchange.pool_live import (
    authority,
    cli,
    controls,
    custody,
    readiness,
    relay,
    supervisor,
)
from forven.portfolio.ledger import Conflict
from tests.pool_private import BUILD
from tests.pool_service import Service, copy


@pytest.fixture
def sample(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Service:
    s = Service(tmp_path, monkeypatch)
    custody.publish(tmp_path / "trust", s.trust)
    custody.publish(tmp_path / "approval", s.approved)
    monkeypatch.setattr(authority, "build_id", lambda: BUILD)
    monkeypatch.setattr(readiness, "utc_ms", s.v.clock)
    monkeypatch.setattr(cli, "utc_ms", s.v.clock)
    monkeypatch.setattr(
        cli, "tls_client", lambda: pytest.fail("unrequested network access")
    )
    return s


def test_default_and_truncated_command_never_connect(
    sample: Service, capsys: pytest.CaptureFixture, tmp_path: Path
) -> None:
    assert cli.main([]) == 2
    report = json.loads(capsys.readouterr().out)
    assert (
        report["reason"] == "external_trust_required"
        and not report["activation_allowed"]
        and not report["venue_contacted"]
    )
    assert cli.main(["check", "--trust", str(tmp_path / "trust")]) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "reviewed_packet_required"
    with pytest.raises(SystemExit):
        cli.main(["supervise", "--network", "mainnet"])
    assert not sample.v.posts


def test_public_only_bootstrap_and_irreversible_init(
    sample: Service, tmp_path: Path
) -> None:
    loc = tmp_path / "private"
    anchor = tmp_path / "separate"
    arg = [
        "init",
        "--role",
        "signer",
        "--root",
        str(loc),
        "--anchor",
        str(anchor),
        "--trust",
        str(tmp_path / "trust"),
    ]
    assert cli.main(arg) == 0
    assert cli.main(arg) == 2
    assert not (loc / "agent.key").exists()
    with (
        sqlite3.connect(loc / "ledger.sqlite") as c,
        sqlite3.connect(anchor / "fence.sqlite") as f,
    ):
        assert custody.load_json(loc / "service.json") == {
            "role": "signer",
            "trust": sample.trust.key,
        }
        assert not c.execute("SELECT * FROM pool_owners").fetchall()
        assert f.execute("SELECT sequence FROM fence").fetchall() == [(0,)]
    with pytest.raises(Conflict):
        cli.initialize(
            tmp_path / "nested", sample.trust, "signer", tmp_path / "nested" / "fence"
        )
    args = [
        "supervise",
        "--root",
        str(loc),
        "--trust",
        str(tmp_path / "trust"),
        "--approval",
        str(tmp_path / "approval"),
        "--account",
        sample.m.proposal.account,
        "--network",
        "testnet",
        "--anchor",
        str(anchor),
        "--accept-packet",
    ]
    assert cli.main(args + ["other"]) == 2
    assert cli.main(args + [sample.session.key]) == 2
    assert not sample.v.posts


def test_current_status_verified_without_releasing_or_contacting_venue(
    sample: Service, tmp_path: Path
) -> None:
    l = sample
    l.ready()
    view = l.projection()
    custody.publish(tmp_path / "published", view)
    files = [tmp_path / "trust", tmp_path / "approval", tmp_path / "published"]
    first = readiness.preflight(*files)
    assert first["packet_verified"] and first["checks"]["guardian"] == "verified"
    assert not first["activation_allowed"] and not first["venue_contacted"]
    assert first["checks"]["venue_handoff"] == "observed"
    watch = tmp_path / "watch"
    custody.publish(watch, l.session.read_watch())
    assert first["status"] == "blocked" and first["checks"]["watchdog"] == "held"
    assert readiness.preflight(*files, watch)["status"] == "monitored"
    v = view.view

    def check(hold: str, **fields: object) -> None:
        adjusted = v.model_copy(update=fields)
        proof = view.model_copy(
            update={
                "view": adjusted,
                "seal": l.seal("display", adjusted.key, l.now, l.now + 4900),
            }
        )
        custody.publish(tmp_path / "published", proof)
        result = readiness.preflight(*files, watch)
        assert result["status"] == "blocked" and result["checks"][hold] == "held"

    check("watchdog", watch_until_ms=l.now)
    check("protection", markets=(v.markets[0].model_copy(update={"stop": None}),))
    check(
        "protection",
        markets=(v.markets[0].model_copy(update={"confirmation_ms": l.now - 60000}),),
    )
    check("venue_handoff", outstanding_funding=1)
    check("venue_handoff", due_count=1)
    check("venue_handoff", feed_current=False)
    bad = view.model_copy(update={"view": view.view.model_copy(update={"equity": 1})})
    custody.publish(tmp_path / "published", bad)
    assert readiness.preflight(*files)["reason"] == "approval_signature_invalid"
    custody.publish(tmp_path / "published", view)
    l.v.now += 5000
    assert readiness.preflight(*files)["status"] == "blocked"


def test_bound_command_via_local_operator(sample: Service, tmp_path: Path) -> None:
    l = sample
    l.connect()
    l.run(61000)
    l.projection()
    loc = tmp_path / "op"
    cli.initialize(loc, l.trust, "operator")
    copy(l.broker, "public", relay.Spool(loc))
    key = loc / "operator.key"
    key.write_text(l.principals["operator"].private_bytes_raw().hex())
    key.chmod(0o400)
    args = [
        "command",
        "arm",
        "--root",
        str(loc),
        "--trust",
        str(tmp_path / "trust"),
        "--approval",
        str(tmp_path / "approval"),
        "--account",
        l.m.proposal.account,
        "--reason",
        "reviewed",
        "--confirm",
    ]
    assert cli.main(args + ["yes"]) == 2
    assert not (loc / "out" / "command.json").exists()
    assert cli.main(args + ["GO LIVE"]) == 0
    assert not (l.vault.inbox / "command.json").exists()
    copy(relay.Spool(loc), "command", l.vault)
    l.run()
    assert l.driver.result == "arm"
    assert controls.state(l.c, l.m.proposal.account)["prior_state"] == "paused"
    assert not l.v.posts


def test_no_credential_echo_and_new_public_record(
    tmp_path: Path, sample: Service, capsys: pytest.CaptureFixture
) -> None:
    path = tmp_path / "malformed"
    path.write_text('{"unknown":"restricted-value"}')
    assert cli.main(["check", "--trust", str(path)]) == 2
    result = capsys.readouterr()
    assert "restricted-value" not in result.out + result.err
    assert "unverified_input" in result.out
    assert supervisor.interlock(sample.vault.root) == "running"
    (sample.vault.root / "REDUCE_ONLY").touch()
    assert supervisor.interlock(sample.vault.root) == "reduce_only"
    (sample.vault.root / "HALT").touch()
    assert supervisor.interlock(sample.vault.root) == "halted"
