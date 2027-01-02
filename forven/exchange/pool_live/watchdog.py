"""Independent, fail-closed heartbeat for the observer, signer and virtual book.

The watchdog has only its own attestation key. It never reads the execution
database, holds an exchange credential or depends on a browser being open.
An external pager must monitor alert.json including its expiry and process death.
"""

from __future__ import annotations
from typing import TYPE_CHECKING

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from forven.exchange.pool_live import authority as auth, display
from forven.exchange.pool_live.transport import Clock, utc_ms
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Frozen, Key, Millis, identity
from forven.portfolio.sizing import ZERO

if TYPE_CHECKING:
    from forven.exchange.pool_live.relay import Spool


class Health(Frozen):
    packet: auth.Digest
    session: auth.Digest | None
    source: auth.Digest | None
    source_ms: Millis | None
    at_ms: Millis
    alarms: tuple[Key, ...]
    attention: tuple[Key, ...]

    @property
    def key(self) -> str:
        return identity("hl-watchdog-v1", self)


class Alert(Frozen):
    health: Health
    seal: auth.Seal

    def validate_for(
        self, trust: auth.Trust, packet: str, session: str, now: int
    ) -> int:
        h = self.health
        self.seal.check(trust, "watch", h.key, now)
        if (
            h.packet != packet
            or h.session != session
            or h.alarms
            or not h.source
            or h.at_ms != self.seal.issued_ms
            or not h.source_ms
            or h.source_ms > h.at_ms
            or self.seal.expires_ms > h.at_ms + 3000
            or self.seal.expires_ms > h.source_ms + 5000
        ):
            raise Conflict("watchdog_held")
        return self.seal.expires_ms


class Watchdog:
    def __init__(
        self,
        box: Spool,
        trust: auth.Trust,
        approved: auth.Approved,
        key: Ed25519PrivateKey,
        clock: Clock = utc_ms,
    ) -> None:
        self.box, self.trust, self.approved, self.key, self.clock = (
            box,
            trust,
            approved,
            key,
            clock,
        )
        if key.public_key().public_bytes_raw().hex() != trust.watchdog.public:
            raise Conflict("role_identity_changed")
        self.m = approved.packet.mandate
        self.last_ms = 0
        self.previous: display.Display | None = None
        self.pending_ms: int | None = None

    def assess(
        self, v: display.Display, now: int
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        p = self.m.proposal
        alarms = []
        warnings = []
        if (
            v.card.release != p.key
            or v.card.epoch != p.epoch
            or {m.asset for m in v.markets} != set(p.routes)
            or len(v.markets) != len(p.routes)
        ):
            alarms.append("watch_scope_changed")
        if self.previous and v.at_ms < self.previous.at_ms:
            alarms.append("display_regression")
        if v.incident or v.state == "halted":
            alarms.append(v.incident or "sends_halted")
        if (
            not v.feed_current
            or not v.connected
            and not v.pending
            or v.feed_ms is None
            or not 0 <= v.at_ms - v.feed_ms <= self.m.max_mark_age_ms
        ):
            alarms.append("virtual_monitor_unavailable")
        elif not v.connected:
            warnings.append("stream_reconciliation_required")
        if not v.lease_until_ms or now >= v.lease_until_ms:
            alarms.append("lease_required")
        if (
            v.controls_ms is None
            or not v.controls_ms <= v.at_ms <= now < v.controls_ms + 3000
        ):
            alarms.append("controls_stale")
        if not v.observation_ms or not 0 <= now - v.observation_ms < 60_000:
            alarms.append("account_observation_stale")
        if v.legs and now >= v.protect_until_ms - 60_000:
            alarms.append("protection_authority_expiring")
        if v.outstanding_funding:
            warnings.append("funding_pending")
        if v.pending:
            self.pending_ms = self.pending_ms or v.at_ms
            (alarms if now - self.pending_ms >= 10_000 else warnings).append(
                "awaiting_order_proof"
            )
        else:
            self.pending_ms = None
        if v.due_count or any(x.due_ms is not None for x in v.legs):
            warnings.append("exit_due")
            if any(x.due_ms is not None and now - x.due_ms >= 10_000 for x in v.legs):
                alarms.append("exit_overdue")
        if (
            self.previous
            and v.session == self.previous.session
            and v.gaps > self.previous.gaps
            and (v.legs or self.previous.legs)
        ):
            alarms.append("market_stream_gap")
        if any(x.asset not in p.routes for x in v.legs):
            alarms.append("unrecognized_leg")
        for m in v.markets:
            long, short = (
                sum(
                    (x.units for x in v.legs if x.asset == m.asset and x.side == side),
                    ZERO,
                )
                for side in ("long", "short")
            )
            if (long, short) != (m.long, m.short) or m.venue != long - short:
                alarms.append("position_mismatch")
            if (
                v.pending
                and m.deadline_ms is not None
                and 0 < m.deadline_ms - now <= 10000
            ):
                # A submitted change invalidates the old stop immediately.
                # Ordinary growth is already locked until readback. Keep
                # monitoring the original deadline across partial updates.
                warnings.append("protection_readback_pending")
                continue
            if (
                not m.covered
                or m.deadline_ms is not None
                or bool(m.venue) != bool(m.stop)
            ):
                alarms.append(
                    "protection_overdue"
                    if m.deadline_ms is not None and now >= m.deadline_ms
                    else "protection_unknown"
                )
            if m.venue and (
                not m.confirmation_ms or not 0 <= now - m.confirmation_ms < 60000
            ):
                alarms.append("protection_readback_stale")
        if v.active and v.state == "running" and now >= v.expires_ms:
            warnings.append("approval_expired")
        if self.previous is None or v.at_ms >= self.previous.at_ms:
            self.previous = v
        return tuple(dict.fromkeys(alarms)), tuple(dict.fromkeys(warnings))

    def step(self) -> Alert:
        now = self.clock()
        p = self.approved.packet
        v = None
        attention: tuple[str, ...] = ()
        until = now + 3000
        try:
            proof = self.box.read("public", display.Published)
            if not proof:
                raise Conflict("status_not_received")
            v = display.verify(
                proof, self.trust, now, packet=p.key, build=self.m.proposal.build
            )
            alarms, attention = self.assess(v, now)
            until = min(until, proof.seal.expires_ms)
            for due in (
                v.lease_until_ms,
                (v.controls_ms or 0) + 3000,
                *[
                    m.confirmation_ms + 60_000
                    for m in v.markets
                    if m.venue and m.confirmation_ms
                ],
                (v.observation_ms or 0) + 60_000,
                *[m.deadline_ms for m in v.markets],
                *[x.due_ms + 10000 for x in v.legs if x.due_ms],
            ):
                if due and due > now:
                    until = min(until, due)
        except (OSError, ValueError, ArithmeticError):
            alarms = ("status_unverified",)
        if now < self.last_ms:
            alarms = ("clock_regression",)
        self.last_ms = max(self.last_ms, now)
        h = Health(
            packet=p.key,
            session=v.session if v else None,
            source=v.key if v else None,
            source_ms=v.at_ms if v else None,
            at_ms=now,
            alarms=alarms,
            attention=attention,
        )
        seal = auth.Seal(
            issued_ms=now,
            expires_ms=until,
            signature=self.key.sign(
                auth.message(self.trust, "watch", h.key, now, until)
            ).hex(),
        )
        report = Alert(health=h, seal=seal)
        self.box.emit("alert", report)
        return report
