"""The sole venue effect boundary. There is no public action, raw signature or retry interface."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import httpx
from eth_account import Account
from eth_account.signers.local import LocalAccount
from hyperliquid.utils.signing import sign_l1_action

from forven.exchange.pool_live import journal, wire
from forven.exchange.pool_live.collect import Collector, Cut
from forven.exchange.pool_live.custody import Head, read_file, write
from forven.exchange.pool_live.facts import Expected
from forven.exchange.pool_live.session import Session
from forven.exchange.pool_live.transport import HOSTS, Json, response
from forven.portfolio import pool_maintenance as maintenance, pool_lifecycle as life
from forven.portfolio import pool_orders as orders
from forven.portfolio import pool_rollout as rollout
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import encode, identity
from forven.portfolio.ownership import advance, authorize
from forven.portfolio.pool_engine import Frame


def wallet(path: Path, s: Session) -> LocalAccount:
    """The dedicated agent is never fetched via the application's credential services."""
    try:
        raw = read_file(path, secret=True, limit=80).strip()
        if not re.fullmatch(rb"(?:0x)?[a-fA-F0-9]{64}", raw):
            raise Conflict("invalid_agent_file")
        signer = Account.from_key(raw.decode("ascii"))
    except (OSError, ValueError):
        raise Conflict("agent_key_unavailable") from None
    if signer.address.lower() != s.trust.target.agent:
        raise Conflict("agent_identity_changed")
    return signer


@dataclass(frozen=True)
class Dispatch:
    cut: Cut
    frame: Frame | None = None
    request: orders.Reservation | None = None
    service: maintenance.Ticket | None = None

    @property
    def effects(self) -> tuple[str, ...]:
        if self.service:
            return (self.service.key,)
        if self.request:
            return tuple(w.client_id for w in self.request.wires)
        raise Conflict("empty_dispatch")


@dataclass(frozen=True)
class Outcome:
    sequence: int
    state: str
    ids: tuple[str | None, ...]


class Gateway:
    def __init__(self, s: Session, collector: Collector, agent: LocalAccount) -> None:
        if (
            s.trust.target != collector.info.target
            or agent.address.lower() != s.trust.target.agent
            or collector.routes != s.m.routes
            or collector.limits != s.m.limits
        ):
            raise Conflict("wrong_gateway_identity")
        self.s = s
        self.collector = collector
        self._agent = agent

    def _build(self, job: Dispatch) -> tuple[Json, tuple[Expected, ...]]:
        s = self.s
        view = job.cut.view
        if job.service and not job.request and not job.frame:
            return wire.upkeep(view, s.m, job.service)
        if not job.service and job.request and job.frame:
            return wire.iocs(view, s.m, job.request.wires)
        raise Conflict("invalid_dispatch")

    def _verify(
        self, job: Dispatch, now: int, *, initial: bool
    ) -> tuple[int, bool, int]:
        """Called under a journal transaction, including immediately before transport."""
        s = self.s
        c, w = s.c, s.writer
        job.cut.current(now, s.m.max_mark_age_ms)
        v = job.cut.view
        row = c.execute("SELECT through_ms FROM hl_identity WHERE id=1").fetchone()
        if (
            not row
            or row[0] != job.cut.through_ms
            or v.account != w.account
            or v.account_mode != s.trust.target.account_mode
            or v.isolated != tuple(sorted(r.asset for r in s.m.routes if not r.cross))
            or set(v.markets) != set(s.p.routes)
            or self._agent.address.lower() != s.trust.target.agent
            or self.collector.info.target != s.trust.target
        ):
            raise Conflict("account_cut_not_current")
        ticket = job.service
        if ticket:
            maintenance.validate(c, w, ticket, now, dispatch=True)
            growth = ticket.action.effect == "leverage"
            generation = ticket.generation
            expiry = ticket.expires_ms
        else:
            req, frame = job.request, job.frame
            if not req or not frame or not req.wires or not w.accepts(frame.batch):
                raise Conflict("invalid_dispatch")
            b = frame.boundary.model_copy(update={"generation": req.generation})
            batch, settings = frame.batch, frame.settings
            entering = any(x.effect == "open" for x in req.wires)
            growth = entering or any(not x.reduce_only for x in req.wires)
            if (
                b.account != w.account
                or b.observed_ms != v.at_ms
                or b.positions != v.positions
                or b.collateral != v.collateral
                or b.signer != s.signer
                or b.cross_leverage != v.leverage
                or b.quotes != {a: m.quote for a, m in v.markets.items()}
                or {m.asset: m for m in batch.snapshot.markets} != v.markets
                or batch.policy != s.m.policy
                or settings.routes != s.m.routes
                or settings.limits != s.m.limits
                or v.working
                or not b.no_gaps
                or not b.feed_ok
                or not b.no_foreign_orders
                or entering
                and (frame.holds or frame.due or frame.decisions != req.decisions)
            ):
                raise Conflict("changed_decision_context")
            if entering:
                from forven.exchange.pool_live.signals import confirm_frame

                confirm_frame(s, frame, now)
            if initial:
                orders.begin_send(
                    c,
                    w,
                    req,
                    b,
                    now,
                    batch=batch if entering else None,
                    settings=settings if entering else None,
                )
            generation = req.generation + 1
            owner = authorize(c, w, now, version=generation)
            if owner["snapshot_id"] != s.release:
                raise Conflict("mandate_replaced")
            sending = {
                r[0]
                for r in c.execute(
                    "SELECT intent FROM pool_orders WHERE account=? AND state='sending'",
                    (w.account,),
                )
            }
            if sending != {x.intent for x in req.wires}:
                raise Conflict("sending_set_changed")
            if entering:
                if (
                    not b.reserve_for_protection
                    or req.batch != identity(batch, settings)
                    or orders.evaluate(c, w.account, batch, settings) != req.decisions
                ):
                    raise Conflict("decision_changed")
                rollout.check_entry(
                    c, w, b.runtime, batch, settings, req.decisions, now
                )
            for item in req.wires:
                row = orders.order(c, w.account, item.intent)
                claim = orders.Claim.model_validate_json(row["claim"])
                if (
                    row["generation"] != req.generation
                    or not row["sent_ms"]
                    or row["sent_ms"] > now
                    or claim.batch != req.batch
                    or claim.wire != item
                    or s.p.routes.get(item.asset) != identity(claim.route)
                    or claim.start
                    and identity(b.decisions.get(claim.start.strategy)) != claim.proof
                ):
                    raise Conflict("committed_attempt_changed")
                authorize(
                    c,
                    w,
                    now,
                    effect=item.effect,
                    increases_net=claim.increase,
                    continuing_exit=claim.continuing,
                )
                orders.check_wire(item, claim, b, now)
                if claim.increase and not claim.start:
                    orders.check_reopen(c, w, claim, b, now)
            orders.check_depth(req.wires, b)
            expiry = min(x.expires_ms for x in req.wires)
        if growth and (
            v.remaining < len(job.effects) + s.m.protective_budget
            or v.taker_bps > s.m.max_fee_bps
        ):
            raise Conflict("protection_capacity_or_fee_drift")
        until = s.authority(now, growth=growth)
        return (
            generation,
            growth,
            min(expiry, until, v.started_ms + s.m.max_mark_age_ms),
        )

    def _last(self, job: Dispatch, head: Head, digest: str, expiry: int) -> Json:
        s = self.s
        with write(s.c):
            now = s.clock()
            version, growth, deadline = self._verify(job, now, initial=False)
            row = s.c.execute(
                "SELECT generation,digest,expiry,ack FROM hl_attempts WHERE sequence=?",
                (head.sequence,),
            ).fetchone()
            action, _ = self._build(job)
            if (
                not now < expiry <= deadline
                or row is None
                or tuple(row) != (version, digest, expiry, None)
                or journal.validate(s.c, s.anchor, s.trust) != head
                or digest
                != identity("hl-send-v1", s.key, job.effects, action, expiry, growth)
            ):
                raise Conflict("attempt_fenced")
        return action

    def dispatch(self, job: Dispatch) -> Outcome:
        s = self.s
        if s.c.in_transaction or s.anchor.in_transaction:
            raise Conflict("commit_before_dispatch")
        action, expected = self._build(job)
        wires = job.request.wires if job.request else ()
        urgent = bool(
            job.service
            and job.service.action.effect != "leverage"
            or wires
            and all(x.reduce_only for x in wires)
        )
        info = self.collector.info
        required = (
            self.collector.recovery_reserve()
            if any(x.effect == "open" for x in wires)
            else 340
        ) + 8 * len(wires)
        # Refuse before consuming the final book check when even a clean
        # read cannot leave room for settlement and an immediate reversal.
        if not urgent and info.budget.room() < required + max(
            64, self.collector.read_weight(boundary=True)
        ) + 2 * len(job.cut.view.order_oids):
            raise Conflict("protection_request_reserve")
        self.collector.revalidate(
            job.cut,
            journal.owned(s.c),
            growth=not urgent,
            age=s.m.max_mark_age_ms,
            demand=wire.requirements(wires),
        )
        # A new trade must leave room for fill recovery, protection, an immediate
        # closing IOC, stop cleanup and independent readbacks. Reopening a survivor
        # also needs protection. The venue's per-address limit is checked separately.
        if not urgent and info.budget.room() < required:
            raise Conflict("protection_request_reserve")
        info.budget.take(1 + len(expected) // 40, urgent=urgent)
        with write(s.c):
            now = s.clock()
            version, growth, expiry = self._verify(job, now, initial=True)
            if now >= expiry or growth == urgent:
                raise Conflict("expired_before_dispatch")
        digest = identity("hl-send-v1", s.key, job.effects, action, expiry, growth)
        head = journal.claim(
            s.c,
            s.anchor,
            s.trust,
            now=s.clock(),
            expires=expiry,
            digest=digest,
            effects=job.effects,
            generation=version,
            kind=action["type"],
            expected=expected,
            ticket=job.service.key if job.service else None,
        )
        attempted = False
        ids: tuple[str | None, ...] = tuple(None for _ in expected)
        status = "unknown"
        try:
            action = self._last(job, head, digest, expiry)
            sig = sign_l1_action(
                self._agent, action, None, head.nonce, expiry, s.network == "mainnet"
            )
            # Do not transport an authorization revoked during signing.
            if self._last(job, head, digest, expiry) != action or s.clock() >= expiry:
                raise Conflict("expired_at_transport")
            envelope = {
                "action": action,
                "nonce": head.nonce,
                "signature": sig,
                "vaultAddress": None,
                "expiresAfter": expiry,
            }
            attempted = True
            with info.client.stream(
                "POST", "https://" + HOSTS[s.network] + "/exchange", json=envelope
            ) as reply:
                body = response(reply, info.budget)
            ids = wire.acknowledgements(body, len(expected), action["type"])
            status = "observed_response" if all(ids) else "unknown"
        except (
            Conflict,
            httpx.HTTPError,
            OSError,
            ValueError,
            TypeError,
            ArithmeticError,
        ):
            status = "unknown" if attempted else "withheld"
        if status == "withheld" and s.on_withhold:
            # A signed veto racing SDK signing must be checked against the
            # operator's actual pre-incident state. It cannot authorize a
            # transport and cannot weaken the subsequent incident latch.
            s.on_withhold()
        with write(s.c):
            now = s.clock()
            journal.audit(
                s.c,
                now,
                "submission",
                {"sequence": head.sequence, "result": status, "ids": ids},
            )
            for n, (item, oid) in enumerate(zip(expected, ids, strict=True)):
                if oid:
                    journal.bind(s.c, item.cloid, oid)
                if job.request and status != "withheld":
                    orders.acknowledge(
                        s.c,
                        s.writer,
                        wires[n].intent,
                        now,
                        venue_id=oid,
                        status="accepted" if oid else "unknown",
                    )
            if status == "withheld":
                # Only this in-process branch can prove the network call was never
                # entered. Do not offer an operator or restart shortcut for unknowns.
                if (
                    attempted
                    or any(ids)
                    or journal.validate(s.c, s.anchor, s.trust) != head
                ):
                    raise Conflict("transport_proof_missing")
                n = s.c.execute(
                    "UPDATE hl_orders SET terminal_ms=? WHERE sequence=? AND terminal_ms IS NULL AND oid IS NULL",
                    (now, head.sequence),
                ).rowcount
                if n != len(expected):
                    raise Conflict("attempt_set_changed")
                for w in wires:
                    if (
                        s.c.execute(
                            """UPDATE pool_orders SET state='withheld',terminal_ms=?
                        WHERE account=? AND intent=? AND client_id=? AND state='sending'
                        AND sent_ms IS NOT NULL AND terminal_ms IS NULL AND venue_id IS NULL AND filled='0'""",
                            (now, s.p.account, w.intent, w.client_id),
                        ).rowcount
                        != 1
                    ):
                        raise Conflict("withheld_claim_changed")
                    claim = orders.Claim.model_validate_json(
                        orders.order(s.c, s.p.account, w.intent)["claim"]
                    )
                    if claim.start:
                        life.discard_unsent(
                            s.c, s.writer, claim.start.strategy, w.intent, now
                        )
                if (
                    job.service
                    and s.c.execute(
                        """UPDATE pool_effects SET settled_ms=?,outcome='withheld'
                    WHERE account=? AND effect_id=? AND settled_ms IS NULL""",
                        (now, s.p.account, job.service.key),
                    ).rowcount
                    != 1
                ):
                    raise Conflict("withheld_maintenance_changed")
                advance(s.c, s.writer, now, incident="signature_withheld")
            s.c.execute(
                "UPDATE hl_attempts SET ack=? WHERE sequence=?",
                (encode((status, ids)), head.sequence),
            )
        return Outcome(sequence=head.sequence, state=status, ids=ids)
