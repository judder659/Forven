"""Five disposable approval roles, one ephemeral test wallet and three private databases."""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from eth_account import Account

from forven.exchange.pool_live import authority as a
from forven.exchange.pool_live import custody, journal, watchdog
from forven.exchange.pool_live.session import CONTROL_CHECKS, Pulse, Session, Witness
from forven.exchange.pool_live.transport import Network, Target
from forven.portfolio import pool_rollout as roll
from forven.portfolio.history import Standards
from forven.portfolio.models import identity
from forven.portfolio.pool_example import example
from forven.portfolio.pool_lifecycle import Access
from forven.portfolio.pool_paper import DAY, PaperPolicy, Tracking
from tests.pool_release import evidence
from tests.pool_venue import NOW, Venue

BUILD = identity("offline-only-build")


class Lab:
    def __init__(
        self,
        network: Network = "testnet",
        *,
        venue: type[Venue] = Venue,
        unified: bool = False,
    ) -> None:
        self.principals = {
            k: Ed25519PrivateKey.generate()
            for k in ("operator", "observer", "guardian", "reviewer", "watchdog")
        }
        self.account = Account.create()
        self.target = Target(
            network=network,
            owner="0x" + "11" * 20,
            agent=self.account.address.lower(),
            account_mode="unified" if unified else "standard",
            other_dexes=("other",) if unified else (),
        )
        self.trust = a.Trust(
            target=self.target,
            deployment=identity("deployment"),
            **{
                k: a.Principal(
                    name="lab-" + k, public=key.public_key().public_bytes_raw().hex()
                )
                for k, key in self.principals.items()
            },
        )
        self.v = venue(self.target)
        self.c, self.anchor, self.guard = (
            sqlite3.connect(":memory:", isolation_level=None) for _ in range(3)
        )
        journal.install(self.c, self.anchor, self.trust)
        custody.guardian_schema(self.guard)
        self.local = "running"
        self.pulse_change: dict[str, Any] = {}
        self.m = self.mandate()
        self.approved = self.approve(self.m)
        self.session = self.boot()

    @property
    def now(self) -> int:
        return self.v.now

    def mandate(self) -> a.Mandate:
        t = self.target
        b, s = example(Decimal(2000), at=NOW, limits=self.v.collector.limits)
        i = b.intents[0].model_copy(
            update={"scope": t.scope, "metadata_revision": self.v.route.revision}
        )
        term = next(iter(s.requests.values()))
        term = term.model_copy(
            update={
                "contract": term.contract.model_copy(
                    update={
                        "known_ms": NOW - 60 * DAY,
                        "position_rules": term.contract.position_rules.model_copy(
                            update={"max_holding_ms": None}
                        ),
                    }
                )
            }
        )
        pol = b.policy.model_copy(
            update={
                "scope": t.scope,
                "effective_ms": NOW - 60 * DAY,
                "expires_ms": NOW + 5 * DAY,
                "gross_fallback": True,
                "max_age_ms": 1000,
            }
        )
        spec = Tracking(
            strategy=i.strategy_id,
            result=i.result_revision,
            source="source",
            engine="v1",
            asset=i.asset,
            timeframe=i.timeframe,
            family=i.family,
            contract=identity(term.contract),
            pace=1,
            bound_ms=term.contract.known_ms,
            started_ms=NOW - 16 * DAY,
            promotion_evidence=True,
            policy=PaperPolicy.preset(),
        )
        account = t.account.key
        access = Access(
            scope=account,
            binding=spec.key,
            policy=identity(pol, s.limits),
            mandate="scoped-test",
            effective_ms=NOW - 1000000,
            expires_ms=NOW + 2 * DAY,
            gate_revision=identity("admission"),
            blockers=(),
            entry_allowed=True,
            authorized_tiers=term.tiers,
            normal_allowed=True,
            graduation_allowed=False,
            demotion_allowed=True,
        )
        candidate = a.Candidate(
            tracking=spec,
            access=access,
            template=i,
            terms=term,
            drawdown_usd=10,
            report_version="approved",
            holdout="sealed",
        )
        p = roll.Proposal(
            network=t.network,
            venue="hyperliquid_unified"
            if t.account_mode == "unified"
            else "hyperliquid_cross",
            account=account,
            epoch=2,
            build=BUILD,
            policy=access.policy,
            mandate=access.mandate,
            operator=self.trust.operator.name,
            incident_contact="lab",
            response_plan="drill",
            change="pilot",
            start_ms=NOW - 120000,
            expires_ms=NOW + DAY,
            min_equity=1500,
            max_equity=2500,
            protection=identity(s.limits, pol.gap_fraction),
            stress_fraction=s.limits.total,
            max_loss_usd=20,
            max_cost_bps=50,
            bindings={spec.strategy: spec.key},
            contracts={spec.strategy: roll.contract_key(i, term)},
            routes={"BTC": identity(self.v.route)},
            leverage={"BTC": 1},
            automatic_entry=True,
            automatic_graduation=False,
            automatic_demotion=True,
            allow_reopen=True,
            paused_exits=False,
        )
        return a.Mandate(
            proposal=p,
            policy=pol,
            limits=s.limits,
            routes=(self.v.route,),
            cohort=(candidate,),
            max_fee_bps=5,
            max_mark_age_ms=1000,
            max_scan_age_ms=30000,
            deployment=self.trust.deployment,
            agent=t.signer,
            provision=identity("host-A"),
            protect_until_ms=NOW + 2 * DAY,
            protective_budget=15,
            atomic_replace=True,
            web_emergency_flatten=getattr(self, "web_emergency_flatten", False),
        )

    def seal(
        self,
        purpose: a.Purpose,
        key: str,
        start: int | None = None,
        end: int | None = None,
    ) -> a.Seal:
        issued = self.now if start is None else start
        expires = NOW + 3 * DAY if end is None else end
        sig = self.principals[a.ROLE[purpose]].sign(
            a.message(self.trust, purpose, key, issued, expires)
        )
        return a.Seal(issued_ms=issued, expires_ms=expires, signature=sig.hex())

    def approve(self, m: a.Mandate) -> a.Approved:
        p = m.proposal
        end = NOW // DAY * DAY
        start = end - 10 * DAY
        s = Standards(
            declared_ms=start - 1000,
            development_end_ms=start - 2000,
            evaluation_ms=start,
            end_ms=end,
            primary="pool",
            benchmark="strict",
            min_daily_gain_usd=".05",
            operating_cost_usd_per_day=".01",
            block_days=2,
            min_blocks=4,
            min_regimes=2,
            min_participation=".05",
            max_drawdown=".05",
            max_tail_loss_usd=5,
            max_p95_latency_ms=500,
            max_shortfall_bps=3,
            horizon_after_decision_ms=500,
            markout_after_arrival_ms=400,
            benchmark_tolerance_ms=50,
            comparisons=1,
            rationale="test",
        )
        protocol = a.Protocol(
            design=m.design,
            standards=s,
            schedule=identity("schedule"),
            expected_by_day=(24,) * 10,
            campaign=identity("paired-campaign"),
            source=identity("scans"),
            min_families=1,
            cash_benchmark=False,
        )
        days = tuple(
            a.SessionDay(
                day=d,
                candidate=3,
                incumbent=2,
                adverse_candidate=2,
                adverse_incumbent=1,
                cash=0,
                expected=24,
                observed=24,
                regime="up" if d % 2 else "down",
                source=identity("day", d),
            )
            for d in range(start // DAY, end // DAY)
        )
        study = a.Results(
            protocol=protocol.key,
            source="prospective_hl",
            archive=identity("archive"),
            trace=identity("trace"),
            signals=tuple(identity("signal", j) for j in range(25)),
            days=days,
            peak_holding_ms=DAY,
            families={"trial": "1"},
            fills=12,
            benchmark_fills=10,
            adverse_benchmark_fills=9,
            adverse_fills=12,
            settled=6,
            participation=".3",
            worst_drawdown=".01",
            tail_loss_usd=1,
            p95_latency_ms=100,
            shortfall_bps=1,
            max_stop_ms=100,
            faults=(),
        )
        cert = a.Certification(
            network=p.network,
            deployment=m.deployment,
            owner=p.account,
            build=p.build,
            inventory=identity("inventory"),
            remote_backup=identity("backup"),
            restore=identity("backup"),
            compatibility=identity("rollback"),
            prior_revocation=identity("revoked"),
            sole_custody=identity("agent"),
            response_drill=identity("drill"),
            scope=m.design,
            routes={
                "BTC": {
                    k: identity(k)
                    for k in "ioc_buy ioc_sell partial stop_long stop_short atomic_modify stop_trigger flat_cancel minimum_recovery gap_reduction timeout restart funding cross_margin net_flat reopen_long reopen_short staged_reversal".split()
                }
            },
            unresolved=(),
            checked_ms=NOW - 180000,
            expires_ms=NOW + 2 * DAY,
        )
        if self.target.account_mode == "unified":
            for k in (
                "unified_collateral",
                "other_dexes",
                "mode_change",
                "unified_settlement",
            ):
                cert.routes["BTC"][k] = identity("test", k)
            if not self.v.route.cross:
                del cert.routes["BTC"]["cross_margin"]
                cert.routes["BTC"]["isolated_margin"] = self.v.route.isolated_proof
        for n in self.v.route.residual_lots:
            for side in ("buy", "sell"):
                for action in ("ioc", "stop"):
                    label = f"residual_{action}_{side}_{n}"
                    cert.routes["BTC"][label] = identity(label)
        proof = evidence(p, NOW - 170000).model_copy(
            update={
                "inventory": cert.inventory,
                "backup": cert.remote_backup,
                "restored": cert.restore,
                "study": study.key,
                "trace": study.trace,
                "window_start": start,
                "window_end": end,
                "monitored_ms": end - start,
                "eligible_signals": study.signals,
                "reviewed_by": self.trust.reviewer.name,
                "expires_ms": NOW + 2 * DAY,
            }
        )
        packet = a.Packet(
            mandate=m,
            declaration=protocol,
            registration=self.seal("register", protocol.key, start - 50),
            study=study,
            observed=self.seal("observations", study.key, end),
            certification=cert,
            evidence=proof,
        )
        review = self.seal("review", packet.key, NOW - 150000)
        return a.Approved(
            packet=packet,
            review=review,
            operator=self.seal("mandate", identity(packet.key, review), NOW - 130000),
        )

    def pulse(self) -> Witness:
        s = self.session
        p = Pulse(
            packet=s.key,
            account=s.p.account,
            session=s.id,
            as_of_ms=self.now,
            generation=identity("controls"),
            action="running",
            entries_until_ms=s.p.expires_ms,
            policy=s.p.policy,
            check_receipts={k: identity(k) for k in CONTROL_CHECKS},
            blockers=(),
            confirmed=True,
        )
        p = p.model_copy(update=self.pulse_change)
        return Witness(pulse=p, seal=self.seal("pulse", p.key))

    def health(self) -> watchdog.Alert:
        h = watchdog.Health(
            packet=self.session.key,
            session=self.session.id,
            at_ms=self.now,
            alarms=(),
            attention=(),
            source=identity("test-watch"),
            source_ms=self.now,
        )
        return watchdog.Alert(
            health=h, seal=self.seal("watch", h.key, end=self.now + 3000)
        )

    def boot(self) -> Session:
        return Session(
            self.c,
            self.anchor,
            self.trust,
            self.approved,
            BUILD,
            self.pulse,
            lambda: self.local,
            self.health,
            lambda hour: None,
            self.v.clock,
        )

    def renew(self) -> custody.Lease:
        q = self.session.challenge()
        lease = custody.issue(
            self.guard,
            self.trust,
            self.approved,
            q,
            self.now,
            self.principals["guardian"],
        )
        self.session.accept(lease)
        return lease

    def start(self) -> None:
        self.renew()
        self.session.open()
