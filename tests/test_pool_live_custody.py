"""The network is replaced at the transport. Authorizations use genuine disposable signatures."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from forven.exchange.pool_adapter import RecordingVenue
from forven.exchange.pool_live import authority, custody, journal
from forven.portfolio import ownership, pool_commands
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import identity
from tests.pool_private import BUILD, Lab
from tests.pool_service import posix_custody


@pytest.fixture
def lab(monkeypatch: pytest.MonkeyPatch) -> Lab:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    return Lab()


def test_off_by_default(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FORVEN_ALLOCATION_MODE")
    with pytest.raises(Conflict, match="exclusive_pool_required"):
        lab.boot()
    with pytest.raises(Conflict, match="external_signer"):
        with custody.write(lab.c):
            ownership.provision(lab.c, lab.target.account, "p", lab.now, lab.now + 1000)
    assert not lab.v.logs and not lab.v.posts


def test_signed_mandate_scope_is_exact(lab: Lab) -> None:
    original = authority.Approved.model_validate_json(lab.approved.model_dump_json())
    original.check(lab.trust, BUILD, lab.now)
    with pytest.raises(Conflict):
        original.check(lab.trust, "substituted-build", lab.now)
    with pytest.raises(Conflict, match="signature"):
        original.check(
            lab.trust.model_copy(update={"deployment": identity("elsewhere")}),
            BUILD,
            lab.now,
        )
    with pytest.raises(ValidationError):
        authority.Trust.model_validate(
            lab.trust.model_copy(update={"reviewer": lab.trust.operator})
        )
    with pytest.raises(Conflict, match="signature"):
        original.review.check(lab.trust, "mandate", original.packet.key, lab.now)
    changed = original.packet.mandate.model_copy(update={"max_fee_bps": 50})
    with pytest.raises(Conflict, match="signature"):
        original.model_copy(
            update={"packet": original.packet.model_copy(update={"mandate": changed})}
        ).check(lab.trust, BUILD, lab.now)
    with pytest.raises(Conflict, match="signature"):
        original.operator.check(
            lab.trust,
            "command",
            identity(original.packet.key, original.review),
            lab.now,
        )


@pytest.mark.parametrize(
    "patch",
    [
        {"faults": ("unmatched_fill",)},
        {"signals": ()},
        {"families": {}},
        {"benchmark_fills": 0},
        {"adverse_fills": 0},
        {"max_stop_ms": 10001},
        {"p95_latency_ms": 1001},
        {"worst_drawdown": "0.3"},
        {"shortfall_bps": 10},
        {"settled": 0},
        {"participation": 0},
        {"peak_holding_ms": 500_000_000},
    ],
)
def test_prospective_failures_block_even_with_review(
    lab: Lab, patch: dict[str, Any]
) -> None:
    packet = lab.approved.packet
    study = authority.Results.model_validate(packet.study.model_copy(update=patch))
    with pytest.raises(Conflict, match="prospective_evidence_incomplete"):
        study.check(
            packet.declaration, packet.evidence.model_copy(update={"study": study.key})
        )


def test_recompute_cost_and_sampling(lab: Lab) -> None:
    packet = lab.approved.packet
    days = tuple(d.model_copy(update={"candidate": 0}) for d in packet.study.days)
    study = packet.study.model_copy(update={"days": days})
    with pytest.raises(Conflict, match="economic_threshold_not_met"):
        study.check(
            packet.declaration, packet.evidence.model_copy(update={"study": study.key})
        )


def test_paused_boot_and_simulation_rejected(lab: Lab) -> None:
    lab.start()
    s = lab.session
    with custody.write(lab.c):
        assert ownership.authorize(lab.c, s.writer, lab.now)["state"] == "paused"
        with pytest.raises(Conflict, match="entries_paused"):
            ownership.authorize(lab.c, s.writer, lab.now, effect="open")
        with pytest.raises(Conflict, match="recording_only"):
            RecordingVenue().bind(lab.c, s.writer, "a", lab.now)
        with pytest.raises(Conflict, match="external_fence"):
            ownership.fence(lab.c, s.writer, lab.now, stopped=True)
        with pytest.raises(Conflict, match="preview_unavailable"):
            pool_commands.preview(
                lab.c,
                s.p.account,
                s.p.operator,
                "resume",
                s.p.account,
                {},
                lab.now,
                lab.now + 100,
            )
        false = ownership.Writer(s.p.account, s.p.epoch, s.writer.token)
        with pytest.raises(Conflict, match="owner_changed"):
            ownership.authorize(lab.c, false, lab.now)


def test_guardian_blocks_overlapping_and_fenced_sessions(lab: Lab) -> None:
    lab.start()
    prior = lab.session
    lab.session = lab.boot()
    lab.v.now += 1
    with pytest.raises(Conflict, match="guardian_fenced"):
        lab.renew()
    lab.v.now += custody.LEASE_MS + custody.SKEW
    lease = lab.renew()
    with pytest.raises(Conflict, match="approval_not_current"):
        prior.authority(lab.now, growth=False)
    with pytest.raises(Conflict):
        prior.accept(lease)
    lab.session.open()
    with custody.write(lab.c), pytest.raises(Conflict, match="owner_changed"):
        ownership.authorize(lab.c, prior.writer, lab.now)
    custody.revoke(lab.guard, lab.trust)
    lab.v.now += 1
    with pytest.raises(Conflict, match="guardian_fenced"):
        lab.renew()


def test_signed_live_controls_and_emergency_stop(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    prod = Lab("mainnet")
    prod.start()
    monkeypatch.delenv("FORVEN_ALLOW_MAINNET", raising=False)
    s = prod.session
    assert s.authority(prod.now, growth=False) > prod.now
    with pytest.raises(Conflict, match="live_controls_held"):
        s.authority(prod.now, growth=True)
    monkeypatch.setenv("FORVEN_ALLOW_MAINNET", "1")
    assert s.authority(prod.now, growth=True) > prod.now
    for change in (
        {"action": "paused"},
        {"blockers": ("daily_limit",)},
        {"confirmed": False},
        {"check_receipts": {}},
        {"entries_until_ms": prod.now},
    ):
        prod.v.now += 1
        prod.pulse_change = change
        with pytest.raises(Conflict, match="controls_held"):
            s.authority(prod.now, growth=True)
    prod.local = "halted"
    with pytest.raises(Conflict, match="local_interlock"):
        s.authority(prod.now, growth=False)
    assert not prod.v.posts and not prod.v.logs


def test_anchor_replay_and_rollback(lab: Lab) -> None:
    lab.start()
    c, anchor = lab.c, lab.anchor
    backup = sqlite3.connect(":memory:")
    c.backup(backup)

    def attempt(n: str) -> custody.Head:
        return journal.claim(
            c,
            anchor,
            lab.trust,
            now=lab.now,
            expires=lab.now + 500,
            digest=identity(n),
            effects=(n,),
            kind="test",
            expected=(),
            generation=0,
        )

    a, b = attempt("a"), attempt("b")
    assert b.sequence == a.sequence + 1 and b.nonce == a.nonce + 1
    with pytest.raises(Conflict, match="already_attempted"):
        attempt("a")
    assert journal.validate(c, anchor, lab.trust) == b
    with pytest.raises(Conflict, match="restore_divergence"):
        journal.validate(backup, anchor, lab.trust)
    lab.v.now += 100
    lab.renew()
    challenge = lab.session.challenge().model_copy(
        update={"head": a, "issued_ms": lab.now + 1}
    )
    with pytest.raises(Conflict, match="guardian_fenced"):
        custody.issue(
            lab.guard,
            lab.trust,
            lab.approved,
            challenge,
            lab.now + 1,
            lab.principals["guardian"],
        )


@posix_custody
def test_key_file_permissions_and_exclusion(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    key = tmp_path / "example"
    key.write_bytes(b"test")
    key.chmod(0o644)
    with pytest.raises(Conflict, match="unsafe_file"):
        custody.read_file(key, secret=True)
    key.chmod(0o400)
    assert custody.read_file(key, secret=True) == b"test"
    link = tmp_path / "link"
    link.symlink_to(key)
    with pytest.raises(OSError):
        custody.read_file(link, secret=True)
    with custody.exclusive(tmp_path):
        with (
            pytest.raises(Conflict, match="signer_in_use"),
            custody.exclusive(tmp_path),
        ):
            pytest.fail("overlapping signer")
    c = custody.database(tmp_path / "state.db", create=True)
    assert c.execute("PRAGMA foreign_keys").fetchone() == (1,)
    c.close()
