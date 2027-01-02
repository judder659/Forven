"""Typed, offline review actions. No network, exchange keys or generic signing command."""

from __future__ import annotations
from typing import Literal, Any
from pathlib import Path

from forven.exchange.pool_live import authority as auth, artifacts, forward, relay
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Frozen, identity
from forven.portfolio.pool_rollout import Evidence

Purpose = Literal["register", "paper", "review", "mandate"]


class Handoff(Frozen):
    """Additional operator-provided artifacts must agree with the sealed campaign."""

    mandate: auth.Mandate
    report: forward.Report
    certification: auth.Certification
    evidence: Evidence

    def packet(self) -> auth.Packet:
        return auth.Packet(
            mandate=self.mandate,
            **self.report.model_dump(),
            certification=self.certification,
            evidence=self.evidence,
        )


class PaperReview(Frozen):
    mandate: auth.Mandate
    prefix: relay.PaperPrefix


def load(purpose: Purpose, path: Path) -> Frozen:
    return relay.document(
        path,
        {
            "register": forward.Design,
            "paper": PaperReview,
            "review": Handoff,
            "mandate": auth.Reviewed,
        }[purpose],
    )


def inspect(
    purpose: Purpose,
    doc: Frozen,
    trust: auth.Trust,
    build: str,
    now: int,
    *,
    records: Path | None = None,
) -> dict[str, Any]:
    if purpose == "register" and isinstance(doc, forward.Design):
        doc.check(trust, build)
        protocol = doc.protocol()
        if not protocol.standards.declared_ms <= now < protocol.standards.evaluation_ms:
            raise Conflict("registration_too_late")
        subject = protocol.key
        m = doc.mandate
    elif purpose == "paper" and isinstance(doc, PaperReview):
        m = doc.mandate
        m.check(trust, build)
        prefix = doc.prefix
        if (
            prefix.design != m.design
            or prefix.binding not in m.proposal.bindings.values()
            or not prefix.samples
            or prefix.through_ms > now
            or any(q.at_ms > prefix.through_ms for q in prefix.samples)
            or len({q.event_id for q in prefix.samples}) != len(prefix.samples)
        ):
            raise Conflict("paper_source_changed")
        subject = prefix.key
    elif purpose == "review" and isinstance(doc, Handoff):
        packet = doc.packet()
        packet.validate_evidence(trust, build, now)
        subject = packet.key
        m = packet.mandate
    elif (
        purpose == "mandate"
        and isinstance(doc, auth.Reviewed)
        and not isinstance(doc, auth.Approved)
    ):
        doc.check(trust, build, now)
        subject = identity(doc.packet.key, doc.review)
        m = doc.packet.mandate
    else:
        raise Conflict("unrecognized_review")
    if purpose in ("review", "mandate"):
        packet = doc.packet() if isinstance(doc, Handoff) else doc.packet
        report = forward.Report(
            declaration=packet.declaration,
            registration=packet.registration,
            study=packet.study,
            observed=packet.observed,
        )
        if artifacts.assemble(records, trust, m, report, build, now) != packet:
            raise Conflict("evidence_bundle_changed")
    if now >= m.proposal.expires_ms:
        raise Conflict("expired_window")
    p = m.proposal
    return {
        "role": auth.ROLE[purpose],
        "purpose": purpose,
        "subject": subject,
        "document": identity(doc),
        "account": p.account,
        "network": p.network,
        "release": p.key,
        "design": m.design,
        "policy": p.policy,
        "build": p.build,
        "strategies": p.bindings,
        "leverage": p.leverage,
        "maximum_loss_usd": p.max_loss_usd,
        "maximum_stress": p.stress_fraction,
        "entry_from_ms": p.start_ms,
        "entry_until_ms": p.expires_ms,
        "protect_until_ms": m.protect_until_ms,
        "web_emergency_flatten": m.web_emergency_flatten,
        "activation_allowed": False,
    }


def sign(
    box: relay.Spool,
    trust: auth.Trust,
    build: str,
    purpose: Purpose,
    doc: Frozen,
    now: int,
    *,
    confirm: str,
    account: str,
    records: Path | None = None,
) -> Frozen:
    facts = inspect(purpose, doc, trust, build, now, records=records)
    if confirm != facts["document"] or account != facts["account"]:
        raise Conflict("review_confirmation_changed")
    role = facts["role"]
    key = relay.private(box.root / (role + ".key"), getattr(trust, role))
    end = facts["protect_until_ms"]
    seal = auth.Seal(
        issued_ms=now,
        expires_ms=end,
        signature=key.sign(
            auth.message(trust, purpose, facts["subject"], now, end)
        ).hex(),
    )
    if purpose == "register":
        return forward.Registered(design=doc, registration=seal)
    if purpose == "paper":
        return relay.ContinuingPaper(
            prefix=doc.prefix, review=seal, tail=(), through_ms=doc.prefix.through_ms
        )
    if purpose == "review":
        return auth.Reviewed(packet=doc.packet(), review=seal)
    approval = auth.Approved(packet=doc.packet, review=doc.review, operator=seal)
    approval.check(trust, build, now)
    return approval
