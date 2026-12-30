"""Prepare a scope-bound operator command offline. The operator key stays on its own host."""

from __future__ import annotations
import secrets

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from forven.exchange.pool_live import authority as auth, controls, display, readiness
from forven.portfolio.ledger import Conflict


def issue(
    trust: auth.Trust,
    approval: auth.Approved,
    view: display.Published,
    action: controls.Control,
    key: Ed25519PrivateKey,
    now: int,
    *,
    reason: str,
    confirm: str,
    subject: str | None = None,
    resolution: str | None = None,
    exception_ms: int | None = None,
    review: str | None = None,
) -> controls.Signed:
    a = approval.packet
    p = a.mandate.proposal
    if key.public_key().public_bytes_raw().hex() != trust.operator.public:
        raise Conflict("operator_key_mismatch")
    v = readiness.verify(view, trust, now, packet=a.key, build=p.build)
    card = v.card
    if card.release != p.key or card.epoch != p.epoch:
        raise Conflict("unexpected_operator_card")
    if action == "arm":
        if (
            subject
            or confirm != "GO LIVE"
            or not card.first_observation_ms
            or now - card.first_observation_ms < 60000
        ):
            raise Conflict("explicit_go_live_required")
        subject = p.key
    elif confirm != action.upper():
        raise Conflict("operator_confirmation_required")
    elif action in ("revoke", "exception"):
        if subject not in p.bindings.values():
            raise Conflict("unknown_strategy_version")
    elif action == "match":
        if subject not in card.matches or card.prior_state not in (
            "reduce_only",
            "flatten",
        ):
            raise Conflict("exact_pair_review_required")
    elif action == "leverage":
        if subject not in p.leverage:
            raise Conflict("unknown_asset")
    elif subject:
        raise Conflict("unexpected_subject")
    risk = card.matches[subject].digest if action == "match" else None
    if action == "exception":
        risk = card.exceptional_risk.get(subject)
        if (
            not risk
            or not exception_ms
            or not now
            < exception_ms
            <= min(p.expires_ms, now + a.mandate.limits.consent_ttl_ms)
        ):
            raise Conflict("size_consent_unavailable")
    elif exception_ms is not None:
        raise Conflict("unexpected_consent")
    if risk != review:
        raise Conflict("exact_review_confirmation_required")
    if (action == "recover") != (resolution is not None):
        raise Conflict("resolution_scope")
    i = controls.Instruction(
        packet=a.key,
        session=card.session,
        scope=card.scope,
        epoch=card.epoch,
        prior_revision=card.prior_revision,
        prior_state=card.prior_state,
        incident=card.incident,
        book=card.book,
        request=secrets.token_hex(32),
        action=action,
        reason=reason,
        subject=subject or p.account,
        risk=risk,
        confirmation=confirm if action == "arm" else None,
        resolution=resolution,
        expires_ms=exception_ms,
    )
    end = min(now + 30_000, a.mandate.protect_until_ms)
    if end <= now:
        raise Conflict("custody_expired")
    return controls.Signed(
        instruction=i,
        seal=auth.Seal(
            issued_ms=now,
            expires_ms=end,
            signature=key.sign(auth.message(trust, "command", i.key, now, end)).hex(),
        ),
    )
