"""Serialized pilot event loop. Local vetoes, protection and reconciliation precede growth."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from forven.exchange.pool_live import (
    controls,
    coverage,
    custody,
    display,
    journal,
    relay,
    signals,
)
from forven.exchange.pool_live.coordinator import Coordinator, Step
from forven.exchange.pool_live.gateway import Dispatch
from forven.exchange.pool_live.session import Witness
from forven.exchange.pool_live.stream import Stream
from forven.portfolio import (
    ownership,
    pool_ledger as ledger,
    pool_rollout as rollout,
    pool_lifecycle as life,
    pool_maintenance as maintenance,
)
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import identity
from forven.portfolio.pool_models import Decision


def reason(e: Exception) -> str:
    if isinstance(e, Conflict) and re.fullmatch(r"[a-z][a-z0-9_]{1,95}", str(e)):
        return str(e)
    return (
        "private_store_error"
        if isinstance(e, (OSError, sqlite3.DatabaseError))
        else "unverified_input"
    )


def interlock(root: Path) -> str:
    for name, posture in (("HALT", "halted"), ("REDUCE_ONLY", "reduce_only")):
        try:
            (root / name).lstat()
        except FileNotFoundError:
            continue
        return posture
    custody.directory(root)
    return "running"


def witness(box: relay.Spool) -> Witness:
    data = box.read("pulse", Witness)
    if not data:
        raise Conflict("control_witness_missing")
    return data


class Supervisor:
    """No timers or threads can emit orders. A single call runs at most one dispatch."""

    def __init__(self, runner: Coordinator, box: relay.Spool, stream: Stream) -> None:
        s = runner.s
        if (
            stream.target != s.trust.target
            or set(stream.assets) != set(s.p.routes)
            or stream.age != s.m.max_mark_age_ms
        ):
            raise Conflict("different_stream_requested")
        self.runner, self.s, self.box, self.stream = runner, s, box, stream
        self.renewal = relay.Renewal(s, box)
        self.budget = runner.collector.info.budget
        self._read_local = s.emergency
        s.emergency = self._interlock
        s.on_withhold = self._take_veto
        self.opened = False
        self.roles_ms = 0
        self.latest: Step | None = None
        self.first: int | None = None
        self.choices: tuple[display.Choice, ...] = ()
        self.decisions: dict[str, Decision] = {}
        self.attempts = 0
        self.last_attempt = 0
        self.next_probe = 0
        self.next_display = 0
        self.probe_due = True
        self.read_pending = False
        self.gaps = 0
        self.locked = False
        self.signal = ""
        self.command = ""
        self.enrolled: set[str] = set()
        self.ineligible: dict[str, str] = {}
        self.request: str | None = None
        self.result: str | None = None
        self.error: str | None = None
        self.notice: str | None = None
        self._reviewing: str | None = None

    def _interlock(self) -> str:
        posture = self._read_local()
        if posture == "halted":
            return posture
        # The operator may have delivered a veto while the venue was being
        # rechecked or while the SDK signed the message. Observe it on every
        # authority check, including the final one before transport. An
        # unreadable envelope must not take down reduce-only maintenance.
        try:
            incoming = self._directive()
        except (ValueError, OSError):
            return "reduce_only"
        if incoming and identity(incoming) != self._reviewing:
            i = incoming.instruction
            if (
                i.action == "halt"
                and i.subject == self.s.p.account
                and incoming.seal.expires_ms - incoming.seal.issued_ms <= 300_000
                and all(
                    getattr(i, k) == v
                    for k, v in controls.state(self.s.c, self.s.p.account).items()
                )
            ):
                return "halted"
            return "reduce_only"
        if (
            posture != "running"
            or self.locked
            or not 0 <= self.s.clock() - self.roles_ms <= 300_000
            or not self.stream.permit(self.s)
        ):
            return "reduce_only"
        return "running"

    def _take_veto(self) -> None:
        """Run only scope-checked, non-dispatching safety actions."""
        try:
            incoming = self._directive()
            if incoming and incoming.instruction.action in (
                "halt",
                "pause",
                "reduce_only",
                "revoke",
            ):
                self._apply(incoming, None)
        except (ValueError, OSError, ArithmeticError, sqlite3.DatabaseError) as exc:
            # Still finalize a proven non-send. The incident blocks new risk.
            self.notice = reason(exc)

    def _latch(self, code: str) -> None:
        s = self.s
        if not self.opened:
            return
        with custody.write(s.c):
            now = s.clock()
            row = ownership.authorize(s.c, s.writer, now)
            if not row["incident"]:
                ownership.advance(s.c, s.writer, now, incident=code)
                journal.audit(s.c, now, "safety_hold", {"code": code})

    def _emergency(self, now: int) -> None:
        # An unavailable observer must never prevent a risk-reducing action.
        s = self.s
        try:
            pulse = s.controls(now)
        except (ValueError, OSError):
            return
        event = pulse.emergency
        if (
            not event
            or s.c.execute(
                "SELECT 1 FROM hl_emergencies WHERE id=?", (event.key,)
            ).fetchone()
        ):
            return
        with custody.write(s.c):
            row = ownership.authorize(s.c, s.writer, now)
            # Only an operator-and-reviewer approved automatic response may
            # flatten a fresh request. Stale requests still latch reduce-only.
            flatten = (
                s.m.web_emergency_flatten
                and row["snapshot_id"] == s.release
                and row["state"] != "halted"
                and event.packet == s.key
                and 0 <= now - event.at_ms <= 60_000
                and "system_paused" in pulse.blockers
                and "access_controls_missing" not in pulse.blockers
                and "operator_mode" not in pulse.blockers
                and self._read_local() == "running"
            )
            ownership.advance(
                s.c, s.writer, now, incident=row["incident"] or "emergency_requested"
            )
            if flatten:
                s.c.execute(
                    "UPDATE pool_owners SET state='flatten' WHERE account=?",
                    (s.p.account,),
                )
            result = controls.state(s.c, s.p.account)["prior_state"]
            s.c.execute(
                "INSERT INTO hl_emergencies VALUES(?,?,?,?,?)",
                (event.key, event.at_ms, now, pulse.key, result),
            )
            journal.audit(
                s.c,
                now,
                "emergency_request",
                {
                    "event": event,
                    "witness": pulse.key,
                    "policy": s.key,
                    "result": result,
                },
            )
        self.next_probe = self.next_display = 0
        self.probe_due = True

    def _status(self, *, force: bool = False) -> None:
        s = self.s
        now = s.clock()
        if now < self.next_display and not force:
            return
        blockers = [x for x in (self.error, self.notice) if x]
        if self.ineligible:
            blockers.extend(self.ineligible.values())
        try:
            p = s.controls(now)
            blockers.extend(p.blockers)
            if p.action != "running":
                blockers.append("entries_paused")
            s.authority(now, growth=True)
            s.entry_funding()
        except (ValueError, OSError) as exc:
            blockers.append(reason(exc))
        # Surface monitoring independently even while entries are already paused.
        try:
            s.watchdog(now)
        except (ValueError, OSError) as exc:
            blockers.append(reason(exc))
        if not self.roles_ms or now - self.roles_ms > 300_000:
            blockers.append("owner_role_unverified")
        if not self.stream.status(now)["reconciled"]:
            blockers.append("stream_reconciliation_required")
        if not self.latest or now - self.latest.cut.through_ms > 60_000:
            blockers.append("account_observation_stale")
        # A control can complete immediately after the read that validated
        # it. Project the committed control state instead of the earlier frame.
        current = controls.state(s.c, s.p.account)
        release = rollout.active(s.c, s.p.account)
        if not release:
            blockers.append("release_missing")
        elif release.key != s.release:
            blockers.append("release_changed")
        if current["prior_state"] != "running":
            blockers.append("entries_paused")
        if self.latest and self.latest.frame:
            # A recovery read deliberately has no new-entry rate allowance.
            blockers.extend(
                k
                for k in self.latest.frame.holds
                if k not in {"entries_paused", "release_missing", "release_changed"}
                and (k != "protection_capacity" or not self.latest.cut.recovery)
            )
        if self.read_pending:
            blockers.append("awaiting_order_proof")
        matches = {}
        if self.latest and current["prior_state"] in (
            "reduce_only",
            "flatten",
        ):
            for asset in s.p.routes:
                try:
                    facts = controls.match_review(s, self.latest.cut, asset)
                except Conflict:
                    continue
                matches[asset] = display.PairReview(
                    long=facts["long"],
                    short=facts["short"],
                    amount=facts["amount"],
                    mark=facts["mark"],
                    digest=identity("emergency_match", s.p.account, asset, facts),
                )
        card = display.Card(
            **current,
            packet=s.key,
            release=s.release,
            session=s.id,
            at_ms=now,
            first_observation_ms=self.first,
            previous_request=self.request,
            previous_result=self.result,
            exceptional_risk=self._exceptional_risk(now),
            matches=matches,
        )
        view = display.snapshot(
            s,
            self.stream,
            self.latest,
            card=card,
            blockers=tuple(blockers),
            choices=self.choices,
            result=self.result,
            room=self.budget.room(),
        )
        self.box.emit("status", view)
        self.box.emit("card", card)
        self.next_display = now + 1000

    def _exceptional_risk(self, now: int) -> dict[str, str]:
        risks = {}
        for c in self.s.m.cohort:
            key = c.tracking.key
            state = life.get(self.s.c, self.s.p.account, c.tracking.strategy)
            decision = self.decisions.get(key)
            if not state or not decision or decision.reasons != ("normal_only",):
                continue
            try:
                risks[key] = life.exception_facts(
                    state,
                    c.access,
                    decision,
                    now + 1,
                    now,
                    self.s.m.limits.consent_ttl_ms,
                    recorded_ms=controls.review_time(self.s, decision),
                )["risk"]
            except Conflict:
                continue
        return risks

    def _enroll(self) -> None:
        s = self.s
        for c in s.m.cohort:
            key = c.tracking.key
            if key in self.enrolled:
                continue
            if life.get(s.c, s.p.account, c.tracking.strategy):
                self.enrolled.add(key)
                continue
            try:
                receipt = self.box.read("enroll-" + key, signals.Enrollment)
                if not receipt or receipt.paper.session != s.id:
                    continue
                if receipt.paper.binding != key:
                    raise Conflict("wrong_enrollment")
                if s.c.execute(
                    "SELECT 1 FROM hl_receipts WHERE id=?", (receipt.paper.key,)
                ).fetchone():
                    continue
                r = signals.enroll(s, receipt)
                if r.qualified:
                    self.enrolled.add(key)
                    self.ineligible.pop(key, None)
                else:
                    self.ineligible[key] = next(
                        iter(r.blockers or r.downstream), "paper_not_qualified"
                    )
            except (ValueError, OSError) as exc:
                self.ineligible[key] = reason(exc)

    def _directive(self) -> controls.Signed | None:
        s = self.s
        signed = self.box.read("command", controls.Signed)
        if not signed or identity(signed) == self.command:
            return None
        i = signed.instruction
        if i.session != s.id:
            return None
        signed.seal.check(s.trust, "command", i.key, s.clock())
        if i.packet != s.key or i.scope != s.p.account:
            raise Conflict("command_scope_changed")
        return signed

    def _apply(self, cmd: controls.Signed, step: Step | None) -> Dispatch | None:
        s = self.s
        i = cmd.instruction
        self.command = identity(cmd)
        self.request = i.request
        self.next_display = 0
        self.result = "command_rejected"
        decision = self.decisions.get(i.subject) if i.action == "exception" else None
        try:
            result = controls.execute(
                s,
                cmd,
                step.cut if step else None,
                decision=decision,
                boundary=step.frame.boundary if step and step.frame else None,
            )
        except (ValueError, OSError) as exc:
            self.result = reason(exc)
            if (
                i.action in ("pause", "reduce_only", "halt", "revoke")
                and self.result == "operator_state_changed"
            ):
                self._latch("operator_veto_changed")
            return None
        self.result = i.action
        if isinstance(result, maintenance.Ticket):
            if not step:
                raise Conflict("missing_leverage_snapshot")
            return Dispatch(step.cut, service=result)
        return None

    def _input(self) -> signals.Source | None:
        s = self.s
        data = self.box.read("signal", signals.Source)
        if not data or data.scan.key == self.signal or data.scan.session != s.id:
            return None
        if s.clock() >= data.seal.expires_ms:
            self.signal = data.scan.key
            self.notice = "scan_expired"
            return None
        data.validate_for(s, s.clock(), entry=False)
        return data

    def _protect_first(self) -> bool:
        s = self.s
        dirty = ownership.pending(s.c, s.p.account)
        due = bool(
            s.c.execute(
                "SELECT 1 FROM pool_exits WHERE account=? LIMIT 1", (s.p.account,)
            ).fetchone()
        )
        uncovered = bool(
            s.c.execute(
                "SELECT 1 FROM pool_protection WHERE account=? AND due_ms IS NOT NULL LIMIT 1",
                (s.p.account,),
            ).fetchone()
        )
        flattening = controls.state(s.c, s.p.account)["prior_state"] == "flatten"
        if flattening:
            book = ledger.legs(s.c, s.p.account)
            flattening = any(ledger.signed(book, asset) for asset in s.p.routes)
        return self.read_pending or dirty or due or uncovered or flattening

    def _sent(self, job: Dispatch) -> None:
        self.read_pending = True
        self.locked = False
        self.next_probe = self.s.clock() + 125
        self.attempts = 0
        result = self.runner.act(job)
        self.next_probe = self.s.clock() + 125
        self.next_display = 0
        self.notice = {
            "unknown": "delivery_unknown",
            "withheld": "signature_withheld",
        }.get(result.state)

    def _tick(self) -> None:
        s = self.s
        if not self.renewal.step():
            if self.opened:
                self._latch("lease_lost")
            self.error = "lease_required"
            return
        if not self.opened:
            s.open()
            self.opened = True
            self.error = None
        # Accepting a lease/opening the writer may advance its high-water time.
        s._check(s.clock())
        if self._read_local() != "running":
            self._latch("local_interlock")
        try:
            command = self._directive()
        except (ValueError, OSError) as exc:
            # An unverifiable inbox must never starve exit maintenance.
            self.notice = reason(exc)
            command = None
        self._reviewing = identity(command) if command else None
        if command and command.instruction.action in (
            "pause",
            "reduce_only",
            "halt",
            "revoke",
        ):
            self._apply(command, None)
            command = None
        self._emergency(s.clock())
        crossed = self.stream.drain(s, publish=False)
        net = self.stream.status(s.clock())
        pending = self._protect_first()
        book = ledger.legs(s.c, s.p.account)
        if self.gaps != net["gaps"]:
            self.gaps = net["gaps"]
            if pending or book:
                self._latch("market_stream_gap")
        if not pending:
            self._enroll()
        now = s.clock()
        if (
            (not self.roles_ms or now - self.roles_ms > 240000)
            and not pending
            and self.budget.room() > 800
        ):
            self.runner.collector.info.roles()
            self.roles_ms = s.clock()
        if not self.roles_ms and not pending and not book:
            return
        if not net["current"] and not (pending or book):
            return
        try:
            data = self._input()
        except (ValueError, OSError) as exc:
            self.notice = reason(exc)
            data = None
        # Exits in a signed reading may be relevant even if new risk is on hold.
        async_change = net["current"] and not net["reconciled"]
        exit_present = bool(book and data and signals.has_exit(s, data, book))
        urgent = pending or crossed or exit_present or async_change and bool(book)
        offset = self.runner.needs_reopen_check()
        periodic = not self.latest or now - self.latest.cut.through_ms >= 52_000
        if not (
            data or command or periodic or urgent or async_change or self.probe_due
        ):
            return
        if now < self.next_probe and not (crossed or exit_present and not pending):
            return
        wants_growth = bool(
            data and any(r.entry and not r.blocked for r in data.scan.reports)
        )
        # Price the actual account and market set, retaining the single-market
        # reserve and the full cost of repeat readings during a reversal.
        reader = self.runner.collector
        full_weight = max(186, reader.read_weight(boundary=False))
        final_weight = max(64, reader.read_weight(boundary=True))
        affordable = (
            self.budget.room()
            >= full_weight
            + final_weight
            + reader.recovery_reserve()
            + 8
            + 6 * len(journal.owned(s.c))
        )
        if wants_growth and not affordable:
            self.notice = "protection_request_reserve"
            if not (
                command
                or urgent
                or exit_present
                or periodic
                or async_change
                or self.probe_due
            ):
                return
        full = bool(
            not self.latest
            or command
            or offset
            or wants_growth
            and affordable
            and not pending
        )
        if not urgent and self.budget.room() < 580:
            self.notice = "protection_request_reserve"
            return
        self.last_attempt = now
        self.next_probe = now + 500
        self.probe_due = True
        fresh = self.runner.inspect(urgent=urgent, recovery=not full)
        self.stream.reconciled(net["revision"], s.clock())
        self.locked = False
        step = self.runner.evaluate(fresh, data)
        if data:
            self.signal = data.scan.key
        self.latest = step
        self.probe_due = False
        self.error = None
        self.notice = None
        self.read_pending = False
        if data:
            self.choices = (
                tuple(
                    display.Choice.build(d, fresh.view.at_ms)
                    for d in step.frame.decisions
                )
                if step.frame
                else ()
            )
            self.decisions = (
                {s.p.bindings[d.strategy]: d for d in step.frame.decisions}
                if step.frame
                else {}
            )
            self.next_display = 0
        if not step.frame:
            self._latch("account_reconciliation_required")
        if ownership.pending(s.c, s.p.account):
            self.attempts += 1
            self.next_probe = s.clock() + min(15000, 250 * 2 ** min(6, self.attempts))
            if s.c.execute(
                """SELECT 1 FROM pool_orders WHERE account=? AND terminal_ms IS NULL AND sent_ms<=?
                    UNION ALL SELECT 1 FROM pool_effects WHERE account=? AND settled_ms IS NULL AND started_ms<=? LIMIT 1""",
                (s.p.account, s.clock() - 10000, s.p.account, s.clock() - 10000),
            ).fetchone():
                self._latch("execution_unresolved")
        else:
            self.attempts = 0
            self.next_probe = 0
        if (
            self.first is None
            and (
                not (active := rollout.active(s.c, s.p.account))
                or active.key == s.p.previous
            )
            and not book
            and not step.repairs
            and not ownership.pending(s.c, s.p.account)
        ):
            self.first = controls.checkpoint(s, fresh).at_ms
            self.next_display = 0
        if step.repairs and not (
            command
            and command.instruction.action == "flatten"
            and coverage.unreachable(s, step.cut, step.repairs[0])
        ):
            job = self.runner.next_job(step)
        elif command and command.instruction.action in ("match", "flatten"):
            job = self._apply(command, step)
            if self.result in ("match", "flatten"):
                self.probe_due = True
                self.next_probe = 0
        elif step.frame and step.frame.due:
            job = self.runner.next_job(step)
        elif command:
            job = self._apply(command, step)
        else:
            job = self.runner.next_job(step)
        if job:
            self._sent(job)
        elif self._protect_first() and not self.next_probe and not self.probe_due:
            self.next_probe = s.clock() + 5000

    def tick(self) -> None:
        try:
            self._tick()
        except (ValueError, OSError, ArithmeticError, sqlite3.DatabaseError) as exc:
            self.error = reason(exc)
            self.locked = True
            self.probe_due = True
            self.next_probe = max(self.next_probe, self.s.clock() + 450)
            if self.error not in {
                "expired_account_cut",
                "torn_account_cut",
                "invalid_history_cut",
                "venue_read_unavailable",
                "venue_budget_exhausted",
                "protection_request_reserve",
                "expired_before_dispatch",
                "expired_at_transport",
                "controls_stale",
                "lease_required",
            }:
                self._latch(self.error)
        finally:
            self._reviewing = None
        if self.opened:
            self.stream.heartbeat(self.s)
            self._status()
