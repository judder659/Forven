"""Offline preflight and operator-facing cutover checklist. No profile discovery."""

from __future__ import annotations
from pathlib import Path
from typing import Any

from forven.exchange.pool_live import authority as auth, display, relay, watchdog
from forven.exchange.pool_live.transport import utc_ms
from forven.portfolio.ledger import Conflict
from forven.exchange.pool_live.supervisor import reason


from forven.exchange.pool_live.display import verify as verify


def preflight(
    trust_path: Path | None = None,
    approval_path: Path | None = None,
    public_path: Path | None = None,
    alert_path: Path | None = None,
) -> dict[str, Any]:
    now = utc_ms()
    build = auth.build_id()
    report: dict[str, Any] = {
        "schema": 1,
        "at_ms": now,
        "build": build,
        "mode": "read_only",
        "venue_contacted": False,
        "activation_allowed": False,
        "default": "paper",
        "checks": {},
    }
    checks = report["checks"]
    checks.update(
        dict.fromkeys(
            (
                "trust",
                "approval",
                "build_and_scope",
                "registration",
                "prospective_results",
                "venue_recovery_and_backup",
                "operator_and_review",
                "current_runtime",
                "paper_cohort",
                "guardian",
                "watchdog",
                "live_controls",
                "venue_handoff",
                "protection",
                "entry_permission",
            ),
            "unobserved",
        )
    )
    try:
        if trust_path is None:
            checks["trust"] = "not_configured"
            raise Conflict("external_trust_required")
        trust = relay.document(trust_path, auth.Trust)
        report.update(network=trust.target.network, account=trust.target.account.key)
        checks["trust"] = "verified"
        if approval_path is None:
            checks["approval"] = "not_configured"
            raise Conflict("reviewed_packet_required")
        signed = relay.document(approval_path, auth.Approved)
        a = signed.packet
        m = a.mandate
        p = m.proposal
        report.update(
            packet=a.key,
            release=p.key,
            cohort=len(m.cohort),
            design=m.design,
            starts_ms=p.start_ms,
            expires_ms=p.expires_ms,
            protect_until_ms=m.protect_until_ms,
        )
        checks["approval"] = "parsed"
        m.check(trust, build)
        checks["build_and_scope"] = "verified"
        a.registration.check(
            trust, "register", a.declaration.key, a.declaration.standards.evaluation_ms
        )
        checks["registration"] = "verified"
        a.observed.check(trust, "observations", a.study.key, a.evidence.reviewed_ms)
        a.study.check(a.declaration, a.evidence)
        a.evidence.check(p, now)
        checks["prospective_results"] = "verified"
        report["evidence"] = {
            "days": len(a.study.days),
            "signals": len(a.study.signals),
            "fills": a.study.fills,
            "settled": a.study.settled,
            "maximum_stop_ms": a.study.max_stop_ms,
            "p95_latency_ms": a.study.p95_latency_ms,
            "source": a.study.source,
        }
        a.certification.check(m, a.evidence, now)
        checks["venue_recovery_and_backup"] = "attested"
        signed.check(trust, build, now)
        checks["operator_and_review"] = "verified"
        checks["approval"] = "verified"
        report["packet_verified"] = True
        if public_path is None:
            raise Conflict("current_runtime_unobserved")
        v = verify(
            relay.document(public_path, display.Published),
            trust,
            now,
            packet=a.key,
            build=build,
        )
        checks["current_runtime"] = "verified"
        report.update(
            posture=v.state,
            incident=v.incident,
            runtime_blockers=v.blockers,
            observation_ms=v.observation_ms,
        )
        checks["paper_cohort"] = (
            "verified"
            if (
                len(v.roster) == len(m.cohort)
                and {c.strategy for c in v.roster} == set(p.bindings)
                and all(x.stage != "paper" and not x.holds for x in v.roster)
            )
            else "held"
        )
        checks["guardian"] = "verified" if (v.lease_until_ms or 0) > now else "held"
        checks["live_controls"] = (
            "verified"
            if v.controls_ms and 0 <= now - v.controls_ms < 3000 and not v.blockers
            else "held"
        )
        checks["venue_handoff"] = (
            "observed"
            if (
                v.active
                and v.connected
                and v.feed_current
                and v.feed_ms
                and 0 <= v.at_ms - v.feed_ms <= m.max_mark_age_ms
                and not v.outstanding_funding
                and not v.due_count
                and not any(x.due_ms is not None for x in v.legs)
                and not v.pending
                and v.observation_ms
                and 0 <= now - v.observation_ms < 60000
                and v.card.release == p.key
                and v.card.epoch == p.epoch
            )
            else "held"
        )
        checks["protection"] = (
            "observed"
            if len(v.markets) == len(p.routes)
            and {x.asset for x in v.markets} == set(p.routes)
            and all(
                x.covered
                and x.deadline_ms is None
                and x.venue == x.long - x.short
                and bool(x.venue) == bool(x.stop)
                and (
                    not x.venue
                    or x.confirmation_ms
                    and 0 <= now - x.confirmation_ms < 60_000
                )
                for x in v.markets
            )
            else "held"
        )
        checks["watchdog"] = "held"
        if alert_path:
            receipt = relay.document(alert_path, watchdog.Alert)
            receipt.validate_for(trust, a.key, v.session, now)
            if (
                receipt.health.source_ms
                and 0 <= now - receipt.health.source_ms < 5000
                and not receipt.health.attention
                and v.watch_ms
                and v.watch_until_ms
                and v.watch_ms <= now < v.watch_until_ms <= v.watch_ms + 3000
            ):
                checks["watchdog"] = "verified"
        checks["entry_permission"] = (
            "evaluated_per_order"
            if v.state == "running"
            and not v.incident
            and not v.blockers
            and p.start_ms <= now < p.expires_ms
            else "held"
        )
        if "held" in checks.values():
            raise Conflict("current_runtime_held")
        report["status"] = "monitored"
        return report
    except (ValueError, OSError, ArithmeticError, TypeError) as exc:
        report.update(status="blocked", reason=reason(exc))
        return report
