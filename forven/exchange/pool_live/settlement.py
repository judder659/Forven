"""Verify hourly funding evidence when a flat venue holds offsetting strategy legs.

A venue funding transfer is authoritative for account cash. A virtual offset
has no transfer to divide. It needs an independently observed *settlement*
oracle and published rate, never the most recent mark or predicted rate.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from decimal import Decimal
from forven.exchange.pool_live import authority as auth, journal
from forven.exchange.pool_live.transport import Network
from forven.portfolio import pool_ledger as ledger, pool_lifecycle as life
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import (
    Frozen,
    Key,
    Millis,
    Number,
    Positive,
    identity,
    encode,
)
from forven.portfolio.ownership import advance
from forven.portfolio.sizing import ZERO

if TYPE_CHECKING:
    from forven.exchange.pool_live.session import Session

HOUR = 3_600_000


class Point(Frozen):
    packet: auth.Digest
    network: Network
    asset: Key
    hour_ms: Millis
    settled_ms: Millis
    oracle: Positive
    rate: Number
    oracle_source: auth.Digest
    rate_source: auth.Digest
    certification: auth.Digest

    @property
    def key(self) -> str:
        return identity("hl-settlement-v1", self)

    def check(self, p: auth.Packet, now: int) -> None:
        if (
            self.packet != p.key
            or self.network != p.mandate.proposal.network
            or self.asset not in p.mandate.proposal.routes
            or self.hour_ms % HOUR
            or not self.hour_ms <= self.settled_ms <= min(self.hour_ms + 60_000, now)
            or self.certification != p.certification.routes[self.asset]["funding"]
            or self.oracle_source == self.rate_source
            or abs(self.rate) > 1
        ):
            raise Conflict("funding_source_unverified")


class Proof(Frozen):
    point: Point
    seal: auth.Seal


def correct(s: Session, aid: str, deltas: dict[str, Decimal], now: int) -> None:
    all_legs = ledger.legs(s.c, s.p.account, closed=True)
    for key, amount in deltas.items():
        leg = all_legs[key]
        if (
            leg.units
            or not s.c.execute(
                "SELECT 1 FROM pool_cycles WHERE scope=? AND cycle_id=?",
                (s.p.account, key),
            ).fetchone()
        ):
            continue
        life.correct_cash(
            s.c, s.writer, leg.spec.strategy, key, identity(aid, key), amount, now
        )
        advance(s.c, s.writer, now, incident="late_funding_review")


def _attribute(s: Session, hour: int, asset: str, through: int, now: int) -> bool:
    c, w = s.c, s.writer
    proof = s.read_settlement(hour)
    if not proof:
        return False
    q = proof.point
    q.check(s.packet, now)
    proof.seal.check(s.trust, "settlement", q.key, now)
    if (
        q.asset != asset
        or q.hour_ms != hour
        or not q.settled_ms <= proof.seal.issued_ms <= hour + 120000
        or proof.seal.expires_ms > s.m.protect_until_ms
    ):
        raise Conflict("funding_clock_changed")
    if through < q.settled_ms:
        return False
    if c.execute(
        """SELECT 1 FROM hl_facts WHERE kind='Funding' AND at_ms>=? AND at_ms<?
          AND json_extract(payload,'$.asset')=?""",
        (hour, hour + HOUR, asset),
    ).fetchone():
        raise Conflict("unexpected_funding_transfer")
    if c.execute(
        """SELECT 1 FROM pool_postings WHERE account=? AND occurred_ms BETWEEN ? AND ?
                    AND kind NOT IN ('funding','fee') AND json_extract(payload,'$.asset')=?""",
        (w.account, hour, q.settled_ms, asset),
    ).fetchone():
        raise Conflict("funding_order_ambiguous")
    legs = ledger.rebuild(c, w.account, q.settled_ms)
    amounts = {
        k: -x.signed * q.oracle * q.rate
        for k, x in legs.items()
        if x.spec.asset == asset and x.units
    }
    if not amounts or ledger.signed(legs, asset) != ZERO:
        raise Conflict("funding_position_mismatch")
    # No effect on wallet equity. Preserve both legs and their exact cash deltas.
    if not ledger.funding(
        c, w, asset, q.key, q.settled_ms, now, q.oracle, q.rate, ZERO
    ):
        raise Conflict("funding_conflict")
    correct(s, q.key, amounts, now)
    c.execute(
        "UPDATE hl_offset_funding SET proof=? WHERE hour_ms=? AND asset=?",
        (encode(proof), hour, asset),
    )
    journal.audit(c, now, "verified_offset_funding", {"hour_ms": hour, "source": q.key})
    return True


def reconcile(s: Session, prior: int, through: int, now: int) -> None:
    if not prior:
        return
    c, w = s.c, s.writer
    for hour in range((prior // HOUR + 1) * HOUR, through + 1, HOUR):
        book = ledger.rebuild(c, w.account, hour)
        for asset in s.p.routes:
            if any(
                x.spec.asset == asset and x.units for x in book.values()
            ) and not ledger.signed(book, asset):
                c.execute(
                    "INSERT OR IGNORE INTO hl_offset_funding VALUES(?,?,NULL)",
                    (hour, asset),
                )
    for hour, asset in c.execute(
        "SELECT hour_ms,asset FROM hl_offset_funding WHERE proof IS NULL ORDER BY hour_ms LIMIT 24"
    ).fetchall():
        # Bad optional evidence must not roll back fills or delay protection.
        failure = None
        try:
            c.execute("SAVEPOINT funding_proof")
            complete = _attribute(s, hour, asset, through, now)
        except (ValueError, OSError, ArithmeticError):
            c.execute("ROLLBACK TO funding_proof")
            failure = "funding_proof_invalid"
            complete = False
        finally:
            c.execute("RELEASE funding_proof")
        if not complete and (failure or now - hour > 60_000):
            row = c.execute(
                "SELECT incident FROM pool_owners WHERE account=?", (w.account,)
            ).fetchone()
            if not row[0]:
                advance(c, w, now, incident=failure or "offset_funding_unverified")
