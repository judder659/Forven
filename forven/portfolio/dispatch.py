"""Single-use dispatch for controlled, in-process fault rehearsals only.

A recording fake is deliberately the only accepted venue. No credentials,
network client, product mode switch, or call into the live adapter exists here.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from forven.portfolio import reservations as claims
from forven.portfolio import rollout, settlement
from forven.portfolio.execution import Fill
from forven.portfolio.models import Frozen
from forven.portfolio.reservations import Conflict, Fence, Proof
from forven.portfolio.settlement import Protection, Reference, Terminal


class Receipt(Frozen):
    order: Reference | None
    fills: tuple[Fill, ...] = ()
    terminal: Terminal | None = None
    protection: Protection | None = None


@dataclass
class RecordingVenue:
    """Pre-recorded responses are independent from the order being tested."""

    response: Receipt | Exception
    leverage_error: bool = False
    calls: list[tuple[str, dict]] = field(default_factory=list, init=False)

    def prepare(self, payload: dict) -> None:
        self.calls.append(("leverage", dict(payload)))
        if self.leverage_error:
            raise TimeoutError("leverage_unverified")

    def send(self, payload: dict) -> Receipt:
        self.calls.append(("order", dict(payload)))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def _abandon(fence: Fence, intent_id: str, version: int, now: int, reason: str) -> None:
    try:
        settlement.release(fence, intent_id, now, reason, version=version)
    except Conflict:
        # A concurrent winner or a replacement owner retains the claim.
        return


def _accept(fence: Fence, intent_id: str, receipt: Receipt, now: int) -> None:
    order = receipt.order
    if not order:
        settlement.unknown(fence, intent_id, now, "order_id_unknown")
        return
    settlement.acknowledge(fence, intent_id, order, now)
    for fill in receipt.fills:
        settlement.apply_fill(fence, intent_id, order, fill)
    if receipt.terminal:
        settlement.settle(fence, intent_id, receipt.terminal)
    else:
        settlement.unknown(fence, intent_id, now, "terminal_unknown")
    if receipt.protection:
        settlement.protect(fence, intent_id, receipt.protection)
    elif receipt.fills:
        settlement.unprotected(fence, intent_id, now)


def dispatch(
    fence: Fence,
    intent_id: str,
    venue: RecordingVenue,
    evidence: Callable[[], Proof],
    clock: Callable[[], int],
) -> str:
    """Claim leverage once. Re-read proof and commit sending before the only order attempt."""
    if type(venue) is not RecordingVenue:
        raise Conflict("recording_venue_required")
    claims.key(fence.scope)
    claims.bind(fence, intent_id, clock())
    row = next(
        r for r in claims.inspect(fence.scope)["claims"] if r["intent_id"] == intent_id
    )
    if row["state"] != "bound":
        raise Conflict("not_sendable")
    version = row["version"]
    try:
        proof = evidence()
        payload = claims.preflight(fence, intent_id, proof, clock(), sending=False)
    except Exception as exc:
        _abandon(
            fence,
            intent_id,
            version,
            clock(),
            str(exc) if isinstance(exc, Conflict) else "proof_unavailable",
        )
        raise
    version += 1
    try:
        venue.prepare(payload)
    except Exception:
        # The leverage setting itself may be ambiguous even with no order sent.
        rollout.hold(fence, clock())
        raise
    try:
        final = evidence()
        payload = claims.preflight(fence, intent_id, final, clock(), sending=True)
    except Exception as exc:
        _abandon(
            fence,
            intent_id,
            version,
            clock(),
            str(exc) if isinstance(exc, Conflict) else "proof_unavailable",
        )
        raise
    try:
        receipt = venue.send(payload)
    except Exception:
        settlement.unknown(fence, intent_id, clock(), "response_lost")
    else:
        _accept(fence, intent_id, receipt, clock())
    return next(
        r["state"]
        for r in claims.inspect(fence.scope)["claims"]
        if r["intent_id"] == intent_id
    )
