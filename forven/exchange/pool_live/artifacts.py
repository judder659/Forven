"""Assemble the scoped handoff from public receipts before either role signs.

Read only redacted evidence in an explicitly selected directory. These files
are not a way to observe a venue or the backup site. Independent reviewers
must establish the provenance and substance of every retained report.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Literal

from pydantic import StrictBool

from forven.exchange.pool_live import (
    authority as auth,
    custody,
    forward,
    capacity,
    facts,
)
from forven.exchange.pool_live.transport import Network
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Frozen, Key, Millis, identity
from forven.portfolio.pool_rollout import Evidence

# Files are selected exclusively by a fixed label or a lowercase digest.
COMMON = frozenset(
    (
        "inventory",
        "remote_backup",
        "restore",
        "compatibility",
        "prior_revocation",
        "sole_custody",
        "response_drill",
        "operator_ui",
    )
)


class Finding(Frozen):
    """A digest names the exact bytes of one redacted, retained report."""

    sha256: auth.Digest
    reference: Key
    observed_ms: Millis
    passed: StrictBool


class Census(Frozen):
    versions: dict[Key, auth.Digest]
    excluded: dict[Key, Key]
    eligible: dict[Key, Literal["trial", "normal_only"]]
    report_versions: dict[Key, Key]
    economic_legs: Millis
    carry: Millis
    open_orders: Millis
    unknown_effects: Millis
    venue_flat: StrictBool


class Restoration(Frozen):
    remote_destination: auth.Digest
    sent_manifest: auth.Digest
    received_manifest: auth.Digest
    restored_manifest: auth.Digest
    key_verified: StrictBool
    profile_complete: StrictBool
    sqlite_integrity: StrictBool
    foreign_keys: StrictBool
    wal_recovered: StrictBool
    journal_replayed: StrictBool
    offline: StrictBool
    signer_disabled: StrictBool
    rollback_compatible: StrictBool


class Dossier(Frozen):
    """No credentials, personal identifiers, backups or raw databases."""

    network: Network
    account: auth.Digest
    deployment: auth.Digest
    build: auth.Digest
    release: auth.Digest
    design: auth.Digest
    agent: auth.Digest
    study: auth.Digest
    checked_ms: Millis
    reviewed_ms: Millis
    expires_ms: Millis
    census: Census
    recovery: Restoration
    evidence: dict[Key, Finding]
    venues: dict[Key, dict[Key, Finding]]
    unresolved: tuple[Key, ...]
    unexplained: Millis
    unauthorized: Millis
    duplicates: Millis
    missed_stops: Millis
    mismatches: Millis

    def verify(self, m: auth.Mandate, r: forward.Report, now: int) -> None:
        p = m.proposal
        c = self.census
        b = self.recovery
        if (
            self.network != p.network
            or self.account != p.account
            or self.deployment != m.deployment
            or self.build != p.build
            or self.release != p.key
            or self.design != m.design
            or self.agent != m.agent
            or self.study != r.study.key
            or self.unresolved
            or any(
                (
                    self.unexplained,
                    self.unauthorized,
                    self.duplicates,
                    self.missed_stops,
                    self.mismatches,
                )
            )
            or set(self.evidence) != COMMON
            or set(self.venues) != set(p.routes)
            or not r.declaration.standards.end_ms
            <= self.checked_ms
            <= self.reviewed_ms
            <= now
            < self.expires_ms
            or self.expires_ms < p.expires_ms
        ):
            raise Conflict("handoff_scope_changed")
        if (
            c.economic_legs
            or c.carry
            or c.open_orders
            or c.unknown_effects
            or not c.venue_flat
            or set(c.versions) != set(p.bindings) | set(c.excluded)
            or set(p.bindings) & set(c.excluded)
            or set(c.eligible) != set(p.bindings)
            or c.report_versions
            != {a.tracking.strategy: a.report_version for a in m.cohort}
            or any(c.versions[k] != v for k, v in p.bindings.items())
        ):
            raise Conflict("unresolved_inventory")
        if not (
            b.sent_manifest == b.received_manifest == b.restored_manifest
            and b.key_verified
            and b.profile_complete
            and b.sqlite_integrity
            and b.foreign_keys
            and b.wal_recovered
            and b.journal_replayed
            and b.offline
            and b.signer_disabled
            and b.rollback_compatible
        ):
            raise Conflict("unverified_remote_recovery")

    def read(self, directory: Path) -> None:
        records = [
            *self.evidence.values(),
            *(rec for checks in self.venues.values() for rec in checks.values()),
        ]
        for rec in records:
            if not rec.passed or not 0 < rec.observed_ms <= self.checked_ms:
                raise Conflict("evidence_check_incomplete")
        if (
            self.evidence["remote_backup"].observed_ms
            > self.evidence["restore"].observed_ms
        ):
            raise Conflict("invalid_restore_sequence")
        for digest in {f.sha256 for f in records}:
            try:
                raw = custody.read_file(directory / (digest + ".receipt"), secret=True)
            except (ValueError, OSError):
                raise Conflict("evidence_file_unavailable") from None
            if not raw.strip() or hashlib.sha256(raw).hexdigest() != digest:
                raise Conflict("evidence_bytes_changed")


def assemble(
    directory: Path | None,
    trust: auth.Trust,
    m: auth.Mandate,
    r: forward.Report,
    build: str,
    now: int,
) -> auth.Packet:
    if directory is None:
        raise Conflict("redacted_evidence_required")
    m.check(trust, build)
    custody.directory(directory)
    d = Dossier.model_validate(
        custody.decode(custody.read_file(directory / "dossier.json", secret=True))
    )
    d.verify(m, r, now)
    d.read(directory)
    view = facts.AccountView.model_validate(
        custody.decode(custody.read_file(directory / "account.json", secret=True))
    )
    fit = capacity.survey(m, view)
    if not (
        r.declaration.standards.end_ms
        <= view.at_ms
        <= d.checked_ms
        <= view.at_ms + 60_000
        and fit.eligible() == d.census.eligible
    ):
        raise Conflict("initial_fit_changed")
    p = m.proposal
    # Bind the exact reports and their interpretation to the review. The
    # restore and remote backup must identify the same complete manifest.
    bundle = identity("hl-verified-reports-v1", d, fit)
    shared = identity(
        bundle, d.evidence["remote_backup"], d.evidence["restore"], d.recovery
    )
    cert = auth.Certification(
        network=p.network,
        deployment=m.deployment,
        owner=p.account,
        build=p.build,
        scope=m.design,
        inventory=identity(bundle, d.evidence["inventory"], d.census),
        remote_backup=shared,
        restore=shared,
        compatibility=identity(bundle, d.evidence["compatibility"]),
        prior_revocation=identity(bundle, d.evidence["prior_revocation"]),
        sole_custody=identity(bundle, d.evidence["sole_custody"]),
        response_drill=identity(
            bundle, d.evidence["response_drill"], d.evidence["operator_ui"]
        ),
        routes={
            asset: {k: identity(bundle, asset, k, v) for k, v in checks.items()}
            for asset, checks in d.venues.items()
        },
        unresolved=d.unresolved,
        checked_ms=d.checked_ms,
        expires_ms=d.expires_ms,
    )
    s = r.declaration.standards
    r.study.assess(r.declaration)
    evidence = Evidence(
        proposal=p.key,
        reviewed_by=trust.reviewer.name,
        reviewed_ms=d.reviewed_ms,
        expires_ms=d.expires_ms,
        inventory=cert.inventory,
        backup=shared,
        restored=shared,
        trace=r.study.trace,
        study=r.study.key,
        window_start=s.evaluation_ms,
        window_end=s.end_ms,
        monitored_ms=s.end_ms - s.evaluation_ms,
        eligible_signals=r.study.signals,
        unexplained=d.unexplained,
        unauthorized=d.unauthorized,
        duplicates=d.duplicates,
        missed_stops=d.missed_stops,
        mismatches=d.mismatches,
        prospective=r.study.source == "prospective_hl",
        preregistered=r.registration.issued_ms < s.evaluation_ms,
        complete=not r.study.faults and not d.unresolved,
        engineering=all(v.passed for q in d.venues.values() for v in q.values()),
        economic=True,  # Derived only from the successful recomputation above.
        coverage=all(day.observed == day.expected for day in r.study.days),
        recovery=d.evidence["response_drill"].passed,
        operator_ui=d.evidence["operator_ui"].passed,
        isolated_restore=d.recovery.offline and d.recovery.signer_disabled,
        rollback_compatible=d.recovery.rollback_compatible,
        audit=d.census.versions,
        fit={k: d.census.versions[k] for k in d.census.eligible},
        controls=p.routes,
    )
    packet = auth.Packet(
        mandate=m, **r.model_dump(), certification=cert, evidence=evidence
    )
    packet.validate_evidence(trust, build, now)
    return packet
