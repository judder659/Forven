"""Narrow file handoffs between mutually isolated services.

Only fixed filenames under owner-controlled directories are consumed. Replicate
public messages over an authenticated channel outside the signing process.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Literal, TypeVar, TYPE_CHECKING

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from forven.exchange.pool_live import (
    authority as auth,
    custody,
    profile,
    signals,
    settlement,
)
from forven.exchange.pool_live.feed import Reading
from forven.exchange.pool_live.session import Witness, Session
from forven.exchange.pool_live.transport import Clock, utc_ms
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Frozen, Millis, identity
from forven.portfolio.pool_paper import Sample

if TYPE_CHECKING:
    pass

T = TypeVar("T", bound=Frozen)


def document(path: Path, cls: type[T]) -> T:
    return cls.model_validate(custody.load_json(path))


def private(path: Path, principal: auth.Principal) -> Ed25519PrivateKey:
    custody.directory(path.parent)
    data = custody.read_file(path, secret=True, limit=80).strip()
    if not re.fullmatch(b"[0-9A-Fa-f]{64}", data):
        raise Conflict("role_key_format")
    key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(data.decode("ascii")))
    if key.public_key().public_bytes_raw().hex() != principal.public:
        raise Conflict("role_identity_changed")
    return key


class Spool:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.inbox = root / "in"
        self.out = root / "out"
        for p in (root, self.inbox, self.out):
            custody.directory(p)

    def read(self, name: str, cls: type[T]) -> T | None:
        try:
            return document(self.inbox / (name + ".json"), cls)
        except FileNotFoundError:
            return None

    def emit(self, name: str, value: Frozen) -> None:
        custody.publish(self.out / (name + ".json"), value)


class Guardian:
    def __init__(
        self,
        box: Spool,
        db: sqlite3.Connection,
        trust: auth.Trust,
        approved: auth.Approved,
        key: Ed25519PrivateKey,
        clock: Clock = utc_ms,
    ) -> None:
        self.box, self.c, self.trust, self.approved, self.key, self.clock = (
            box,
            db,
            trust,
            approved,
            key,
            clock,
        )
        self.seen = ""

    def step(self) -> bool:
        q = self.box.read("challenge", custody.Challenge)
        if not q or q.key == self.seen:
            return False
        now = self.clock()
        if now - q.issued_ms > 3000:
            return False
        # Re-publish a persisted response after a relay restart. Never extend its lifetime.
        existing = self.c.execute(
            "SELECT data FROM guard_reply WHERE account=?", (q.account,)
        ).fetchone()
        lease = custody.Lease.model_validate_json(existing[0]) if existing else None
        if not lease or lease.request != q:
            lease = custody.issue(self.c, self.trust, self.approved, q, now, self.key)
            with custody.write(self.c):
                self.c.execute(
                    "INSERT OR REPLACE INTO guard_reply VALUES(?,?)",
                    (q.account, lease.model_dump_json()),
                )
        elif self.c.execute(
            "SELECT revoked FROM guard WHERE account=?", (q.account,)
        ).fetchone() != (0,):
            raise Conflict("guardian_fenced")
        lease.check(self.trust, q, now)
        self.box.emit("lease", lease)
        self.seen = q.key
        return True


class Renewal:
    def __init__(self, s: Session, box: Spool) -> None:
        self.s, self.box = s, box
        self.pending: custody.Challenge | None = None

    def step(self) -> bool:
        s, box = self.s, self.box
        now = s.clock()
        if self.pending:
            answer = box.read("lease", custody.Lease)
            if (
                answer
                and answer.request == self.pending
                and now < answer.seal.expires_ms
            ):
                s.accept(answer)
                self.pending = None
        if (not s.lease or now >= s.lease.seal.expires_ms - 10_000) and (
            not self.pending or now - self.pending.issued_ms >= 3000
        ):
            self.pending = s.challenge()
            box.emit("challenge", self.pending)
        return bool(s.lease and now < s.lease.seal.expires_ms)


class PaperPrefix(Frozen):
    """Frozen, independently approved prospective paper history before handoff."""

    design: auth.Digest
    binding: auth.Digest
    fit: Literal["trial", "normal_only"]
    samples: tuple[Sample, ...]
    through_ms: Millis

    @property
    def key(self) -> str:
        return identity("hl-monitored-paper-v1", self)


class ContinuingPaper(Frozen):
    prefix: PaperPrefix
    review: auth.Seal
    # An actual monitoring service supplies any later coverage, outages and trades.
    tail: tuple[Sample, ...]
    through_ms: Millis


class Observer:
    """Sign only receipts assembled here. No general-purpose signing interface."""

    def __init__(
        self,
        box: Spool,
        trust: auth.Trust,
        approved: auth.Approved,
        key: Ed25519PrivateKey,
        profile_db: Path,
        clock: Clock = utc_ms,
    ) -> None:
        self.box, self.trust, self.approved, self.key, self.path, self.clock = (
            box,
            trust,
            approved,
            key,
            profile_db,
            clock,
        )
        if key.public_key().public_bytes_raw().hex() != trust.observer.public:
            raise Conflict("observer_identity_changed")
        self.packet = approved.packet
        self.m = self.packet.mandate
        self.paper_issues: dict[str, str] = {}
        self.paper_receipts: dict[str, str] = {}
        self.sent: str | None = None
        self.last_reading: str | None = None
        self.last_pulse: Witness | None = None

    def _seal(
        self,
        purpose: Literal["pulse", "signal", "gate", "display"],
        subject: str,
        until: int,
    ) -> auth.Seal:
        now = self.clock()
        if not now < until <= now + 60_000 or purpose not in (
            "pulse",
            "signal",
            "gate",
            "display",
        ):
            raise Conflict("invalid_receipt_lifetime")
        return auth.Seal(
            issued_ms=now,
            expires_ms=until,
            signature=self.key.sign(
                auth.message(self.trust, purpose, subject, now, until)
            ).hex(),
        )

    def witness(self) -> Witness:
        lease = self.box.read("lease", custody.Lease)
        if not lease:
            raise Conflict("lease_not_received")
        now = self.clock()
        lease.check(self.trust, lease.request, now)
        q = lease.request
        if (
            q.packet != self.packet.key
            or q.epoch != self.m.proposal.epoch
            or q.provision != self.m.provision
        ):
            raise Conflict("session_scope_changed")
        p = profile.observe(self.path, self.approved, q.session, now)
        # A scanner failure must reach the signer even if the signal file
        # itself is unreadable. Keep signing negative control witnesses.
        try:
            fresh = self.box.read("reading", Reading)
            complete = bool(
                fresh
                and fresh.design == self.m.design
                and not fresh.failed
                and len(fresh.reports) == len(self.m.cohort)
                and {r.strategy: r.binding for r in fresh.reports}
                == self.m.proposal.bindings
                and 0 <= now - fresh.observed_ms < self.m.max_scan_age_ms
                and all(
                    r.bar_ms == r.cutoff_ms <= r.known_ms <= fresh.observed_ms
                    and now - r.known_ms < self.m.max_scan_age_ms
                    for r in fresh.reports
                )
            )
        except (ValueError, OSError):
            complete = False
        if not complete:
            p = p.model_copy(
                update={
                    "blockers": (*p.blockers, "scanner_incomplete"),
                    "action": "reduce_only",
                    "confirmed": False,
                    "generation": identity(p.generation, "scanner_incomplete"),
                }
            )
        w = Witness(
            pulse=p,
            seal=self._seal("pulse", p.key, min(now + 3000, lease.seal.expires_ms)),
        )
        self.box.emit("pulse", w)
        if not self.last_pulse or self.last_pulse.pulse.session != q.session:
            self.paper_issues.clear()
            self.paper_receipts.clear()
            self.last_reading = None
            self.sent = None
        self.last_pulse = w
        return w

    def _paper(self, report: signals.Indication, w: Witness) -> None:
        if not report.review or report.blocked:
            return
        tape = self.box.read("paper-" + report.binding, ContinuingPaper)
        if not tape:
            return
        now = self.clock()
        prefix = tape.prefix
        tape.review.check(self.trust, "paper", prefix.key, now)
        if (
            prefix.design != self.m.design
            or prefix.binding != report.binding
            or not prefix.samples
            or not prefix.through_ms <= tape.review.issued_ms <= now
            or not prefix.through_ms <= tape.through_ms <= now
            or now - tape.through_ms >= self.m.max_scan_age_ms
            or any(e.at_ms > prefix.through_ms for e in prefix.samples)
            or any(
                not prefix.through_ms < e.at_ms <= tape.through_ms for e in tape.tail
            )
        ):
            raise Conflict("unverified_paper_history")
        packet = signals.Paper(
            packet=self.packet.key,
            session=w.pulse.session,
            binding=report.binding,
            review=report.review,
            samples=(*prefix.samples, *tape.tail),
            fit=prefix.fit,
            observed_ms=tape.through_ms,
        )
        if self.paper_receipts.get(report.binding) == packet.key:
            return
        grant = signals.Enrollment(
            paper=packet,
            seal=self._seal(
                "gate",
                packet.key,
                min(
                    tape.review.expires_ms,
                    tape.through_ms + self.m.max_scan_age_ms,
                    report.review.checked_ms + self.m.max_scan_age_ms,
                ),
            ),
        )
        self.box.emit("enroll-" + report.binding, grant)
        self.paper_receipts[report.binding] = packet.key

    def reports(self, w: Witness) -> None:
        reading = self.box.read("reading", Reading)
        if not reading or self.last_reading == identity(reading):
            return
        now = self.clock()
        if now - reading.observed_ms >= self.m.max_scan_age_ms:
            return
        all_by_id = {c.tracking.strategy: c for c in self.m.cohort}
        if (
            reading.design != self.m.design
            or set(all_by_id)
            != {r.strategy for r in reading.reports} | set(reading.failed)
            or len(reading.reports) + len(reading.failed) != len(all_by_id)
            or reading.observed_ms > now
        ):
            raise Conflict("unexpected_scanner_cohort")
        for r in reading.reports:
            c = all_by_id[r.strategy]
            if (
                r.binding != c.tracking.key
                or r.exit
                or r.result != c.tracking.result
                or r.asset != c.tracking.asset
                or r.bar_ms != r.cutoff_ms
                or not r.bar_ms <= r.known_ms <= reading.observed_ms
                or now - r.known_ms >= self.m.max_scan_age_ms
                or r.entry
                and now - r.cutoff_ms >= self.m.max_scan_age_ms
                or any(at > r.cutoff_ms for at in r.exits.values())
            ):
                raise Conflict("unexpected_scanner_record")
            if r.review and not r.blocked and r.review.version == c.report_version:
                try:
                    r.review.check(c, now, self.m.max_scan_age_ms)
                    self._paper(r, w)
                    self.paper_issues.pop(r.binding, None)
                except (ValueError, OSError):
                    # Enrollment is an independent channel. A stale or
                    # malformed tape cannot drop an authenticated exit.
                    self.paper_issues[r.binding] = "unverified_paper_history"
        self.last_reading = identity(reading)
        key = identity(
            w.pulse.session,
            [(r.binding, r.bar_ms, r.evaluation) for r in reading.reports],
            reading.failed,
        )
        if self.sent == key:
            return
        scan = signals.Scan(
            packet=self.packet.key,
            session=w.pulse.session,
            account=self.m.proposal.account,
            controls=w.pulse.generation,
            observed_ms=reading.observed_ms,
            reports=reading.reports,
            failed=reading.failed,
        )
        stop = min(
            (r.known_ms + self.m.max_scan_age_ms for r in reading.reports),
            default=reading.observed_ms + self.m.max_scan_age_ms,
        )
        sealed = signals.Source(scan=scan, seal=self._seal("signal", scan.key, stop))
        self.box.emit("signal", sealed)
        self.sent = key

    def funding(self) -> None:
        # The segregated funding sensor supplies canonical block proof
        # references. Never substitute a ticker, mark or predicted rate.
        now = self.clock()
        hour = now - now % settlement.HOUR
        if now - hour > 120000:
            return
        name = "funding-" + str(hour)
        point = self.box.read(name, settlement.Point)
        if not point:
            return
        point.check(self.packet, now)
        if point.hour_ms != hour:
            raise Conflict("funding_clock_changed")
        path = self.box.out / (name + ".json")
        if path.exists():
            old = document(path, settlement.Proof)
            if old.point != point:
                raise Conflict("funding_source_changed")
            return
        end = self.m.protect_until_ms
        if now >= end:
            raise Conflict("custody_expired")
        seal = auth.Seal(
            issued_ms=now,
            expires_ms=end,
            signature=self.key.sign(
                auth.message(self.trust, "settlement", point.key, now, end)
            ).hex(),
        )
        self.box.emit(name, settlement.Proof(point=point, seal=seal))

    def publish_status(self, w: Witness) -> None:
        from forven.exchange.pool_live.display import Display, Published

        view = self.box.read("status", Display)
        if not view:
            return
        if (
            view.session != w.pulse.session
            or view.packet != self.packet.key
            or view.account != w.pulse.account
            or view.network != self.trust.target.network
            or not 0 <= self.clock() - view.at_ms < 3000
        ):
            return
        data = Published(
            view=view, seal=self._seal("display", view.key, view.at_ms + 5000)
        )
        self.box.emit("public", data)
