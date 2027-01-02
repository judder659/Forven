"""Read-only projection from a separately provisioned public status mirror.

No discovery of wallet credentials or execution databases. The process owner
pins both the public trust root and the permitted cutover packet. No query,
browser setting or submitted object can select a different account or file.
"""

from __future__ import annotations

import os
from time import time_ns
from functools import lru_cache
from pathlib import Path
from typing import Any

from forven.portfolio import ownership
from forven.portfolio.ledger import Conflict


@lru_cache(maxsize=1)
def _installed() -> str:
    from forven.exchange.pool_live.authority import build_id

    return build_id()


def snapshot() -> dict[str, Any]:
    now = time_ns() // 1_000_000

    def empty(mode: str, why: str) -> dict[str, Any]:
        return dict(
            version=1,
            allocation=mode,
            as_of_ms=now,
            verified=False,
            reason=why,
            current=None,
            valid_ms=0,
            activation_allowed=False,
        )

    try:
        mode = ownership.configured()
    except Conflict:
        return empty("unknown", "invalid_allocation_mode")
    if mode != "pool":
        return empty(mode, "pilot_off")
    mirror = os.environ.get("FORVEN_POOL_STATUS_DIR")
    trusted = os.environ.get("FORVEN_POOL_TRUST_ID")
    approved = os.environ.get("FORVEN_POOL_PACKET_ID")
    network = os.environ.get("FORVEN_POOL_NETWORK")
    if (
        not mirror
        or not trusted
        or not approved
        or network not in ("testnet", "mainnet")
    ):
        from forven.portfolio.pool_account import local_network

        result = empty(mode, "signed_status_required")
        if local := local_network():
            result["read_only_network"] = local
        return result
    # Local development permits keyless browsing. Never expose signed
    # real-account observations through that fallback or one shared key.
    api = os.getenv("FORVEN_API_KEY", "").strip()
    operator = os.getenv("FORVEN_OPERATOR_KEY", "").strip()
    if not api or not operator or api == operator:
        return empty(mode, "access_controls_missing")
    # Reading the signed mirror requires POSIX ownership and no-follow file
    # checks. A configured mirror must never fall back to local observations.
    if os.name != "posix":
        return empty(mode, "unsupported_service_host")
    try:
        from forven.exchange.pool_live import authority, custody, display

        root = Path(mirror)
        custody.directory(root)
        trust = authority.Trust.model_validate_json(
            custody.read_file(root / "trust.json")
        )
        if trust.key != trusted or trust.target.network != network:
            return empty(mode, "display_scope_mismatch")
        receipt = display.Published.model_validate_json(
            custody.read_file(root / "public.json")
        )
        # An old but valid receipt is historical evidence only. Never return its balances.
        at = receipt.view.at_ms
        now = time_ns() // 1_000_000
        if at > now or now >= min(at + 5000, receipt.seal.expires_ms):
            return empty(mode, "display_expired")
        v = display.verify(receipt, trust, now, packet=approved, build=_installed())
        holds = list(v.blockers)
        if not v.active:
            holds.append("mandate_not_armed")
        if (
            not v.connected
            or not v.feed_current
            or not v.feed_ms
            or not 0 <= now - v.feed_ms <= 5000
        ):
            holds.append("stream_reconciliation_required")
        if not v.lease_until_ms or v.lease_until_ms <= now:
            holds.append("lease_required")
        if (
            not v.watch_ms
            or not v.watch_until_ms
            or not v.watch_ms <= now < v.watch_until_ms <= v.watch_ms + 3000
        ):
            holds.append("watchdog_required")
        if v.outstanding_funding:
            holds.append("funding_pending")
        if not v.controls_ms or not 0 <= now - v.controls_ms < 3000:
            holds.append("controls_stale")
        if not v.observation_ms or not 0 <= now - v.observation_ms < 60000:
            holds.append("account_observation_stale")
        if not v.effective_ms <= now < v.expires_ms:
            holds.append("approval_expired")
        if v.pending:
            holds.append("awaiting_order_proof")
        if v.due_count or any(x.due_ms is not None for x in v.legs):
            holds.append("exit_due")
        if not v.markets or any(
            not x.covered
            or x.deadline_ms is not None
            or x.venue is None
            or x.venue != x.long - x.short
            or bool(x.venue) != bool(x.stop)
            or x.venue
            and (not x.confirmation_ms or not 0 <= now - x.confirmation_ms < 60000)
            for x in v.markets
        ):
            holds.append("protection_unknown")
        # Explicit positive list. No session, account, operator card or actionable signature.
        fields = {
            "network",
            "at_ms",
            "state",
            "active",
            "incident",
            "last_result",
            "controls_ms",
            "watch_ms",
            "watch_until_ms",
            "outstanding_funding",
            "lease_until_ms",
            "observation_ms",
            "observation_kind",
            "feed_ms",
            "connected",
            "gaps",
            "request_room",
            "effective_ms",
            "expires_ms",
            "protect_until_ms",
            "pending",
            "equity",
            "available",
            "checks",
            "markets",
            "legs",
            "roster",
            "choices",
            "activity",
            "days",
            "eligible_signals",
            "max_loss",
            "max_stress",
            "due_count",
        }
        data = v.model_dump(mode="json", include=fields)
        if "protection_unknown" in holds:
            for market in data["markets"]:
                market["covered"] = False
        if "account_observation_stale" in holds:
            data.update(equity=None, available=None, checks=[])
            for market in data["markets"]:
                market.update(
                    mark=None,
                    venue=None,
                    covered=False,
                    margin=None,
                    stress=None,
                    stop=None,
                    leverage=None,
                )
        if (
            v.outstanding_funding
            or "account_observation_stale" in holds
            or "wallet_unverified" in holds
        ):
            for leg in data["legs"]:
                leg["net"] = None
        data.update(
            account_tag=v.account[:12],
            release_tag=v.card.release[:12],
            blockers=list(dict.fromkeys(holds)),
        )
        until = min(at + 5000, receipt.seal.expires_ms)
        for deadline in (
            v.lease_until_ms,
            v.watch_until_ms,
            (v.controls_ms or 0) + 3000,
            v.expires_ms,
            (v.observation_ms or 0) + 60000,
            *[x.deadline_ms for x in v.markets],
            *[
                x.confirmation_ms + 60_000
                for x in v.markets
                if x.venue and x.confirmation_ms
            ],
        ):
            if deadline and deadline > now:
                until = min(until, deadline)
        return dict(
            version=1,
            allocation=mode,
            as_of_ms=now,
            verified=True,
            reason=None,
            current=data,
            valid_ms=until - now,
            activation_allowed=False,
        )
    except FileNotFoundError:
        return empty(mode, "status_not_received")
    except (ValueError, OSError, ArithmeticError, TypeError, ImportError):
        return empty(mode, "status_unverified")
