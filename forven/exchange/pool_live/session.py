"""Short-lived capabilities held only inside the service owning the execution ledger."""

from __future__ import annotations

import os
import secrets
import sqlite3
from collections.abc import Callable
from typing import Literal

from pydantic import StrictBool

from forven.exchange.pool_live import journal, settlement
from forven.exchange.pool_live.watchdog import Alert
from forven.exchange.pool_live.authority import Approved, Digest, Seal, Trust
from forven.exchange.pool_live.custody import Challenge, Lease, write
from forven.exchange.pool_live.transport import Clock, Network, utc_ms
from forven.portfolio import pool_orders, pool_rollout, ownership, pool_lifecycle
from forven.portfolio.ledger import Conflict, event
from forven.portfolio.models import Frozen, Key, Millis, identity
from forven.portfolio.ownership import Effect, Writer, configured


class Emergency(Frozen):
    packet: Digest
    request: Digest
    at_ms: Millis

    @property
    def key(self) -> str:
        return identity("hl-emergency", self)


class Pulse(Frozen):
    """Current deployment controls from the independent account/policy observer."""

    packet: Digest
    account: Digest
    session: Digest
    as_of_ms: Millis
    generation: Digest
    action: Literal["running", "paused", "reduce_only", "halted"]
    entries_until_ms: Millis
    policy: Digest
    check_receipts: dict[Key, Digest]
    blockers: tuple[Key, ...]
    confirmed: StrictBool
    emergency: Emergency | None = None

    @property
    def key(self) -> str:
        return identity("hl-live-controls-v1", self)


class Witness(Frozen):
    pulse: Pulse
    seal: Seal


CONTROL_CHECKS = frozenset(
    (
        "risk",
        "orders",
        "keys",
        "arming",
        "kill_switch",
        "reconciliation",
        "portfolio_limits",
        "incumbent_off",
        "backup",
        "watchdog",
        "confirmations",
    )
)


class Session:
    def __init__(
        self,
        c: sqlite3.Connection,
        anchor: sqlite3.Connection,
        trust: Trust,
        approved: Approved,
        build: str,
        read_controls: Callable[[], Witness],
        emergency: Callable[[], str],
        read_watch: Callable[[], Alert | None],
        read_settlement: Callable[[int], settlement.Proof | None],
        clock: Clock = utc_ms,
    ) -> None:
        if (
            configured() != "pool"
            or os.getenv("FORVEN_ENV", "").strip().lower() == "beta"
            or c is anchor
            or c.in_transaction
            or anchor.in_transaction
        ):
            raise Conflict("exclusive_pool_required")
        self.c = c
        self.anchor = anchor
        self.pid = os.getpid()
        self.trust = Trust.model_validate(trust)
        self.approved = Approved.model_validate(approved)
        self.packet = self.approved.packet
        self.m = self.packet.mandate
        self.p = self.m.proposal
        self.build = build
        self.clock = clock
        self.read_controls = read_controls
        self.emergency = emergency
        self.on_withhold: Callable[[], None] | None = None
        self.read_watch = read_watch
        self.read_settlement = read_settlement
        self._watch_ms = 0
        self._watch_until_ms = 0
        self._watch_key = ""
        now = clock()
        # An expired growth window cannot strand an existing leg. Authentication of
        # the packet and all original evidence remains mandatory during exit custody.
        self.approved.check(self.trust, build, min(now, self.p.expires_ms - 1))
        if now >= self.m.protect_until_ms:
            raise Conflict("custody_expired")
        self.network: Network = trust.target.network
        self.signer = trust.target.signer
        self.release = self.p.key
        self.key = self.packet.key
        self.id = secrets.token_hex(32)
        self.writer = Writer(self.p.account, self.p.epoch, secrets.token_hex(32), self)
        self._challenge: Challenge | None = None
        self.lease: Lease | None = None
        self._command: tuple[str, str, str, str, int] | None = None
        self._pulse_ms = 0
        self._pulse_id = ""
        self._opened = False
        self._last = now
        journal.validate(c, anchor, trust)

    def challenge(self) -> Challenge:
        now = self.clock()
        if now < self._last:
            raise Conflict("clock_regression")
        row = self.c.execute(
            "SELECT generation FROM pool_owners WHERE account=?", (self.p.account,)
        ).fetchone()
        q = Challenge(
            trust=self.trust.key,
            packet=self.key,
            account=self.p.account,
            epoch=self.p.epoch,
            provision=self.m.provision,
            session=self.id,
            issued_ms=now,
            head=journal.validate(self.c, self.anchor, self.trust),
            journal_generation=row[0] if row else 0,
        )
        self._challenge = q
        return q

    def accept(self, lease: Lease) -> None:
        if not self._challenge:
            raise Conflict("no_active_challenge")
        lease.check(self.trust, self._challenge, self.clock())
        if self.lease and lease.seal.issued_ms <= self.lease.seal.issued_ms:
            raise Conflict("old_lease")
        self.lease = lease
        self._challenge = None

    def _check(self, now: int) -> int:
        lease = self.lease
        if (
            self.pid != os.getpid()
            or not lease
            or lease.request.session != self.id
            or now < self._last
            or configured() != "pool"
            or os.getenv("FORVEN_ENV", "").strip().lower() == "beta"
            or self.key != self.packet.key
            or self.release != self.p.key
            or self.signer != self.trust.target.signer
            or self.network != self.trust.target.network
            or now >= self.m.protect_until_ms
        ):
            raise Conflict("signer_fenced")
        lease.check(self.trust, lease.request, now)
        self._last = now
        return min(lease.seal.expires_ms, self.m.protect_until_ms)

    def open(self) -> Writer:
        """Every startup rotates the writer. Never automatically resume a running account."""
        now = self.clock()
        self._check(now)
        if self._opened:
            raise Conflict("writer_already_open")
        c = self.c
        w = self.writer
        with write(c):
            row = c.execute(
                "SELECT account,network,epoch,policy,state,last_ms FROM pool_owners"
            ).fetchall()
            saved = c.execute(
                "SELECT epoch,packet,release,design,provision FROM hl_scopes ORDER BY epoch DESC LIMIT 1"
            ).fetchone()
            if bool(row) != bool(saved):
                raise Conflict("private_scope_missing")
            if row and saved[0] != row[0][2]:
                raise Conflict("private_scope_inconsistent")
            if (
                saved
                and w.epoch == saved[0]
                and (self.key, self.release, self.m.design, self.m.provision)
                != tuple(saved[1:])
            ):
                raise Conflict("epoch_reuse")
            if saved and saved[0] != w.epoch:
                prior = pool_rollout.active(c, w.account)
                if (
                    self.p.change not in ("renew", "market", "cohort")
                    or w.epoch != saved[0] + 1
                    or self.p.previous != saved[2]
                    or self.m.provision == saved[4]
                    or not prior
                    or prior.key != self.p.previous
                    or not self.m.carries(prior, saved[3])
                    or self.p.change != "renew"
                    and (
                        pool_rollout.cycles(c, prior, now)
                        < pool_rollout.EXPANSION_CYCLES
                        or any(
                            pool_lifecycle.get(c, w.account, k)
                            for k in self.p.bindings.keys() - prior.bindings.keys()
                        )
                    )
                    or self.p.mandate != prior.mandate
                    or self.p.expires_ms <= prior.expires_ms
                    or not self.p.start_ms <= now < self.p.expires_ms
                    or not ownership.clean(c, w.account)
                    or row[0][4] != "paused"
                    or c.execute("SELECT incident FROM pool_owners").fetchone()[0]
                    or self.packet.certification.checked_ms < row[0][5]
                    or any(
                        not (state := pool_lifecycle.get(c, w.account, k))
                        or state.grant
                        or state.holds
                        or state.stage == "paper"
                        or state.binding != prior.bindings[k]
                        for k in prior.bindings
                    )
                ):
                    raise Conflict("renewal_requires_clean_paused_predecessor")
                c.execute(
                    "UPDATE pool_owners SET epoch=?,expires_ms=? WHERE account=?",
                    (w.epoch, self.p.expires_ms, w.account),
                )
                row = c.execute(
                    "SELECT account,network,epoch,policy,state,last_ms FROM pool_owners"
                ).fetchall()
            if not saved or saved[0] != w.epoch:
                c.execute(
                    "INSERT INTO hl_scopes VALUES(?,?,?,?,?,?)",
                    (
                        w.epoch,
                        self.key,
                        self.release,
                        self.m.design,
                        self.m.provision,
                        now,
                    ),
                )
            if not row:
                if self.p.change != "pilot" or now >= self.p.expires_ms:
                    raise Conflict("initial_pilot_required")
                c.execute(
                    """INSERT INTO pool_owners(account,epoch,holder,network,mode,generation,policy,
                    expires_ms,last_ms,state) VALUES(?,?,?,?,'pool',0,?,?,?,'paused')""",
                    (
                        w.account,
                        w.epoch,
                        identity(w.token),
                        self.network,
                        self.p.policy,
                        self.p.expires_ms,
                        now,
                    ),
                )
            else:
                if (
                    len(row) != 1
                    or tuple(row[0][:3]) != (w.account, self.network, w.epoch)
                    or row[0][5] > now
                    or row[0][3] != self.p.policy
                ):
                    raise Conflict("owner_migration_required")
                c.execute(
                    """UPDATE pool_owners SET holder=?,generation=generation+1,last_ms=?,
                    state=CASE WHEN state='running' THEN 'paused' ELSE state END WHERE account=?""",
                    (identity(w.token), now, w.account),
                )
            c.execute("UPDATE hl_identity SET session=? WHERE id=1", (self.id,))
            self._opened = True
            for intent, at in c.execute(
                "SELECT intent,sent_ms FROM pool_orders WHERE terminal_ms IS NULL AND account=?",
                (w.account,),
            ).fetchall():
                if at is None:
                    pool_orders.unsent(c, w, intent, now, "signer_restart")
                else:
                    pool_orders.acknowledge(
                        c, w, intent, now, venue_id=None, status="unknown"
                    )
            event(
                c,
                w.account,
                identity("signer-start", self.id),
                "signer_start",
                self.release,
                now,
                now,
                {"epoch": w.epoch, "session": self.id, "release": self.release},
            )
        return w

    def controls(self, now: int) -> Pulse:
        witness = self.read_controls()
        p = witness.pulse
        witness.seal.check(self.trust, "pulse", p.key, now)
        if (
            p.packet != self.key
            or p.session != self.id
            or p.account != self.p.account
            or p.policy != self.p.policy
            or not p.as_of_ms <= witness.seal.issued_ms <= now
            or now - p.as_of_ms > 3000
            or p.as_of_ms < self._pulse_ms
            or p.as_of_ms == self._pulse_ms
            and p.key != self._pulse_id
        ):
            raise Conflict("controls_stale")
        self._pulse_ms, self._pulse_id = p.as_of_ms, p.key
        self._pulse_end = witness.seal.expires_ms
        return p

    def watchdog(self, now: int) -> int:
        self._watch_until_ms = 0
        try:
            report = self.read_watch()
            if not report:
                raise Conflict("watchdog_required")
            end = report.validate_for(self.trust, self.key, self.id, now)
        except (ValueError, OSError):
            raise Conflict("watchdog_required") from None
        h = report.health
        if (
            h.at_ms < self._watch_ms
            or h.at_ms == self._watch_ms
            and h.key != self._watch_key
        ):
            raise Conflict("watchdog_regression")
        self._watch_ms, self._watch_key = h.at_ms, h.key
        self._watch_until_ms = end
        return end

    def entry_funding(self) -> None:
        # A still-unattributed net-zero hour holds fresh entries. It must
        # never veto a previously authorized exit of an offsetting leg.
        if self.c.execute(
            "SELECT 1 FROM hl_offset_funding WHERE proof IS NULL LIMIT 1"
        ).fetchone():
            raise Conflict("funding_pending")

    def authority(self, now: int, *, growth: bool) -> int:
        deadline = self._check(now)
        local = self.emergency()
        if local not in ("running", "reduce_only") or local == "reduce_only" and growth:
            raise Conflict("local_interlock")
        if not growth:
            return deadline
        if journal.quarantined(self.c):
            raise Conflict("wallet_unverified")
        pulse = self.controls(now)
        if (
            not self.p.start_ms <= now < self.p.expires_ms
            or self.network == "mainnet"
            and os.getenv("FORVEN_ALLOW_MAINNET", "") != "1"
            or pulse.emergency
            and not self.c.execute(
                "SELECT 1 FROM hl_emergencies WHERE id=?", (pulse.emergency.key,)
            ).fetchone()
            or pulse.action != "running"
            or pulse.blockers
            or not pulse.confirmed
            or not CONTROL_CHECKS <= pulse.check_receipts.keys()
            or pulse.entries_until_ms <= now
        ):
            raise Conflict("live_controls_held")
        return min(
            deadline,
            self.p.expires_ms,
            pulse.entries_until_ms,
            self._pulse_end,
            self.watchdog(now),
            pulse.as_of_ms + 3001,
        )

    def verify(
        self,
        conn: sqlite3.Connection,
        writer: Writer,
        now: int,
        effect: Effect | None,
        increases_net: bool,
    ) -> None:
        if (
            not self._opened
            or conn is not self.c
            or writer is not self.writer
            or self.pid != os.getpid()
            or conn.execute("SELECT session FROM hl_identity WHERE id=1").fetchone()[0]
            != self.id
        ):
            raise Conflict("foreign_writer")
        if effect in ("open", "leverage"):
            self.entry_funding()
        if effect:
            self.authority(now, growth=effect in ("open", "leverage") or increases_net)

    def confirm(
        self, action: str, subject: str, digest: str, actor: str, now: int
    ) -> None:
        if (
            not self._command
            or self._command[:4] != (action, subject, digest, actor)
            or now >= self._command[4]
        ):
            raise Conflict("unsigned_operator_command")
        self._command = None
