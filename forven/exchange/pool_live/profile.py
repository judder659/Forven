"""Read-only vetoes from the co-located, operator-protected Forven control plane.

The observer owns no exchange credentials. An unhealthy profile cannot issue a
growth witness. Authorization for protective work does not depend on the app.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from forven import position_caps
from forven.exchange.pool_live.authority import Approved
from forven.exchange.pool_live.session import Pulse, CONTROL_CHECKS, Emergency
from forven.exchange.pool_live.transport import decode
from forven.portfolio.ledger import Conflict
from forven.portfolio.limits import _PORTFOLIO_BUDGET_DEFAULTS
from forven.portfolio.pool_models import Limits
from forven.portfolio.models import identity
from forven.portfolio.ownership import configured
from forven.portfolio.sizing import decimal


def _get(c: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return decode(row[0].encode()) if row else default


def _flag(value: Any) -> bool:
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    raise Conflict("profile_flag_unreadable")


def _percent(x: dict[str, Any], key: str, default: str) -> Decimal:
    n = decimal(str(x.get(key, default)))
    if n <= 0 or n > 100:
        raise Conflict("invalid_risk_limit")
    return n / 100


def _budget(
    settings: dict[str, Any], limits: Limits
) -> tuple[dict[str, Decimal], bool]:
    # Compare exact decimal fractions. A newly tighter setting stops new
    # risk until an explicitly reviewed policy incorporates the setting.
    requested = {
        "live_max_total_open_risk_pct": limits.open_risk,
        "live_max_asset_exposure_pct": limits.asset_notional,
        "live_max_group_exposure_pct": limits.gross_notional,
        "live_max_effective_exposure_pct": limits.gross_notional,
        "live_hard_max_per_trade_risk_pct": limits.initial,
        "live_hard_max_order_notional_pct": limits.order_notional,
        "live_max_book_margin_pct": limits.margin,
    }
    if requested.keys() != _PORTFOLIO_BUDGET_DEFAULTS.keys():
        raise Conflict("unknown_account_limit")
    effective = {}
    for name, hard in _PORTFOLIO_BUDGET_DEFAULTS.items():
        value = decimal(settings.get(name, hard))
        if value < 0:
            raise Conflict("invalid_risk_limit")
        effective[name] = min(decimal(hard), value) / 100
    return effective, all(requested[k] <= effective[k] for k in requested)


def _controls(
    c: sqlite3.Connection, approved: Approved, session: str, now: int
) -> Pulse:
    a = approved.packet
    m = a.mandate
    p = m.proposal
    limits = m.limits
    blockers = []
    x = _get(c, "forven:settings")
    state = _get(c, "system_state")
    risk = _get(c, "risk_state")
    daemon = _get(c, "daemon_state")
    if any(not isinstance(v, dict) for v in (x, state, risk, daemon)):
        raise Conflict("profile_state_missing")
    paused = _flag(state["paused"] if "paused" in state else _get(c, "system_paused"))
    emergency = None
    if "pool_emergency" in state:
        event = Emergency.model_validate(state["pool_emergency"])
        if event.packet == a.key:
            if event.at_ms > now:
                raise Conflict("future_emergency_request")
            emergency = event
    if paused:
        blockers.append("system_paused")
    if (
        _flag(daemon.get("recovery_active", False))
        or _flag(daemon.get("recovery_requires_operator", False))
        or daemon.get("recovery_status") in {"blocked", "failed"}
        or daemon.get("recovery_discrepancy_count", 0) != 0
    ):
        blockers.append("recovery_pending")
    today = datetime.fromtimestamp(now / 1000, tz=timezone.utc).date().isoformat()
    killed = _flag(risk.get("kill_switch_active", False))
    if killed or not _flag(_get(c, "kill_switch_enabled", True)):
        blockers.append("kill_switch")
    if _flag(risk.get("daily_loss_halt", False)) and (
        not risk.get("daily_loss_halt_date")
        or str(risk["daily_loss_halt_date"]) >= today
    ):
        blockers.append("daily_halt")
    if _flag(x.get("paper_test_mode_enabled", False)) or _flag(
        x.get("paper_test_bypass_gates_enabled", False)
    ):
        blockers.append("simulated_inputs")
    if any(
        os.environ.get(k)
        for k in (
            "FORVEN_HL_API_SECRET",
            "HL_API_SECRET",
            "FORVEN_HL_API_KEY",
            "HL_API_KEY",
            "FORVEN_HL_CREDS_PATH",
        )
    ):
        blockers.append("incumbent_credentials_present")
    if (
        configured() != "pool"
        or os.getenv("FORVEN_ENV", "").strip().lower() == "beta"
        or os.getenv("FORVEN_EXECUTION_MODE") != "live"
        or os.getenv("FORVEN_POOL_NETWORK") != p.network
    ):
        blockers.append("operator_mode")
    api = os.getenv("FORVEN_API_KEY", "").strip()
    operator = os.getenv("FORVEN_OPERATOR_KEY", "").strip()
    if not api or not operator or api == operator:
        blockers.append("access_controls_missing")
    if c.execute("""SELECT 1 FROM trades WHERE UPPER(COALESCE(status,'')) NOT IN ('CLOSED','CANCELLED','CANCELED','REJECTED')
        AND LOWER(COALESCE(execution_type,'live')) NOT IN ('paper','paper_challenger','simulation') LIMIT 1""").fetchone():
        blockers.append("legacy_trade_present")
    from forven.portfolio import pool_continuity
    from forven.portfolio.pool_upgrade import check_continuity

    try:
        carried = check_continuity(c, x, p.network, p.account, m.cohort, now)
        for member in m.cohort:
            if member.tracking.strategy in carried:
                archive = pool_continuity.archive(c, carried[member.tracking.strategy])
                archive.verify_candidate(member)
    except (
        ArithmeticError,
        AttributeError,
        TypeError,
        KeyError,
        OSError,
        sqlite3.Error,
        ValueError,
    ):
        blockers.append("prior_approval_unverified")
    caps = position_caps.read_caps(c)
    for candidate in m.cohort:
        i = candidate.template
        cap = caps.get(i.strategy_id)
        if cap and (
            cap.get("asset") not in (None, i.asset)
            or decimal(str(cap["ceiling_usd"])) < i.strategy_cap_usd
        ):
            blockers.append("position_ceiling")
            break
    daily = _percent(x, "max_daily_loss_pct", "3")
    if "max_daily_loss_pct" not in x and "max_daily_loss" in x:
        daily = decimal(str(x["max_daily_loss"])) / decimal(str(x["initial_capital"]))
    draw = _percent(x, "max_drawdown_pct", "5")
    trade = _percent(
        x,
        "max_risk_per_trade_pct"
        if "max_risk_per_trade_pct" in x
        else "max_position_size_pct",
        "1",
    )
    budget, fits = _budget(x, limits)
    if (
        not fits
        or limits.day_loss > daily
        or limits.drawdown > draw
        or limits.initial > trade
    ):
        blockers.append("tighter_risk_settings")
    end = min(
        p.expires_ms,
        a.certification.expires_ms,
        a.evidence.expires_ms,
        approved.operator.expires_ms,
        approved.review.expires_ms,
    )
    if p.network == "mainnet":
        if os.environ.get("FORVEN_ALLOW_MAINNET") != "1":
            blockers.append("unarmed_mainnet")
        window = decimal(str(x.get("mainnet_arming_expiry_hours", 0)))
        if window < 0:
            raise Conflict("invalid_arming_expiry")
        if window:
            start = datetime.fromisoformat(str(_get(c, "forven:mainnet:armed_since")))
            if not start.tzinfo:
                start = start.replace(tzinfo=timezone.utc)
            at = int(start.timestamp() * 1000)
            if at > now:
                raise Conflict("future_arming_time")
            end = min(end, at + int(window * 3600000))
    if not p.start_ms <= now < end:
        blockers.append("approval_expired")
    proofs = {
        "risk": identity(daily, draw, trade, today),
        "orders": identity(a.certification.inventory, a.certification.routes),
        "keys": identity(bool(api), bool(operator), api != operator),
        "arming": identity(end, p.network),
        "kill_switch": identity(killed, paused),
        "reconciliation": identity(
            daemon.get("recovery_batch_id"), daemon.get("recovery_status")
        ),
        "portfolio_limits": identity(p.policy, caps, budget),
        "incumbent_off": identity(
            a.certification.prior_revocation, a.certification.sole_custody
        ),
        "backup": identity(a.certification.remote_backup, a.certification.restore),
        "watchdog": identity(a.certification.response_drill),
        "confirmations": identity(approved.operator, approved.review),
    }
    if set(proofs) != CONTROL_CHECKS:
        raise Conflict("unverified_controls")
    return Pulse(
        packet=a.key,
        account=p.account,
        session=session,
        as_of_ms=now,
        generation=identity(a.key, session, proofs, blockers, emergency),
        emergency=emergency,
        action="reduce_only" if killed else "paused" if blockers else "running",
        entries_until_ms=end,
        policy=p.policy,
        check_receipts=proofs,
        blockers=tuple(blockers),
        confirmed=not blockers,
    )


def observe(path: Path, approved: Approved, session: str, now: int) -> Pulse:
    """Open a specific existing app database. Do not initialize, migrate or recover it."""
    if (
        not path.is_absolute()
        or path.resolve() != path
        or not stat.S_ISREG(path.lstat().st_mode)
    ):
        raise Conflict("unverified_control_database")
    with closing(
        sqlite3.connect(
            path.as_uri() + "?mode=ro", uri=True, timeout=0.15, isolation_level=None
        )
    ) as c:
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA trusted_schema=OFF")
        c.execute("PRAGMA query_only=ON")
        c.execute("BEGIN")
        return _controls(c, approved, session, now)
