"""Propr strategy mirror (PROPR-2).

The operator picks a roster of strategies on the /propr page; this service
copies their trades onto the Propr challenge account. It deliberately does NOT
touch any execution path: live trading dispatches to Hyperliquid exactly as it
always has, paper trading stays local — the mirror is a read-only OBSERVER of
the trades table that places its own independently-sized orders on Propr.

Runs as the `forven-propr-mirror` interval job (60s, seeded only while the
hidden PROPR-1 flag is on). Every placement rides the adapter's permission
guards, so mirroring works unattended on a verifiable paper/trial account and
its ENTRIES fail closed the moment Propr flips the account to real money (then
FORVEN_ALLOW_PROPR_LIVE is required). Its EXITS do not: closes, protective legs
and the post-close cancel take the reduce lane (PROPR-PERM-2), so the mirror can
always unwind what it opened even after that flip.

Semantics:
* OPEN mirror — a roster strategy's paper/live trade opens => place a Propr
  market entry with the trade's stop/TP as a bracket. Sizing is independent of
  the source: a fixed MIRROR_RISK_PCT of the member's slice of the CHALLENGE
  account at the trade's stop distance, notional-capped inside the venue's
  leverage room.
  Entries are skipped (recorded, not retried) when they pre-date the strategy
  joining the roster, are older than the freshness window (a stale entry is a
  different trade than the strategy took), or price already crossed the stop.
  RETRY-1 is the one exception to "failed is terminal": a terminally failed
  open re-arms (attempts reset, cooldown-bounded) while its source trade is
  still OPEN and the last scan still shows the strategy emitting the
  same-direction entry signal — the strategy is still asking for that exact
  trade, so lateness alone does not disqualify it, and the signal gate
  REPLACES the freshness window for these.
* CLOSE mirror — the source trade leaves OPEN => reduce-only close of the
  mirrored quantity + best-effort cancel of the resting bracket legs.
* Idempotency — persist entry intents and exit requests before submitting.
  A duplicate reduce-only close can consume a same-side sibling, so an
  uncertain outcome must be reconciled before another attempt.
* Propr NETS one position per asset (verified 2026-07-31 against the live
  order history — an earlier revision claimed same-side-only merging, which is
  wrong): same-side entries merge into the netted position, and an
  opposite-side entry REDUCES or FLIPS it — and the venue cancels every
  resting protective stop when the position flips, leaving the book
  unprotected. PROPR-NET-1: an open that would net against an opposite-side
  leg (tracked here or live on the venue) is DEFERRED, not placed; it mirrors
  normally if the opposite leg closes inside the freshness window and expires
  to a stale skip past it. Same-side merging is unaffected: each mirrored
  close still reduces the netted position by that trade's own quantity.

Halts (two independent layers, both OPEN-only — closes are never blocked):
* The GLOBAL trading halt (`risk.is_trading_allowed`: kill-switch / daily-loss
  halt / operator STOP). The operator's single "stop everything" control must
  mean everything, venues included.
* PROPR-3's account-level halt on the challenge account's own kill rules.

`risk.close_all_positions` deliberately does NOT flatten Propr: it sweeps the
Hyperliquid wallets that hold this system's real capital, and adding a second
independent flatten path for a mirror would be a real order placed by the
kill-switch on a venue it never sized. The mirror instead follows its SOURCES —
when the kill-switch flattens a live trade, the source row leaves OPEN and the
close pass reduces the Propr leg on the next tick (<= 60s). A roster of PAPER
strategies is NOT swept by close_all_positions (live rows only), so those
mirrored legs ride on their own venue stops under the PROPR-3 account halt.
If that ever needs to change, it belongs in close_all_positions, not here.

State: kv `forven:propr-mirror:state` {trade_id: {...}} — display + retry
bookkeeping only. It is NOT a durable position ledger and correctness must not
depend on it: mirrored opens are idempotent by intentId and closes are
reduce-only, but a LOST state entry means nothing here will close that leg. The
per-tick reconcile against `propr.raw_positions()` exists for exactly that gap
— it reports venue positions with no open state entry (kv
`forven:propr-mirror:unmanaged`) so an orphan is visible instead of silent, and
it retires tracked legs whose venue position is GONE (PROPR-LEDGER-2, status
``venue_missing``) so state cannot keep reporting exposure the venue no longer
holds.
Roster: kv `forven:settings` key `propr_mirror_strategies` {sid: added_iso},
toggle `propr_mirror_enabled`. Managed ONLY via /api/propr/mirror (the generic
settings PUT preserves unknown keys; nothing here is in the settings manifest).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from filelock import FileLock, Timeout

from forven.config import propr_enabled
from forven.db import get_db, kv_get, kv_set, kv_write_scope, paper_test_blocks_orders
from forven.propr_accounts import matches_account, matches_attempt
from forven.propr_entries import EntryFill, confirmed_close_order, confirmed_close_receipt, confirmed_entry
from forven.propr_runs import LAST_RUN_KEY, run_report
from forven.transition_evidence import PAPER_FORWARD_SQL

log = logging.getLogger("forven.propr_mirror")

MIRROR_ENABLED_KEY = "propr_mirror_enabled"
MIRROR_STRATEGIES_KEY = "propr_mirror_strategies"
# PROPR-TRACK-1: how the roster is chosen. "manual" (default) = the operator's
# picks. "track_record" = the mirror keeps the roster itself from the live-gate
# evidence (2026-10 gate plan): every live strategy, plus every paper strategy
# whose sequential live-evidence test says "go" and whose held-back test does
# not block, is on it; everything else is off. It will often be EMPTY — that is
# the point: the challenge account sits flat until something has earned a
# place, instead of copying strategies with no forward edge. (Before the plan it
# took any 8-trade record with a positive average R, which is mostly luck.)
ROSTER_MODE_KEY = "propr_mirror_roster_mode"
ROSTER_MODES = ("manual", "track_record")
TRACK_RECORD_SYNC_SECONDS = 900
_track_sync = {"at": None}
STATE_KEY = "forven:propr-mirror:state"
HALT_STATE_KEY = "forven:propr-mirror:halt"
UNMANAGED_STATE_KEY = "forven:propr-mirror:unmanaged"
BINDING_KEY = "forven:propr-mirror:account"
ACCOUNT_REVIEW_KEY = "forven:propr-mirror:review-account"

# Account-level halt (PROPR-3): stop OPENING mirrored positions well before the
# venue's challenge rules fail the attempt. 0.8 = halt at 80% of the allowance
# (e.g. a $150/day cap halts new opens at $120 of daily loss). Closes always
# run — reducing risk is never halted.
DAILY_LOSS_HALT_FRACTION = 0.8
# PROPR-RECOVER-1: the drawdown rule used to be a full stop at 80% that "cleared
# if equity recovers" — but with nothing open, equity can't recover, so the
# mirror deadlocked for the rest of the attempt. Now 80% starts RECOVERY MODE:
# opens continue at RECOVERY_RISK_SCALE of normal risk, and the loss-at-stop of
# everything open (new trade included) must fit in the room left to the hard
# floor at DRAWDOWN_HARD_STOP_FRACTION, so even every open stop hitting at once
# lands above it. Opens stop outright only at the hard floor. All three are
# fractions of the challenge's own allowance, so they scale with any account.
DRAWDOWN_HALT_FRACTION = 0.8  # recovery mode starts here
DRAWDOWN_HARD_STOP_FRACTION = 0.95
RECOVERY_RISK_SCALE = 0.5
# Used only when the challenge payload doesn't carry readable rules — the
# free-trial terms (3%/day, 6% drawdown), which are also Propr's strictest
# published tier, so the fallback can only ever be MORE conservative.
_FALLBACK_DAILY_LOSS_PCT = 3.0
_FALLBACK_DRAWDOWN_PCT = 6.0

# The mirror's OWN per-trade risk on the member's slice — deliberately NOT
# inherited from the source trade's risk_pct: the challenge account has its own
# goal (pass the phase) and its own kill rules, so aggression is set HERE. At
# 2% of an ~$833 slice, six concurrent stop-outs total ~$100 — inside the $120
# daily halt line — and the PROPR-3 risk budget defers anything that would
# stack past it. MIRROR_RISK_PCT is the DEFAULT; the operator tunes the live
# value from the Settings page (MIRROR_RISK_SETTING_KEY, stored as whole
# percent like every other *_pct settings knob).
MIRROR_RISK_PCT = 0.02
MIRROR_RISK_SETTING_KEY = "propr_mirror_risk_pct"
_MIRROR_RISK_MAX_PCT = 10.0


def mirror_lock() -> FileLock:
    """One profile-wide lock for venue writes and credential replacement."""
    from forven.db import FORVEN_DB

    path = Path(FORVEN_DB).resolve()
    return FileLock(path.with_name(f".{path.name}.propr-mirror.lock"), timeout=0, mode=0o600)


def challenge_key(prefix: str, account: str, attempt: str | None) -> str:
    """Keep the same challenge's history across key rotation without storing a key digest."""
    from forven.exchange.propr import get_base_url

    scope = json.dumps([get_base_url(), account, attempt or ""]).encode()
    return f"{prefix}:v2:{hashlib.sha256(scope).hexdigest()}"


def attempt_identity(attempt: dict) -> tuple[str, str]:
    from forven.exchange.propr import _attempt_account_id, _attempt_field

    account = _attempt_account_id(attempt) or ""
    attempt_id = _attempt_field(attempt, "id", "attemptId", "attempt_id") or ""
    return account, attempt_id


def mirror_risk_fraction(settings: dict | None = None) -> float:
    """The per-trade risk FRACTION the mirror sizes with.

    Reads the operator's whole-percent setting (2 => 2%); anything unset,
    non-numeric, or non-positive falls back to MIRROR_RISK_PCT, and the value
    is capped at 10% — past that a single stop-out can breach the venue's
    daily rules on its own, which no slice can save.
    """
    s = settings if isinstance(settings, dict) else _settings()
    try:
        pct = float(s.get(MIRROR_RISK_SETTING_KEY))
    except (TypeError, ValueError):
        return MIRROR_RISK_PCT
    if not (pct > 0):  # also catches NaN, which fails every comparison
        return MIRROR_RISK_PCT
    return min(pct, _MIRROR_RISK_MAX_PCT) / 100.0
# Notional headroom inside the venue's leverage caps (5x BTC/ETH, 2x rest).
_NOTIONAL_LEVERAGE_HEADROOM = {"BTC": 4.5, "ETH": 4.5}
_DEFAULT_NOTIONAL_HEADROOM = 1.9

# An entry the mirror missed by more than this is a DIFFERENT trade than the
# strategy took — skip it rather than chase.
OPEN_FRESHNESS_MINUTES = 30
MAX_OPENS_PER_TICK = 3
MAX_OPEN_ATTEMPTS = 3
MAX_CLOSE_ATTEMPTS = 10
_STATE_RETENTION_DAYS = 7

# A terminal close failure is not proof that venue exposure disappeared. Keep
# treating that leg as a live claim until bracket attribution or corroborated
# venue absence retires it.
_UNRESOLVED_CLAIM_STATUSES = frozenset({"open", "close_failed"})
_LEG_STATUSES = _UNRESOLVED_CLAIM_STATUSES | {
    "pending", "entry_unconfirmed", "error", "failed", "closed", "skipped", "venue_missing",
}

# The venue's "position_not_found_or_not_open" reject. On a reduce-only close
# it means there is nothing left to reduce — the leg is already flat (its stop
# filled first, or per-asset netting consumed it) — so retrying can never
# succeed and the FIRST such reject is terminal.
_PROPR_CODE_NO_POSITION = 13065

# PROPR-LEDGER-2: consecutive venue reads a tracked-open leg must be absent
# from before it is retired as ``venue_missing``. Hysteresis, not a delay knob:
# one partial positions response must not retire a real leg.
_VENUE_MISSING_TICKS = 3

# RETRY-1: how fresh the scanner's signal snapshot must be to prove the entry
# signal is still active (fail closed on a stale snapshot), and how long a
# re-armed entry that fails terminally AGAIN must wait before the next round —
# so a venue that keeps rejecting sees one bounded round per cooldown, not one
# order per tick for as long as a 4h signal stays lit.
RETRY_SIGNAL_MAX_SCAN_AGE_MINUTES = 15
RETRY_REARM_COOLDOWN_MINUTES = 10

# PROPR-CLOSE-1: how much of a reduce-only close may go unfilled and still count
# as complete. The adapter quantizes the close size DOWN to the venue's step, so
# a full close can legitimately report a hair less than the mirrored quantity;
# anything beyond that rounding is a REAL residual position, not noise.
_CLOSE_FILL_TOLERANCE_FRAC = 1e-6


def _settings() -> dict:
    try:
        raw = kv_get("forven:settings", {})
    except Exception:
        raw = {}
    return raw if isinstance(raw, dict) else {}


def mirror_enabled(settings: dict | None = None) -> bool:
    s = settings if isinstance(settings, dict) else _settings()
    return s.get(MIRROR_ENABLED_KEY) is True


def mirror_roster(settings: dict | None = None) -> dict[str, str]:
    """{strategy_id: added_at_iso}. Malformed entries are dropped, not fatal."""
    s = settings if isinstance(settings, dict) else _settings()
    raw = s.get(MIRROR_STRATEGIES_KEY)
    if not isinstance(raw, dict):
        return {}
    roster: dict[str, str] = {}
    for sid, added in raw.items():
        cleaned = str(sid or "").strip()
        if cleaned:
            roster[cleaned] = str(added or "")
    return roster


# --------------------------------------------------------------------------
# PROPR-TRACK-1 forward records. Kept in this module (not a new one) because
# every module the mirror imports from sits on the main import cycle; the
# scorecard reads these from here.
# --------------------------------------------------------------------------

# A strategy needs this many forward trades before its record is a verdict
# rather than noise.
MIN_VERDICT_TRADES = 8


def _record_num(value: object) -> float | None:
    try:
        number = float(value)
        return number if not isinstance(value, bool) and math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _signal_stop(raw) -> float | None:
    data = raw
    if isinstance(raw, str) and raw:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return None
    if not isinstance(data, dict):
        return None
    for key in ("stop_loss_price", "stop_loss"):
        value = _record_num(data.get(key))
        if value:
            return value
    return None


def _r_multiple(direction: str, entry: float | None, exit_: float | None,
                stop: float | None) -> float | None:
    if not all(_num(x) for x in (entry, exit_, stop)) or abs(entry - stop) <= 1e-12:
        return None
    sign = {"long": 1.0, "short": -1.0}.get(str(direction or "").strip().lower())
    return _record_num(sign * (exit_ - entry) / abs(entry - stop)) if sign else None


def forward_records() -> dict[str, dict]:
    """Every paper/live strategy's whole forward record in R.

    {strategy_id: {stage, trades, mean_r, sum_r, wins}} over CLOSED paper and
    live trades that carry a stop (R needs one). This is the evidence the
    track-record roster mode trades on, so it deliberately ignores backtests:
    a strategy earns a place by what it did after promotion."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT s.id AS sid, s.stage AS stage, t.direction, t.entry_price, t.exit_price, "
            "t.signal_data FROM strategies s JOIN trades t "
            "ON (t.strategy_id = s.id OR (t.strategy_id IS NULL AND t.strategy = s.id)) "
            "WHERE s.stage IN ('paper', 'live_graduated') AND UPPER(t.status) = 'CLOSED' "
            f"AND t.execution_type IN ('paper', 'live') AND ({PAPER_FORWARD_SQL})"
        ).fetchall()
        stages = conn.execute(
            "SELECT id, stage FROM strategies WHERE stage IN ('paper', 'live_graduated')"
        ).fetchall()
    out: dict[str, dict] = {
        str(dict(r)["id"]): {"stage": dict(r)["stage"], "trades": 0, "wins": 0,
                             "sum_r": 0.0, "mean_r": None}
        for r in stages
    }
    for raw in rows:
        row = dict(raw)
        signal = _signal_data(row)
        if not _settled_signal(signal):
            continue
        r = _r_multiple(str(row.get("direction") or ""), _record_num(row.get("entry_price")),
                        _record_num(row.get("exit_price")), _signal_stop(signal))
        if r is None:
            continue
        rec = out.setdefault(str(row["sid"]), {"stage": row.get("stage"), "trades": 0,
                                               "wins": 0, "sum_r": 0.0, "mean_r": None})
        rec["trades"] += 1
        rec["wins"] += int(r > 0)
        rec["sum_r"] += r
    for rec in out.values():
        if rec["trades"]:
            rec["mean_r"] = round(rec["sum_r"] / rec["trades"], 3)
        rec["sum_r"] = round(rec["sum_r"], 2)
    return out


def track_record_verdict(record: dict | None, min_trades: int = MIN_VERDICT_TRADES) -> str:
    """'qualified' (enough trades, positive average), 'benched' (enough
    trades, average <= 0) or 'probation' (too few trades to judge)."""
    if not record or int(record.get("trades") or 0) < min_trades:
        return "probation"
    mean_r = record.get("mean_r")
    return "qualified" if mean_r is not None and mean_r > 0 else "benched"


def _live_gate_evidence(strategy_id: str, config: dict, *, pool_size: int | None = None) -> tuple[str, str]:
    """(sequential state, held-back gate message or "") for one paper strategy."""
    from forven import live_evidence
    from forven.policy import evaluate_live_evidence
    from forven.robustness.engine import holdout_gate_reason

    evidence = (evaluate_live_evidence(strategy_id, config) if pool_size is None
                else evaluate_live_evidence(strategy_id, config, pool_size=pool_size))
    state = str(evidence.get("state") or "")
    if state == live_evidence.STATE_COLLECTING and evidence.get("decision_if_old_enough") == live_evidence.STATE_FAIL:
        state = live_evidence.STATE_FAIL
    holdout = holdout_gate_reason(strategy_id, submit=False, stage="live") if state == live_evidence.STATE_GO else None
    return state, (holdout[0] if holdout else "")


def _paper_display_candidates(min_trades: int) -> set[str]:
    """Upper bound on evidence for the read-only table, across all dates.

    The live gate additionally restricts the time window and pools related
    coins by day. Neither can increase the count. A strategy below this bound
    must still be collecting regardless of its backtest artifact.
    """
    from forven.policy import _PARITY_PNL_FILTER

    with get_db() as conn:
        return {str(row["sid"]) for row in conn.execute(
            "SELECT COALESCE(strategy_id, strategy) AS sid FROM trades "
            "WHERE status='CLOSED' AND pnl_pct IS NOT NULL "
            "AND LOWER(COALESCE(execution_type, '')) LIKE 'paper%'"
            + _PARITY_PNL_FILTER
            + " GROUP BY COALESCE(strategy_id, strategy) HAVING COUNT(*) >= ?",
            (max(min_trades, 2),),
        )}


def track_record_verdicts(
    records: dict[str, dict], *, display_only: bool = False, check_current: Callable[[], None] | None = None,
) -> dict[str, str]:
    """Track-record verdicts from the live-gate evidence.

    'qualified': a live strategy (it passed the live gate), or a paper strategy
    whose sequential live-evidence test says "go" with no held-back block.
    'benched': the sequential test failed (forward contradicts the backtest or is
    significantly losing), or a live strategy's forward record is
    MIN_VERDICT_TRADES+ trades with a non-positive average R.
    'probation': still collecting evidence.
    """
    from forven import live_evidence
    from forven.policy import load_pipeline_config, strategy_container_coins

    try:
        config = load_pipeline_config()
    except Exception:  # noqa: BLE001
        config = {}
    candidates = None
    pool_size = None
    if display_only and any(r.get("stage") == "paper" for r in records.values()):
        from forven.policy import live_pool_size

        knobs = live_evidence.settings(config)
        candidates = _paper_display_candidates(knobs["live_min_forward_trades"])
        if candidates.intersection(records):
            pool_size = live_pool_size(knobs["live_pool_lookback_days"])
    out: dict[str, str] = {}
    for sid, rec in records.items():
        if check_current:
            check_current()
        stage = str((rec or {}).get("stage") or "")
        if stage == "live_graduated":
            out[sid] = "benched" if track_record_verdict(rec) == "benched" else "qualified"
            continue
        if candidates is not None and sid not in candidates:
            out[sid] = "probation"
            continue
        try:
            if display_only:
                state, holdout_block = _live_gate_evidence(sid, config, pool_size=pool_size)
            else:
                state, holdout_block = _live_gate_evidence(sid, config)
        except Exception as exc:  # noqa: BLE001 — unreadable evidence never qualifies
            log.warning("Live-gate evidence unavailable for %s: %s", sid, exc)
            out[sid] = "probation"
            continue
        if state == live_evidence.STATE_FAIL:
            out[sid] = "benched"
        elif state == live_evidence.STATE_GO and strategy_container_coins(sid):
            out[sid] = "probation"  # multi-coin containers are not mirrored yet
        elif state == live_evidence.STATE_GO and not holdout_block:
            out[sid] = "qualified"
        else:
            out[sid] = "probation"
    return out


def roster_mode(settings: dict | None = None) -> str:
    s = settings if isinstance(settings, dict) else _settings()
    mode = str(s.get(ROSTER_MODE_KEY) or "manual").strip().lower()
    return mode if mode in ROSTER_MODES else "manual"


def track_record_roster(existing: dict[str, str], now: datetime) -> dict[str, str]:
    """The roster track-record mode wants right now. Members that stay keep
    their join time; newcomers join NOW, so only their future trades mirror."""
    verdicts = track_record_verdicts(forward_records())
    return {
        sid: existing.get(sid) or now.isoformat()
        for sid, verdict in sorted(verdicts.items())
        if verdict == "qualified"
    }


def _settings_for_edit() -> dict:
    try:
        settings = kv_get("forven:settings", {})
    except (ValueError, TypeError) as exc:
        raise ValueError("Cannot read settings. Restore a verified settings backup before editing the mirror.") from exc
    if not isinstance(settings, dict):
        raise ValueError("Invalid settings record. Restore a verified settings backup before editing the mirror.")
    return settings


def _sync_track_record_roster(settings: dict, now: datetime, *, force: bool = False) -> dict[str, str]:
    """Re-derive and persist the track-record roster (throttled)."""
    current = mirror_roster(settings)
    last = _track_sync.get("at")
    if not force and last is not None and (now - last).total_seconds() < TRACK_RECORD_SYNC_SECONDS:
        return current
    wanted = track_record_roster(current, now)
    # Computing the roster reads evidence across the whole fleet. Never hold a
    # writer while doing that, or write back the old copy of operator settings.
    with kv_write_scope():
        latest = _settings_for_edit()
        actual = mirror_roster(latest)
        if roster_mode(latest) != "track_record" or actual != current:
            return actual
        if wanted != current:
            latest[MIRROR_STRATEGIES_KEY] = wanted
            kv_set("forven:settings", latest)
    _track_sync["at"] = now
    if wanted != current:
        log.info("Propr mirror track-record roster: +%s -%s",
                 sorted(set(wanted) - set(current)), sorted(set(current) - set(wanted)))
    return wanted


class MirrorChanged(ValueError):
    """An operator reviewed an older roster, account or risk setting."""


class LedgerError(ValueError):
    """The mirror cannot establish which positions it owns."""


def _needs_management(entry: dict) -> bool:
    return bool(
        entry.get("status") in _UNRESOLVED_CLAIM_STATUSES
        or entry.get("status") == "entry_unconfirmed" or entry.get("bracket_cancel_pending")
    )


def _wrong_challenge(entry: dict, account: str, attempt: str | None) -> bool:
    return bool(
        (entry.get("account_id") and entry["account_id"] != account)
        or (entry.get("attempt_id") and entry["attempt_id"] != attempt)
    )


def mirror_binding() -> dict:
    try:
        binding = kv_get(BINDING_KEY, {})
    except (TypeError, ValueError) as exc:
        raise LedgerError("Cannot read the saved mirror account. Check the local ledger.") from exc
    if not isinstance(binding, dict) or (binding and (
        not binding.get("account_id") or not isinstance(binding.get("scope"), str) or not binding["scope"]
    )):
        raise LedgerError("Cannot verify the saved mirror account. Check the local ledger.")
    return binding


def mirror_revision(settings: dict | None = None) -> str:
    current = _settings_for_edit() if settings is None else settings
    fields = [
        mirror_enabled(current), roster_mode(current), mirror_roster(current),
        mirror_risk_fraction(current), mirror_binding(), kv_get(ACCOUNT_REVIEW_KEY, False),
    ]
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def _bind_mirror(account: str, attempt: str | None) -> None:
    kv_set(BINDING_KEY, {
        "account_id": account, "attempt_id": attempt, "scope": challenge_key("mirror", account, attempt),
    })


def _activate_challenge(account: str, attempt: str | None, *, enabled: bool) -> bool:
    """Switch the active ledger, roster clock and last reading in one local transaction."""
    previous = mirror_binding()
    scope = challenge_key("mirror", account, attempt)
    changed = bool(previous and previous["scope"] != scope)
    state = get_state()
    if any(_needs_management(leg) and (changed or _wrong_challenge(leg, account, attempt))
           for leg in state.values()):
        raise MirrorChanged("Reconnect the account with outstanding mirror orders first.")
    if changed:
        if enabled:
            raise MirrorChanged("Disable the mirror and review the new challenge before switching accounts.")
        # Leave the old history intact. Never carry entry retries, unpublished
        # fills or a previous attempt's risk snapshot into a fresh challenge.
        restored = get_state(scope=scope)
        if any(_needs_management(leg) for leg in restored.values()):
            raise LedgerError("An archived challenge still has outstanding orders. Verify the ledger.")
        kv_set(f"{STATE_KEY}:{previous['scope']}", state)
        _save_state(restored)
        kv_set(LAST_RUN_KEY, None)
        kv_set(UNMANAGED_STATE_KEY, {})
        kv_set(HALT_STATE_KEY, challenge_halt(account, attempt))
    _bind_mirror(account, attempt)
    if kv_get(ACCOUNT_REVIEW_KEY, False):
        kv_set(ACCOUNT_REVIEW_KEY, False)
        kv_set(LAST_RUN_KEY, None)
        return True  # A rotated legacy key also starts a new roster clock.
    return changed


def set_mirror_config(enabled: bool | None = None, strategy_ids: list[str] | None = None,
                      mode: str | None = None, *, revision: str | None = None,
                      account: tuple[str, str | None] | None = None) -> dict:
    """Persist the toggle, roster mode and/or roster. New roster entries are
    stamped with the current time so pre-existing open trades are never
    mirrored; entries already on the roster keep their original timestamp.
    In track-record mode the roster is derived, so a manual list is refused."""
    cleaned = str(mode).strip().lower() if mode is not None else None
    if cleaned is not None and cleaned not in ROSTER_MODES:
        raise ValueError(f"roster mode must be one of {ROSTER_MODES}")
    if cleaned == "track_record":
        if strategy_ids is not None:
            raise ValueError("the roster is chosen by track record; switch to manual to edit it")
        before = _settings_for_edit()
        now = datetime.now(timezone.utc)
        wanted = track_record_roster(mirror_roster(before), now)

    with kv_write_scope():
        settings = _settings_for_edit()
        if revision is not None and revision != mirror_revision(settings):
            raise MirrorChanged("Mirror settings changed. Refresh the roster and review your changes again.")
        switched = enabled and account and _activate_challenge(*account, enabled=mirror_enabled(settings))
        if cleaned == "track_record":
            if (roster_mode(settings), mirror_roster(settings), mirror_enabled(settings)) != (
                roster_mode(before), mirror_roster(before), mirror_enabled(before)
            ):
                raise ValueError("Mirror roster changed. Refresh the roster and retry.")
            settings[MIRROR_STRATEGIES_KEY] = wanted
        if cleaned is not None:
            settings[ROSTER_MODE_KEY] = cleaned
        if enabled is not None:
            settings[MIRROR_ENABLED_KEY] = bool(enabled)
        if strategy_ids is not None:
            if roster_mode(settings) == "track_record":
                raise ValueError("the roster is chosen by track record; switch to manual to edit it")
            existing = mirror_roster(settings)
            now_iso = datetime.now(timezone.utc).isoformat()
            settings[MIRROR_STRATEGIES_KEY] = {
                str(sid).strip(): existing.get(str(sid).strip(), now_iso)
                for sid in strategy_ids if str(sid or "").strip()
            }
        if switched:
            joined = datetime.now(timezone.utc).isoformat()
            settings[MIRROR_STRATEGIES_KEY] = dict.fromkeys(mirror_roster(settings), joined)
        kv_set("forven:settings", settings)
    if cleaned == "track_record":
        _track_sync["at"] = now
    return {"enabled": mirror_enabled(settings), "strategies": mirror_roster(settings),
            "mode": roster_mode(settings)}


def get_state(*, scope: str | None = None) -> dict:
    try:
        raw = kv_get(f"{STATE_KEY}:{scope}" if scope else STATE_KEY, {})
    except (TypeError, ValueError) as exc:
        raise LedgerError("Unreadable mirror ledger. Check orders at Propr and restore a verified snapshot.") from exc
    if not isinstance(raw, dict) or any(
        not isinstance(e, dict) or not isinstance(e.get("status"), str) or e["status"] not in _LEG_STATUSES
        for e in raw.values()
    ):
        raise LedgerError("Invalid mirror ledger. Reconcile venue orders and restore a verified snapshot.")
    return raw


def _save_state(state: dict) -> None:
    kv_set(STATE_KEY, state)


def get_halt_state() -> dict:
    raw = kv_get(HALT_STATE_KEY, {}) or {}
    return raw if isinstance(raw, dict) else {}


def challenge_halt(account: str, attempt: str | None) -> dict:
    """Never use a previous account's equity, daily anchor or limits for this attempt."""
    if not account:
        return {}
    raw = kv_get(challenge_key(HALT_STATE_KEY, account, attempt), {})
    if not isinstance(raw, dict) or raw and (
        raw.get("account_id") != account or (raw.get("attempt_id") or "") != (attempt or "")
    ):
        raise ValueError("Cannot verify the stored Propr challenge limits.")
    return raw


def get_unmanaged_state() -> dict:
    """Last reconcile's venue positions that no open state entry accounts for."""
    raw = kv_get(UNMANAGED_STATE_KEY, {}) or {}
    return raw if isinstance(raw, dict) else {}


def _num(value) -> float | None:
    try:
        parsed = float(value)
        return parsed if math.isfinite(parsed) and parsed > 0 and not isinstance(value, bool) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _challenge_rules(attempt: dict, equity: float, high_water_mark: float | None) -> dict:
    """The CURRENT phase's risk rules, from the venue's own challenge payload.

    Propr expresses limits as percentages of the phase starting balance
    (maxDailyLossPercent / maxDrawdownPercent) with drawdownType static
    (measured from the starting balance) or trailing (from the high-water
    mark). Unreadable fields fall back to the strictest published tier, so a
    parse failure can only make the halt MORE conservative.
    """
    challenge = attempt.get("challenge") if isinstance(attempt.get("challenge"), dict) else {}
    attempt_phases = [p for p in (attempt.get("phases") or []) if isinstance(p, dict)]
    current_id = str(attempt.get("currentPhaseId") or "")
    att_phase = next(
        (p for p in attempt_phases if str(p.get("attemptPhaseId") or "") == current_id), None
    )
    if att_phase is None and attempt_phases:
        att_phase = next(
            (p for p in attempt_phases if str(p.get("status") or "").lower() == "active"),
            attempt_phases[0],
        )
    starting_balance = _num((att_phase or {}).get("startingBalance")) or _num(
        challenge.get("initialBalance")
    )

    ch_phase = None
    if att_phase is not None:
        phase_id = str(att_phase.get("phaseId") or "")
        ch_phase = next(
            (p for p in (challenge.get("phases") or [])
             if isinstance(p, dict) and str(p.get("phaseId") or "") == phase_id),
            None,
        )
    if ch_phase is None:
        phases = [p for p in (challenge.get("phases") or []) if isinstance(p, dict)]
        ch_phase = phases[0] if phases else {}

    daily_pct = _num(ch_phase.get("maxDailyLossPercent"))
    dd_pct = _num(ch_phase.get("maxDrawdownPercent"))
    target_pct = _num(ch_phase.get("profitTargetPercent"))
    dd_type = str(ch_phase.get("drawdownType") or "").strip().lower()
    source = "challenge"
    if daily_pct is None or dd_pct is None or starting_balance is None:
        source = "defaults"
        daily_pct = daily_pct or _FALLBACK_DAILY_LOSS_PCT
        dd_pct = dd_pct or _FALLBACK_DRAWDOWN_PCT
        starting_balance = starting_balance or equity

    # Drawdown reference/floor pair by type; unknown type takes whichever pair
    # yields the HIGHER floor (the conservative one).
    static_ref = starting_balance
    static_floor = starting_balance * (1 - dd_pct / 100.0)
    trailing_ref = high_water_mark or equity
    trailing_floor = trailing_ref * (1 - dd_pct / 100.0)
    if dd_type == "trailing":
        dd_ref, dd_floor = trailing_ref, trailing_floor
    elif dd_type == "static":
        dd_ref, dd_floor = static_ref, static_floor
    else:
        dd_ref, dd_floor = (
            (trailing_ref, trailing_floor)
            if trailing_floor >= static_floor
            else (static_ref, static_floor)
        )

    return {
        "source": source,
        "starting_balance": starting_balance,
        "daily_loss_limit_usd": starting_balance * daily_pct / 100.0,
        "drawdown_type": dd_type or "unknown",
        "drawdown_ref": dd_ref,
        "drawdown_floor": dd_floor,
        # Informational (not a halt input): the phase's profit goal, so the
        # page can show progress toward passing next to the two kill rules.
        "profit_target_usd": (
            starting_balance * target_pct / 100.0 if target_pct else None
        ),
    }


def calculate_limits(attempt: dict, equity: float, now: datetime, prev: dict) -> dict:
    """Account-level halt check. A read-only preview must never set a trading anchor.

    Day-start equity anchors the daily-loss rule. PROPR-ANCHOR-1: this used to
    claim OUR first observation of the UTC day was "a strictly tighter proxy
    than the venue's day anchor" — it is the OPPOSITE. The venue measures the
    day's loss from the balance at the day's start; anchoring on a later
    observation, AFTER part of that loss has already landed, makes our measured
    daily loss SMALLER than the venue's and fires the halt LATE. So:

    * ``same_day`` — today's anchor is already recorded: use it (unchanged).
    * ``carried`` — no anchor for today, but the previous tick's observed equity
      is on record (written every tick): anchor on the HIGHER of that and
      current equity, so an overnight/pre-first-tick loss still counts.
    * ``first_observation`` — nothing on record at all (cold start / wiped
      state). We genuinely cannot know the day's opening balance; anchor on
      current equity and stamp ``anchor_source`` so the panel can say the daily
      rule is only PARTIALLY enforced today. (Anchoring on the PHASE starting
      balance was considered and rejected: once equity sits below the phase
      start it would halt every remaining day of the challenge outright, which
      the drawdown rule already covers more precisely.)

    ``anchor_source`` is carried through the day so a day that began blind stays
    flagged as such.
    """
    day = now.strftime("%Y-%m-%d")
    if str(prev.get("day") or "") == day and _num(prev.get("day_start_equity")):
        day_start = float(prev["day_start_equity"])
        anchor_source = str(prev.get("anchor_source") or "same_day")
    else:
        carried = _num(prev.get("equity"))
        if carried:
            day_start = max(float(equity), carried)
            anchor_source = "carried"
        else:
            day_start = equity
            anchor_source = "first_observation"

    account = attempt.get("account") if isinstance(attempt.get("account"), dict) else {}
    high_water_mark = _num(account.get("highWaterMark"))
    rules = _challenge_rules(attempt, equity, high_water_mark)

    reasons: list[str] = []
    daily_loss = max(0.0, day_start - equity)
    daily_budget = rules["daily_loss_limit_usd"] * DAILY_LOSS_HALT_FRACTION
    if daily_loss >= daily_budget:
        reasons.append(
            f"daily loss ${daily_loss:.2f} reached {DAILY_LOSS_HALT_FRACTION:.0%} of the "
            f"${rules['daily_loss_limit_usd']:.2f} venue cap"
        )
    dd_used = max(0.0, rules["drawdown_ref"] - equity)
    dd_allowance = max(0.0, rules["drawdown_ref"] - rules["drawdown_floor"])
    dd_recovery_at = DRAWDOWN_HALT_FRACTION * dd_allowance
    dd_hard_stop_at = DRAWDOWN_HARD_STOP_FRACTION * dd_allowance
    recovery_reason = None
    if dd_allowance > 0 and dd_used >= dd_hard_stop_at:
        reasons.append(
            f"drawdown ${dd_used:.2f} reached the {DRAWDOWN_HARD_STOP_FRACTION:.0%} hard "
            f"floor of the ${dd_allowance:.2f} allowance ({rules['drawdown_type']})"
        )
    elif dd_allowance > 0 and dd_used >= dd_recovery_at:
        recovery_reason = (
            f"drawdown ${dd_used:.2f} is past {DRAWDOWN_HALT_FRACTION:.0%} of the "
            f"${dd_allowance:.2f} allowance ({rules['drawdown_type']}): trading at "
            f"{RECOVERY_RISK_SCALE:.0%} risk, all open stops capped at the "
            f"{DRAWDOWN_HARD_STOP_FRACTION:.0%} floor"
        )
    # Loss-at-stop room before the hard floor (open risk is subtracted by the tick).
    dd_room = max(0.0, dd_hard_stop_at - dd_used) if dd_allowance > 0 else None

    return {
        "day": day,
        "day_start_equity": day_start,
        "anchor_source": anchor_source,
        "equity": equity,
        "daily_loss": daily_loss,
        "daily_loss_limit_usd": rules["daily_loss_limit_usd"],
        "daily_halt_at_usd": daily_budget,
        "drawdown_used": dd_used,
        "drawdown_allowance_usd": dd_allowance,
        "drawdown_recovery_at_usd": dd_recovery_at,
        "drawdown_hard_stop_at_usd": dd_hard_stop_at,
        "drawdown_room_usd": dd_room,
        "recovery_mode": bool(recovery_reason) and not reasons,
        "recovery_reason": recovery_reason,
        "recovery_risk_scale": RECOVERY_RISK_SCALE,
        "drawdown_type": rules["drawdown_type"],
        "starting_balance": rules["starting_balance"],
        "profit_target_usd": rules["profit_target_usd"],
        "profit_progress_usd": equity - rules["starting_balance"],
        "rules_source": rules["source"],
        "halted": bool(reasons),
        "reasons": reasons,
        "checked_at": now.isoformat(),
    }


def _evaluate_halt(attempt: dict, equity: float, now: datetime) -> dict:
    """Persist the reading and its anchor_source for this specific challenge."""
    account, attempt_id = attempt_identity(attempt)
    prev = challenge_halt(account, attempt_id) if account else get_halt_state()
    if not account and prev.get("account_id"):
        raise ValueError("The latest Propr reading has no account identity.")
    halt = calculate_limits(attempt, equity, now, prev)
    # A cold first observation cannot prove the opening balance. Read-only
    # previews never claim to have enforced the rule at all.
    halt["daily_rule_fully_enforced"] = halt["anchor_source"] != "first_observation"
    if account:
        halt.update(account_id=account, attempt_id=attempt_id or None)
        with kv_write_scope():
            kv_set(challenge_key(HALT_STATE_KEY, account, attempt_id), halt)
            kv_set(HALT_STATE_KEY, halt)
    else:
        kv_set(HALT_STATE_KEY, halt)
    reasons, day = halt["reasons"], halt["day"]

    if reasons and not prev.get("halted"):
        log.warning("Propr mirror HALTED (opens blocked): %s", "; ".join(reasons))
        try:
            from forven.notifications import emit_notification
            emit_notification(
                "propr_mirror_halt",
                severity="warning",
                source="propr_mirror",
                title="Propr mirror halted — challenge limit proximity",
                summary="; ".join(reasons),
                body=(
                    "New mirrored opens are blocked to protect the challenge account. "
                    "Closes still execute. The daily-loss halt clears at the next UTC "
                    "day; the drawdown hard stop clears once drawdown drops back under "
                    f"{DRAWDOWN_HARD_STOP_FRACTION:.0%} of the allowance."
                ),
                dedupe_key=f"propr_mirror_halt:{day}",
            )
        except Exception as exc:
            log.debug("Could not emit propr mirror halt notification: %s", exc)
    elif halt["recovery_mode"] and not prev.get("recovery_mode"):
        recovery_reason = halt["recovery_reason"]
        log.warning("Propr mirror in RECOVERY MODE: %s", recovery_reason)
        try:
            from forven.notifications import emit_notification
            emit_notification(
                "propr_mirror_recovery",
                severity="info",
                source="propr_mirror",
                title="Propr mirror in recovery mode",
                summary=recovery_reason,
                body=(
                    "The mirror keeps trading so the account can win its way back, at "
                    "reduced size, and never with more open loss-at-stop than the room "
                    "left before the hard floor. Normal sizing returns once drawdown "
                    f"drops under {DRAWDOWN_HALT_FRACTION:.0%} of the allowance."
                ),
                dedupe_key=f"propr_mirror_recovery:{day}",
            )
        except Exception as exc:
            log.debug("Could not emit propr mirror recovery notification: %s", exc)
    return halt


def roster_candidates() -> list[dict]:
    """Strategies the picker offers: paper / live_graduated / gauntlet stages."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, COALESCE(display_name, name) AS name, stage, timeframe "
            "FROM strategies WHERE stage IN ('paper', 'live_graduated', 'gauntlet') "
            "ORDER BY stage, id"
        ).fetchall()
    return [dict(r) for r in rows]


def _parse_when(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _signal_data(row: dict) -> dict:
    raw = row.get("signal_data")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _settled_signal(signal: dict) -> bool:
    return not (
        signal.get("pending_open_reconcile") or signal.get("pending_close_reconcile")
        or signal.get("fill_persistence_failed")
        or signal.get("entry_finalization_state") in ("order_pending", "reconcile_required")
    )


def _stop_and_tp(row: dict) -> tuple[float | None, float | None]:
    data = _signal_data(row)

    def price(*keys: str) -> float | None:
        for key in keys:
            value = data.get(key)
            if value not in (None, ""):
                return _num(value)
        return None

    return price("stop_loss_price", "stop_loss"), price("take_profit_price", "take_profit")


def _roster_trades(roster_ids: set[str], *, trade_id: str | None = None) -> list[dict]:
    """OPEN paper/live trades belonging to roster strategies."""
    if not roster_ids:
        return []
    placeholders = ",".join("?" for _ in roster_ids)
    params = list(roster_ids) * 2
    trade_filter = ""
    if trade_id is not None:
        trade_filter = " AND id = ?"
        params.append(trade_id)
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT id, strategy, strategy_id, asset, direction, entry_price, risk_pct, "
            f"leverage, status, execution_type, opened_at, signal_data FROM trades "
            f"WHERE status = 'OPEN' AND execution_type IN ('paper', 'live') "
            f"AND (strategy_id IN ({placeholders}) OR "
            f"(NULLIF(TRIM(strategy_id), '') IS NULL AND strategy IN ({placeholders}))) "
            f"AND ({PAPER_FORWARD_SQL}){trade_filter}",
            params,
        ).fetchall()
    # Multi-coin paper containers (forven.multi_coin) are not mirrored: each leg
    # is sized on a share of the strategy's paper equity, and how a container
    # should map onto the challenge account is not defined yet.
    out: list[dict] = []
    for raw in rows:
        row = dict(raw)
        signal = _signal_data(row)
        if _settled_signal(signal) and not signal.get("container_coins"):
            out.append(row)
    return out


def _trade_status(trade_id: str) -> str | None:
    with get_db() as conn:
        row = conn.execute("SELECT status FROM trades WHERE id = ?", (trade_id,)).fetchone()
    return str(dict(row)["status"]) if row else None


def _trade_roster_key(row: dict, roster_ids: set[str]) -> str | None:
    sid = str(row.get("strategy_id") or "").strip() or str(row.get("strategy") or "").strip()
    return sid if sid in roster_ids else None


def _entry_signal_snapshot(now: datetime) -> dict | None:
    """The last scan's per-strategy signal snapshot, or None when it is missing
    or too stale to prove anything (fail closed — a RETRY-1 re-arm needs a
    CURRENT signal, not a memory of one)."""
    try:
        scanner_state = kv_get("scanner_state", {}) or {}
    except Exception:
        return None
    if not isinstance(scanner_state, dict):
        return None
    signals = scanner_state.get("signals")
    if not isinstance(signals, dict):
        return None
    last_scan = _parse_when(scanner_state.get("last_scan"))
    if last_scan is None or last_scan > now or (now - last_scan) > timedelta(
        minutes=RETRY_SIGNAL_MAX_SCAN_AGE_MINUTES
    ):
        return None
    return signals


def _entry_signal_active(row: dict, signals: dict | None) -> bool:
    """True when the snapshot shows this trade's strategy STILL emitting the
    same-direction entry signal. Strategies that publish directional_signals
    gate on the per-direction entry flag (the scalar entry_signal can be
    false while the other direction fires)."""
    if not isinstance(signals, dict):
        return False
    sid = str(row.get("strategy_id") or row.get("strategy") or "").strip()
    sig = signals.get(sid)
    if not isinstance(sig, dict):
        return False
    direction = str(row.get("direction") or "").strip().lower()
    directional = sig.get("directional_signals")
    if isinstance(directional, dict) and f"{direction}_entry" in directional:
        return bool(directional.get(f"{direction}_entry"))
    return bool(sig.get("entry_signal")) and (
        str(sig.get("direction") or "").strip().lower() == direction
    )


def mirror_equity_slice(equity: float, settings: dict | None = None) -> tuple[float, dict]:
    """SLICE-1 (Propr): one roster member's equal share of the CHALLENGE account.

    The mirror had the same defect the Hyperliquid live path did — every roster
    member sized against the FULL challenge balance, with no member aware that
    five others were sizing against the same dollars. On the live $5,000 phase
    with a 6-strategy roster that is not a theoretical over-allocation, it is a
    challenge-ending one:

        per-trade risk  = 5000 * 2%      = $100
        six stop-outs   = $600           = 4x the $150 daily-loss limit,
                                           and 2x the $300 drawdown allowance

    i.e. one bad session inside the rules of the game ends the attempt. Dividing
    first makes six simultaneous stop-outs $100 total — 67% of the daily limit —
    and keeps worst-case exposure at MIRROR_RISK_PCT of the challenge no matter
    how large the roster grows.

    Returns (slice_usd, meta). A display estimate without settings retains its
    historical fallback. Submission requires a valid, current roster snapshot.
    """
    meta: dict = {"roster_size": None, "challenge_equity_usd": round(float(equity or 0.0), 2)}
    try:
        roster = mirror_roster() if settings is None else mirror_roster(settings)
        n = max(len(roster), 1)
    except Exception:
        if settings is not None:
            raise
        return float(equity), {**meta, "reason": "roster unreadable — sized off full equity"}
    return float(equity) / n, {**meta, "roster_size": n,
                               "slice_usd": round(float(equity) / n, 2)}


def _size_mirror_order(
    asset: str, mid: float, stop_price: float,
    leverage: float | None, equity: float, risk_scale: float = 1.0,
    *, settings: dict | None = None,
) -> tuple[float, str | None]:
    """Independent Propr sizing: the operator's mirror risk (see
    mirror_risk_fraction) of this member's SLICE of challenge equity at the
    stop distance, notional-capped inside the venue's leverage room.
    Returns (size, skip_reason).

    ``equity`` is the member's slice (see mirror_equity_slice), not the account —
    the notional headroom below is therefore also per-slice, so N members cannot
    collectively exceed the challenge balance."""
    risk = mirror_risk_fraction(settings) * max(0.0, min(1.0, float(risk_scale)))
    stop_dist = abs(mid - stop_price)
    if stop_dist <= 0:
        return 0.0, "zero stop distance"
    size = (equity * risk) / stop_dist
    headroom = _NOTIONAL_LEVERAGE_HEADROOM.get(asset, _DEFAULT_NOTIONAL_HEADROOM)
    if leverage:
        headroom = min(headroom, max(1.0, float(leverage)))
    max_notional = equity * headroom
    if size * mid > max_notional:
        size = max_notional / mid
    return size, None


def _notify_mirror_failure(
    trade_id: str, entry: dict, kind: str, *, reason: str | None = None
) -> None:
    """Terminal mirror failures must reach the operator, not just the page."""
    detail = str(reason or entry.get("reason") or "")
    try:
        from forven.notifications import emit_notification
        emit_notification(
            "propr_mirror_failure",
            severity="warning",
            source="propr_mirror",
            title=f"Propr mirror {kind} failed ({entry.get('asset')})",
            summary=(
                f"{entry.get('strategy')} {entry.get('asset')} {entry.get('direction')} "
                f"(trade {trade_id}): {detail}"
            ),
            body=detail,
            dedupe_key=f"propr_mirror_failure:{trade_id}:{kind}",
        )
    except Exception as exc:
        log.debug("Could not emit propr mirror failure notification: %s", exc)


def _position_key(propr, asset, direction) -> tuple[str, str]:
    """(normalized asset, long|short) — the identity Propr nets positions by."""
    side = str(direction or "").strip().lower()
    return (
        propr.normalize_asset(str(asset or "")),
        "long" if side == "long" else "short",
    )


def _position_size(row: dict) -> float:
    """Use magnitude for net claims. Venue shorts can have a signed quantity."""
    sizes: set[float] = set()
    for key in ("quantity", "size", "szi"):
        if row.get(key) in (None, ""):
            continue
        size = _record_num(row[key])
        if not size:
            raise ValueError("cannot verify open position size")
        sizes.add(abs(size))
    if len(sizes) != 1:
        raise ValueError("cannot verify open position size")
    return sizes.pop()


def _positions(propr: Any, account: str | None) -> list[dict]:
    """A malformed or cross-account read is never evidence of a flat position."""
    rows = propr.raw_positions()
    if not isinstance(rows, list):
        raise ValueError("invalid position list")
    assets: set[str] = set()
    for row in rows:
        if (not isinstance(row, dict) or not (row.get("asset") or row.get("base") or row.get("coin"))
                or (account and not matches_account(row, account))):
            raise ValueError("invalid position")
        names = {propr.normalize_asset(str(row[k])) for k in ("asset", "base", "coin") if row.get(k)}
        if len(names) != 1 or not (asset := names.pop()) or asset in assets:
            raise ValueError("ambiguous net position")
        assets.add(asset)
        _position_size(row)
    return rows


def _venue_position_keys(propr, positions) -> set[tuple[str, str]]:
    """(asset, side) for every venue position row, sided by the ADAPTER's
    quantity-aware ``position_side`` — a payload with a missing or
    unrecognized side field must never misclassify a real long as short
    (Codex P1 on #113: that would retire the tracked leg and cancel its
    live brackets)."""
    keys: set[tuple[str, str]] = set()
    for pos in positions or []:
        if not isinstance(pos, dict):
            continue
        asset = propr.normalize_asset(str(pos.get("asset") or pos.get("coin") or pos.get("base") or ""))
        if asset:
            keys.add((asset, propr.position_side(pos)))
    return keys


def _netting_conflict(propr, state: dict, trade_id: str, asset: str, direction: str) -> str | None:
    """PROPR-NET-1: the reason this open must not be placed, else None.

    Propr keeps ONE netted position per asset, so an opposite-side open is a
    reduce/flip of an existing leg, not a new hedged position — and the venue
    cancels every resting protective stop when the position flips (observed
    2026-07-31: one entry flipped the ETH book long->short and Propr cancelled
    all three resting ETH stops, leaving the exposure unprotected). Check both
    this mirror's open legs and the venue book; an unreadable venue fails
    CLOSED — an order that cannot be verified safe is not placed."""
    opposite = ("short" if direction == "long" else "long")
    same_side: list[float] = []
    for other_id, other in state.items():
        if other_id == trade_id or not isinstance(other, dict):
            continue
        other_asset = propr.normalize_asset(str(other.get("asset") or ""))
        if other_asset == asset and (
            other.get("bracket_cancel_pending") or other.get("bracket_resize_pending")
            or other.get("bracket_cancel_unverified") or other.get("close_pending")
        ):
            return (
                f"bracket cleanup pending: mirrored trade {other_id} still has an "
                f"unverified reduce-only order on {asset}"
            )
        if other.get("status") not in _UNRESOLVED_CLAIM_STATUSES:
            continue
        if _position_key(propr, other.get("asset"), other.get("direction")) == (asset, opposite):
            return (
                f"netting conflict: mirrored trade {other_id} holds the opposite side of "
                f"{asset} and Propr nets one position per asset"
            )
        if other_asset == asset:
            same_side.append(_num(other.get("quantity")) or 0.0)
    try:
        binding = mirror_binding()
        positions = _positions(propr, binding.get("account_id"))
    except Exception:
        return "venue positions unreadable — failing closed on the netting check"
    if (asset, opposite) in _venue_position_keys(propr, positions):
        return (
            f"netting conflict: the venue already holds an opposite-side {asset} position "
            "and Propr nets one position per asset"
        )
    actual = sum(_position_size(row) for row in positions if
                 propr.normalize_asset(str(row.get("asset") or row.get("coin") or row.get("base"))) == asset)
    if actual and not same_side:
        return f"unmanaged position: the mirror does not own the venue's {asset} exposure"
    if binding and same_side and (
        not all(same_side) or not math.isclose(actual, sum(same_side), rel_tol=1e-8, abs_tol=1e-12)
    ):
        return f"position size mismatch: cannot verify all mirrored claims on {asset}"
    return None


def _record_open_error(trade_id: str, entry: dict, reason: str) -> None:
    """Bounded-retry bookkeeping for a failed open attempt; notifies once the
    failure turns terminal."""
    entry["attempts"] = int(entry.get("attempts") or 0) + 1
    entry["reason"] = reason
    if entry["attempts"] < MAX_OPEN_ATTEMPTS:
        entry["status"] = "error"
    else:
        entry["status"] = "failed"
        log.error("Propr mirror open for trade %s FAILED terminally: %s", trade_id, reason)
        _notify_mirror_failure(trade_id, entry, "open")


def _entry_refusal(row: dict, sized_for: dict, now: datetime) -> str | None:
    """Recheck local consent and the exact source after each slow venue read."""
    from forven.exchange.risk import is_trading_allowed
    from forven.sim.clock import is_sim_active

    current = _settings()
    if not propr_enabled() or not mirror_enabled(current):
        return "cannot confirm mirror is enabled"
    if paper_test_blocks_orders(current) or is_sim_active():
        return "paper test or simulation is active"
    roster = mirror_roster(current)
    if (roster != mirror_roster(sized_for) or roster_mode(current) != roster_mode(sized_for)
            or mirror_risk_fraction(current) != mirror_risk_fraction(sized_for)):
        return "roster or risk settings changed during sizing"
    sid = _trade_roster_key(row, set(roster))
    joined, opened = _parse_when(roster.get(sid or "")), _parse_when(row.get("opened_at"))
    if not sid or not joined or not opened or not joined <= opened <= now:
        return "cannot verify the source trade opened after roster admission"
    if _roster_trades({sid}, trade_id=str(row["id"])) != [row]:
        return "source trade changed or is awaiting reconciliation"
    allowed, why = is_trading_allowed()
    return None if allowed else f"trading halted: {why}"


def _mirror_open(
    propr, row: dict, state: dict, equity: float, now: datetime,
    risk_budget: dict | None = None,
) -> None:
    trade_id = str(row["id"])
    entry = state.setdefault(trade_id, {"status": "pending", "attempts": 0})
    entry.update({
        "strategy": str(row.get("strategy_id") or row.get("strategy") or ""),
        "asset": str(row.get("asset") or ""),
        "direction": str(row.get("direction") or ""),
        "source_execution_type": str(row.get("execution_type") or ""),
    })

    asset = propr.normalize_asset(str(row.get("asset") or ""))
    direction = str(row.get("direction") or "").strip().lower()
    stop_price, tp_price = _stop_and_tp(row)
    if direction not in ("long", "short"):
        entry.update({"status": "skipped", "reason": "unknown source direction"})
        return
    if stop_price is None:
        entry.update({"status": "skipped", "reason": "source trade has no stop — never mirror unprotected"})
        return

    mid = _num(propr.get_all_mids().get(asset))
    if mid is None:
        _record_open_error(trade_id, entry, f"no mid price for {asset}")
        return

    # Price already through the stop => the trade is over before we arrived.
    if (direction == "long" and mid <= stop_price) or (direction == "short" and mid >= stop_price):
        entry.update({"status": "skipped", "reason": "price already beyond the stop at mirror time"})
        return

    # PROPR-NET-1: never place an open that would net against an opposite-side
    # leg. Deferred (status pending), not skipped — it mirrors normally if the
    # opposite leg closes inside the freshness window, and past the window the
    # tick loop expires it to a stale skip like any other aged entry.
    conflict = _netting_conflict(propr, state, trade_id, asset, direction)
    if conflict:
        entry.update({"status": "pending", "reason": f"deferred: {conflict}"})
        return

    # SLICE-1: size against this member's share of the challenge, not the whole
    # balance. Six members each sizing off full equity put 2x the account at risk
    # and could exhaust the drawdown allowance in one session.
    settings = _settings()
    if not mirror_enabled(settings) or paper_test_blocks_orders(settings):
        entry.update({"status": "pending", "reason": "deferred: mirror disabled or paper test active"})
        return
    slice_usd, slice_meta = mirror_equity_slice(equity, settings)
    entry["capital_slice"] = slice_meta
    risk_scale = float((risk_budget or {}).get("risk_scale") or 1.0)
    if risk_scale < 1.0:
        entry["recovery_risk_scale"] = risk_scale
    size, skip_reason = _size_mirror_order(
        asset, mid, stop_price, row.get("leverage"), slice_usd, risk_scale, settings=settings
    )
    if skip_reason or _num(size) is None:
        entry.update({"status": "skipped", "reason": skip_reason or "size resolved to zero"})
        return

    # PROPR-3: loss-at-stop of everything already open counts against the
    # remaining daily budget, so N concurrent stop-outs can't stack past the
    # venue's daily cap. Deferred (status stays pending) — it retries next
    # tick and mirrors normally if room frees up inside the freshness window.
    risk_usd = size * abs(mid - stop_price)
    if risk_budget is not None:
        if risk_usd > risk_budget.get("remaining", 0.0):
            entry.update({
                "status": "pending",
                "reason": (
                    f"deferred: risk-at-stop ${risk_usd:.2f} exceeds the remaining "
                    f"{risk_budget.get('limit') or 'daily'} budget "
                    f"${risk_budget.get('remaining', 0.0):.2f}"
                ),
            })
            return

    if refusal := _entry_refusal(row, settings, now):
        entry.update({"status": "pending", "reason": f"deferred: {refusal}"})
        return
    account_id, attempt_id = propr.resolve_account()
    binding = mirror_binding()
    if not account_id or (binding and binding["scope"] != challenge_key("mirror", account_id, attempt_id)):
        entry.update(status="pending", reason="deferred: cannot verify the challenge account")
        return
    lev = propr.set_leverage(asset, float(row.get("leverage") or 1.0))
    if not isinstance(lev, dict) or lev.get("error") or lev.get("sim") or not _num(lev.get("leverage")):
        _record_open_error(trade_id, entry, "Could not confirm leverage. Check account access and retry.")
        return

    if refusal := _entry_refusal(row, settings, now):
        entry.update({"status": "pending", "reason": f"deferred: {refusal}"})
        return
    if propr.resolve_account() != (account_id, attempt_id):
        entry.update(status="pending", reason="deferred: challenge account changed during sizing")
        return

    from forven.exchange.propr import deterministic_ulid

    # Persist the intent BEFORE the irreversible operation. On timeout, process
    # death or a failed receipt write, recovery looks up this exact intent.
    # Only an authoritative fill can turn a reservation into a closeable leg.
    root = f"propr-mirror:{trade_id}"
    entry.update(
        status="entry_unconfirmed", account_id=str(account_id), attempt_id=attempt_id, requested_size=size,
        intent_id=deterministic_ulid(f"{root}:entry"), submitted_at=now.isoformat(),
        reason=_ENTRY_REVIEW, stop_price=float(stop_price), risk_usd=risk_usd,
    )
    try:
        _save_state(state)
    except Exception:
        entry.update(status="pending", reason="deferred: cannot store the order intent, check local storage")
        return

    try:
        result = propr.market_order(
            asset, "buy" if direction == "long" else "sell", size,
            stop_loss_price=stop_price, take_profit_price=tp_price, idempotency_key=root,
        )
    except Exception:
        # A transport error may follow an accepted order. Do not retry or
        # persist the exception (which may include a credential).
        log.warning("No submission receipt for Propr trade %s. Awaiting exact order verification.", trade_id)
        return
    if not isinstance(result, dict):
        return
    if result.get("error"):
        # Only documented pre-submit refusals can be retried on a later pass.
        if result.get("liquidity_blocked") or str(result["error"]).startswith((
            "Could not get mid price for ", "order size for ", "refusing inverted stop-loss for ",
        )):
            _record_open_error(trade_id, entry, "Venue preflight refused the order. Check liquidity, price and size.")
        return
    if not matches_account(result, str(account_id)):
        return
    for field in ("entry_order_id", "stop_order_id", "take_profit_order_id"):
        value = result.get(field)
        if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip():
            entry[field] = str(value)
    if "stop" in (result.get("protective_leg_failed") or []):
        entry["stop_rejected"] = True
    _save_state(state)
    _confirm_mirror_entry(propr, trade_id, entry, now, state)
    if entry["status"] == "open" and risk_budget is not None:
        risk_budget["remaining"] = max(0.0, risk_budget["remaining"] - entry["risk_usd"])


_ENTRY_REVIEW = (
    "Entry unconfirmed. Verify the order and protective stop on the original Propr account. "
    "New entries are paused while Forven checks the order history."
)


def _discover_order_ids(propr: Any, trade_id: str, entry: dict) -> None:
    """After a lost response, recover only uniquely attributable order IDs."""
    from forven.exchange.propr import deterministic_ulid

    rows = _read_order_rows(propr) or {}
    for field, suffix in (("entry_order_id", "entry"), ("stop_order_id", "stop"),
                          ("take_profit_order_id", "tp")):
        if entry.get(field):
            continue
        expected = deterministic_ulid(f"propr-mirror:{trade_id}:{suffix}")
        matches = [(oid, row) for oid, row in rows.items()
                   if row.get("intentId") == expected and str(row.get("accountId")) == entry.get("account_id")]
        if len(matches) != 1:
            continue
        oid, order = matches[0]
        if field != "entry_order_id" and (
            order.get("reduceOnly") is not True or _bracket_identity_conflicts({**entry, field: oid}, field, order)
        ):
            continue
        entry[field] = oid


def _confirm_mirror_entry(propr: Any, trade_id: str, entry: dict, now: datetime, state: dict) -> None:
    """Never use a mid, the requested size, or a shared position as a fill."""
    if not entry.get("entry_order_id") or (not entry.get("stop_order_id") and not entry.get("stop_rejected")):
        _discover_order_ids(propr, trade_id, entry)
    oid = entry.get("entry_order_id")
    if not oid:
        return
    readable, order = _read_order_row(propr, str(oid))
    fill = confirmed_entry(entry, order) if readable and order else None
    if fill is None:
        return
    if fill.quantity == 0:
        entry.update(status="skipped", reason="Venue confirmed no entry fill.", risk_usd=0.0,
                     confirmed_unfilled=True)
        _cancel_bracket_legs(propr, entry["asset"], entry, trade_id=trade_id)
        return
    if not entry.get("stop_order_id") and not entry.get("stop_rejected"):
        # An absent receipt is not proof a protective order failed. Do not
        # place a second bracket over a possibly active one.
        return
    stop_price = _num(entry.get("stop_price"))
    if not stop_price or not fill.price:
        return
    entry.update(
        status="open", reason=None, quantity=fill.quantity, entry_price=fill.price,
        risk_usd=fill.quantity * abs(fill.price - stop_price),
        opened_at=entry["submitted_at"], confirmed_at=now.isoformat(),
    )
    if entry.pop("stop_rejected", False):
        _rearm_or_close_unprotected(
            propr, trade_id, entry, entry["asset"], entry["direction"], stop_price, now, state,
        )
    if entry["status"] == "open" and entry.get("stop_order_id"):
        # A batch may return a stop ID even if the order is already rejected.
        # Check it before admitting the next entry in this same pass.
        _, stop = _read_order_row(propr, str(entry["stop_order_id"]))
        _check_protection(trade_id, entry, stop)


def _rearm_or_close_unprotected(
    propr, trade_id: str, entry: dict, asset: str, direction: str,
    stop_price: float, now: datetime, state: dict,
) -> None:
    """Arm a rejected stop leg standalone; flatten the mirror if it won't arm."""
    quantity = _num(entry.get("quantity")) or 0.0
    rearmed = None
    try:
        rearmed = propr.place_protective_stop(asset, direction, quantity, float(stop_price))
    except Exception:
        log.error("Propr mirror: cannot verify replacement stop for trade %s", trade_id)
    if isinstance(rearmed, dict) and not rearmed.get("error") and rearmed.get("stop_order_id"):
        entry["stop_order_id"] = str(rearmed["stop_order_id"])
        entry["protective_stop_rearmed"] = True
        log.warning("Propr mirror: re-armed the rejected stop leg for trade %s", trade_id)
        return

    err = "Check the protective orders on the original Propr account."
    entry["stop_unarmed"] = True
    entry["reason"] = f"stop leg rejected and could not be re-armed: {err}"
    log.critical(
        "Propr mirror: %s %s for trade %s is UNPROTECTED (stop rejected, re-arm failed: %s) "
        "— closing the mirrored position", asset, direction, trade_id, err,
    )
    try:
        from forven.notifications import emit_notification
        emit_notification(
            "propr_mirror_unprotected",
            severity="critical",
            source="propr_mirror",
            title=f"Propr mirror position UNPROTECTED ({asset})",
            summary=(
                f"{entry.get('strategy')} {asset} {direction} (trade {trade_id}): the stop "
                "leg was rejected and could not be re-armed — closing the mirrored position."
            ),
            body=str(err or ""),
            dedupe_key=f"propr_mirror_unprotected:{trade_id}",
        )
    except Exception as exc:
        log.debug("Could not emit propr mirror unprotected notification: %s", exc)
    # Flatten: an unprotected leveraged position on a challenge account is a
    # worse outcome than an unmirrored trade. _mirror_close sets the terminal
    # status (closed / retryable error) itself.
    try:
        _mirror_close(propr, trade_id, entry, now, state)
    except Exception:
        # An entry error is eligible to open again. This is a *filled* leg.
        log.error("Propr mirror: cannot verify emergency exit for %s", trade_id)
        entry["status"] = "close_failed"
        entry["reason"] = "Emergency exit unconfirmed. Review the position and its stop at Propr."


_BRACKET_KEYS = ("stop_order_id", "take_profit_order_id")
_CANCEL_THROTTLED = "venue rate limited bracket cleanup; retry next tick"
_CANCELLED = frozenset({"cancelled", "canceled", "rejected", "expired"})


def _check_protection(trade_id: str, entry: dict, stop: dict | None) -> None:
    """Pause entries on missing protection without duplicating a stop or blocking an exit."""
    status = _order_row_status(stop) if stop else ""
    if status in _CANCELLED:
        warning = "The venue stop is no longer active. Check protection at Propr."
    elif not stop or status not in {"open", "new", "pending", "partially_filled"} or (
        _bracket_identity_conflicts(entry, "stop_order_id", stop) or stop.get("error")
    ):
        warning = "Cannot confirm an active protective stop. Check the order at Propr."
    elif "quantity" in stop and not math.isclose(
        (_num(stop["quantity"]) or 0.0) - (_order_row_filled_size(stop) or 0.0),
        _num(entry.get("quantity")) or 0.0, rel_tol=1e-8, abs_tol=1e-12,
    ):
        warning = "The remaining stop size differs from the mirror position. Review exposure at Propr."
    else:
        entry.pop("protection_warning", None)
        return
    if entry.get("protection_warning") != warning:
        _notify_mirror_failure(trade_id, entry, "stop verification", reason=warning)
    entry["protection_warning"] = warning


def _remember_retired_partial(entry: dict, leg_key: str, order: dict | None) -> None:
    """A later cancellation receipt can omit the fill seen before cancellation."""
    if not order or _order_row_status(order) == "filled":
        return
    def quantity(value: object) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        try:
            number = float(value)
        except (ValueError, OverflowError):
            return None
        return number if math.isfinite(number) and number >= 0 else None

    reported = [quantity(order[key]) for key in _FILL_QUANTITY_KEYS if key in order]
    accounted = quantity(entry.get(f"bracket_partial_accounted_{leg_key}", 0))
    if (
        accounted is None or any(value is None or value > accounted for value in reported)
        or (_order_row_status(order) == "partially_filled" and not any(reported))
    ):
        entry[f"bracket_partial_review_{leg_key}"] = True


def _bracket_identity_conflicts(entry: dict, leg_key: str, order: dict) -> bool:
    """Historical order rows can be sparse. Never ignore a supplied contradiction."""
    expected_id = str(entry[leg_key])
    if any(str(order[key]) != expected_id for key in ("orderId", "order_id", "id") if key in order):
        return True
    asset = str(entry.get("asset") or "").strip().upper()
    if not asset or any(
        str(order[key]).strip().upper() != asset for key in ("asset", "base") if key in order
    ):
        return True
    if any(order[key] is not True for key in ("reduceOnly", "reduce_only") if key in order):
        return True
    # Propr positionSide describes the order. A stop on a short is a BUY.
    direction = str(entry.get("direction") or "").strip().lower()
    closing_side = {"long": "sell", "short": "buy"}.get(direction)
    if "side" in order and str(order["side"]).strip().lower() != closing_side:
        return True
    kind = "stop_market" if leg_key == "stop_order_id" else "take_profit_market"
    if "type" in order and str(order["type"]).strip().lower() != kind:
        return True
    account = entry.get("account_id")
    return bool(account) and any(
        str(order[key]) != str(account) for key in ("accountId", "account_id") if key in order
    )


_BRACKET_IDENTITY_ERROR = "order identity conflicts with the retired bracket; review required"


def _retired_bracket_error(
    entry: dict, leg_key: str, readable: bool, order: dict | None
) -> str | None:
    """A terminal order can still represent an unaccounted reduction of a sibling."""
    if order and _bracket_identity_conflicts(entry, leg_key, order):
        return _BRACKET_IDENTITY_ERROR
    status = _order_row_status(order) if order else ""
    label = "stop" if leg_key == "stop_order_id" else "take-profit"
    _remember_retired_partial(entry, leg_key, order)
    if entry.get(f"bracket_partial_review_{leg_key}"):
        return "unattributed partial fill; review required"
    if status == "filled" and str(entry.get("bracket_filled") or "").strip().lower() == label:
        return None
    if status in _CANCELLED:
        return None
    state = status or ("absent" if readable else "unreadable")
    return f"fresh order state was {state}; bracket reconciliation pending"


def _cancel_retired_order(
    propr: Any, asset: str, entry: dict, leg_key: str, *, retry: bool, throttled: bool
) -> str | None:
    """Read pending orders first. Only retry a write for a known working order."""
    if entry.get("status") not in ("closed", "venue_missing") and not (
        entry.get("status") == "skipped" and entry.get("confirmed_unfilled") is True
    ):
        return "leg has not retired; preserve protection and review pending cleanup"
    leg_id = entry[leg_key]
    partial = False
    if retry:
        readable, order = _read_order_row(propr, str(leg_id))
        status = _order_row_status(order) if order else ""
        if status not in ("open", "pending", "new", "partially_filled"):
            return _retired_bracket_error(entry, leg_key, readable, order)
        if order and _bracket_identity_conflicts(entry, leg_key, order):
            return _BRACKET_IDENTITY_ERROR
        _remember_retired_partial(entry, leg_key, order)
        partial = status == "partially_filled" or entry.get(f"bracket_partial_review_{leg_key}")
    if throttled:
        return _CANCEL_THROTTLED
    try:
        cancelled = propr.cancel_order(asset, leg_id)
    except Exception as exc:
        cancelled = {"error": str(exc)}
    if not isinstance(cancelled, dict):
        return "venue returned no cancellation result"
    if cancelled.get("error"):
        message = str(cancelled["error"])
        if "too_many_requests" in message.lower() or "429" in message.split():
            return _CANCEL_THROTTLED
        return "venue unavailable" if message == "venue unavailable" else "cancel endpoint unavailable"
    if cancelled.get("sim") or (entry.get("account_id") and not matches_account(cancelled, entry["account_id"])):
        return "venue did not confirm cancellation on the original account"
    if "order_id" in cancelled and str(cancelled["order_id"]) != str(leg_id):
        return "venue returned a mismatched order id"
    if cancelled.get("already_filled_or_cancelled") or partial:
        # A fill can race the cancel. Never use a pre-write read as proof.
        readable, order = _read_order_row(propr, str(leg_id))
        return _retired_bracket_error(entry, leg_key, readable, order)
    if cancelled.get("cancelled") is not True:
        return "venue did not confirm cancellation"
    return None


def _cancel_bracket_legs(
    propr: Any,
    asset: str,
    entry: dict,
    *,
    trade_id: str | None = None,
    skip_leg_keys: set[str] | None = None,
    retry: bool = False,
    throttled: bool = False,
) -> dict[str, str]:
    """Cancel a retired leg's resting stop/TP orders and retain failures.

    The bracket legs are reduce-only so they can never re-open a position,
    but on a netted venue an orphan can still reduce a same-side sibling. A
    failed cancellation therefore remains durable state and is retried on
    later mirror ticks instead of being forgotten with the retired leg."""
    previous_failures = entry.get("bracket_cancel_pending")
    failures: dict[str, str] = {}
    if retry:
        failures = (
            dict(previous_failures) if isinstance(previous_failures, dict)
            else {"unknown": "malformed pending bracket state; review required"}
        )
    for leg_key in _BRACKET_KEYS:
        if skip_leg_keys and leg_key in skip_leg_keys:
            continue
        if retry and leg_key not in failures:
            continue
        if not entry.get(leg_key):
            if retry:
                failures[leg_key] = "missing order id; review required"
            continue
        reason = _cancel_retired_order(
            propr, asset, entry, leg_key, retry=retry, throttled=throttled
        )
        if reason:
            failures[leg_key] = reason
            throttled = throttled or reason == _CANCEL_THROTTLED
        else:
            failures.pop(leg_key, None)
            if retry:
                log.info("Propr mirror: verified retired trade %s %s cleanup", trade_id, leg_key)
    if failures:
        entry["bracket_cancel_pending"] = failures
        detail = "; ".join(
            f"{leg_key}: {reason}" for leg_key, reason in sorted(failures.items())
        )
        entry["bracket_cancel_error"] = detail
        report = log.error if previous_failures != failures else log.debug
        report(
            "Propr mirror: retired leg %s still has unverified bracket order(s): %s",
            trade_id or "<unknown>", detail,
        )
        # Retried every tick until it clears — tell the operator when the
        # failure first appears or changes, not 385 times (Aug 2026 incident).
        if trade_id and previous_failures != failures:
            _notify_mirror_failure(
                trade_id, entry, "bracket cancellation", reason=detail
            )
    else:
        entry.pop("bracket_cancel_pending", None)
        entry.pop("bracket_cancel_error", None)
    return failures


def _retry_pending_bracket_cancellations(propr: Any, state: dict, summary: dict) -> None:
    """Retry orphan-order cleanup retained on otherwise terminal legs."""
    throttled = False
    for trade_id, entry in state.items():
        if not isinstance(entry, dict) or not entry.get("bracket_cancel_pending"):
            continue
        asset = propr.normalize_asset(str(entry.get("asset") or ""))
        failures = _cancel_bracket_legs(
            propr, asset, entry, trade_id=str(trade_id), retry=True, throttled=throttled
        )
        if failures:
            throttled = throttled or _CANCEL_THROTTLED in failures.values()
            summary["bracket_cancel_pending"] = summary.get("bracket_cancel_pending", 0) + 1
        else:
            summary["bracket_cancel_recovered"] = summary.get("bracket_cancel_recovered", 0) + 1


def _defer_close(trade_id: str, entry: dict, reason: str) -> None:
    """Bounded deferral bookkeeping for a close that must not be placed yet."""
    attempts = int(entry.get("close_attempts") or 0) + 1
    entry["close_attempts"] = attempts
    entry["reason"] = reason
    if attempts >= MAX_CLOSE_ATTEMPTS:
        entry["status"] = "close_failed"
        log.error("Propr mirror: close for trade %s FAILED after %d attempts: %s",
                  trade_id, attempts, entry["reason"])
        _notify_mirror_failure(trade_id, entry, "close")


def _rearm_deferred_leg(propr, trade_id: str, entry: dict, asset: str, direction: str) -> None:
    """RACE-1 companion: a deferred or partially-closed leg whose brackets were
    already cancelled is real exposure with no stop until the next tick. Re-arm
    the stop at the entry's stored level; a leg that cannot be re-armed gets a
    critical notification rather than silent nakedness."""
    stop_price = _num(entry.get("stop_price"))
    quantity = _num(entry.get("quantity")) or 0.0
    if stop_price and quantity > 0:
        rearmed = None
        try:
            rearmed = propr.place_protective_stop(asset, direction, quantity, float(stop_price))
        except Exception as exc:
            rearmed = {"error": str(exc)}
        if isinstance(rearmed, dict) and not rearmed.get("error") and rearmed.get("stop_order_id"):
            entry["stop_order_id"] = str(rearmed["stop_order_id"])
            entry.pop("bracket_partial_accounted_stop_order_id", None)
            entry.pop("protection_warning", None)
            entry.pop("stop_unarmed", None)
            log.warning(
                "Propr mirror: re-armed the stop for trade %s while its close waits", trade_id
            )
            return
    entry["stop_unarmed"] = True
    log.critical(
        "Propr mirror: %s %s (trade %s) is waiting to close WITHOUT brackets — "
        "stop re-arm unavailable (stored stop %s)", asset, direction, trade_id,
        entry.get("stop_price"),
    )
    try:
        from forven.notifications import emit_notification
        emit_notification(
            "propr_mirror_unprotected",
            severity="critical",
            source="propr_mirror",
            title=f"Propr mirror leg unprotected while closing ({asset})",
            summary=(
                f"{entry.get('strategy')} {asset} {direction} (trade {trade_id}): brackets "
                "were cancelled ahead of a close that then had to wait, and the stop could "
                "not be re-armed."
            ),
            body=str(entry.get("reason") or ""),
            dedupe_key=f"propr_mirror_unprotected:{trade_id}",
        )
    except Exception as exc:
        log.debug("Could not emit propr mirror unprotected notification: %s", exc)


def _mirror_close(propr: Any, trade_id: str, entry: dict, now: datetime, state: dict | None = None) -> None:
    asset = propr.normalize_asset(str(entry.get("asset") or ""))
    direction = str(entry.get("direction") or "").strip().lower()
    quantity = _record_num(entry.get("quantity"))
    if not asset or direction not in ("long", "short") or quantity is None or quantity < 0:
        _defer_close(trade_id, entry, "Cannot verify the position identity or quantity. Check the venue.")
        return
    if entry.get("close_pending"):
        _verify_pending_close(propr, trade_id, entry, now)
        return
    if quantity == 0:
        entry.update({"status": "closed", "reason": "nothing to close (zero mirrored quantity)"})
        # A zero-claim leg can still carry live bracket orders (e.g. its claim
        # was consumed piecemeal by partial fills) — a terminal record must not
        # strand a resting reduce-only order that can fire into another leg's
        # share of the netted position.
        _cancel_bracket_legs(propr, asset, entry, trade_id=trade_id)
        return

    # PROPR-LEG-2 (Codex P1 on #113): when another tracked-open leg shares the
    # SAME side of this netted position, a reduce-only close sized off this
    # leg's ledger quantity can consume the OTHER leg's share (this leg's stop
    # may have filled venue-side between attribution passes). Close only what
    # the venue holds beyond the other legs' claims; if nothing is left, the
    # venue already consumed this leg. The ambiguity only exists with another
    # same-side leg — a sole leg keeps the plain path, where a reduce-only
    # close is harmless by construction. ``state`` is optional only for older
    # callers/tests; the tick always passes it.
    key = _position_key(propr, entry.get("asset"), entry.get("direction"))
    # close_failed siblings count as claims (Codex P1 on #116, round 2b): an
    # unconfirmed close means the sibling's venue share may still be live, and
    # dropping it from the clamp would hand this close the sole-leg path — the
    # blind full-quantity close this function exists to prevent. The claim
    # clears when venue state proves it flat (venue_missing / a flat side) or
    # a bracket fill retires it.
    if any(
        tid != trade_id and e.get("status") == "entry_unconfirmed"
        and _position_key(propr, e.get("asset"), e.get("direction")) == key
        for tid, e in (state or {}).items()
    ):
        _defer_close(trade_id, entry, "Cannot verify a pending entry's share of this position.")
        return
    others = [
        (tid, e) for tid, e in (state or {}).items()
        if tid != trade_id and isinstance(e, dict)
        and e.get("status") in _UNRESOLVED_CLAIM_STATUSES
        and _position_key(propr, e.get("asset"), e.get("direction")) == key
    ]
    clamped_from = None
    if others:
        # RACE-1 (Codex P1 on #116, round 2): between any snapshot and the
        # close submission this leg's OWN brackets can fill — most likely on
        # exactly the price move that closed the source trade — and a bracket
        # fill after sizing double-reduces this leg's claim, with the excess
        # coming out of the sibling's share. So cancel own brackets FIRST and
        # verify their final state: once confirmed cancelled they can never
        # fill mid-close. Sibling-bracket races stay safe by arithmetic — a
        # sibling fill reduces the venue quantity and that sibling's claim
        # equally, leaving the clamp margin intact.
        cancel_errors: dict[str, str] = {}
        for leg_key in ("stop_order_id", "take_profit_order_id"):
            oid = entry.get(leg_key)
            if not oid:
                continue
            try:
                cancelled = propr.cancel_order(asset, oid)
                if not isinstance(cancelled, dict):
                    cancel_errors[leg_key] = "venue returned no cancellation result"
                elif (cancelled.get("error") or cancelled.get("sim")
                      or (entry.get("account_id") and not matches_account(cancelled, entry["account_id"]))
                      or str(cancelled.get("order_id", oid)) != str(oid)):
                    cancel_errors[leg_key] = "venue did not verify the requested cancellation"
                elif cancelled.get("already_filled_or_cancelled") or cancelled.get("cancelled") is not True:
                    cancel_errors[leg_key] = (
                        "venue says already filled or cancelled; order state not yet confirmed"
                    )
            except Exception:
                cancel_errors[leg_key] = "cancellation receipt unavailable"
                log.debug("Propr mirror: bracket cancel %s before close failed", oid)
        orders = _read_order_rows(propr)
        if orders is None:
            _defer_close(trade_id, entry, (
                "bracket cancellation/order state is unverified because the order book is "
                "unreadable — cannot prove a bracket will not race the close; deferring"
            ))
            if cancel_errors:
                entry["bracket_cancel_unverified"] = sorted(cancel_errors)
                _notify_mirror_failure(trade_id, entry, "bracket cancellation")
            # A successfully-cancelled stop must be replaced while the close
            # waits. An errored/ambiguous stop may still be live, so placing a
            # duplicate could consume a sibling claim later.
            if "stop_order_id" not in cancel_errors:
                _rearm_deferred_leg(propr, trade_id, entry, asset, direction)
            return
        for leg_key, label in (("stop_order_id", "stop"), ("take_profit_order_id", "take-profit")):
            oid = entry.get(leg_key)
            order = orders.get(str(oid)) if oid else None
            if order is None:
                # Absent from the listing after a cancel that raised nothing:
                # it was resting and is now gone — no fill to account.
                continue
            if _bracket_identity_conflicts(entry, leg_key, order):
                cancel_errors[leg_key] = "venue returned conflicting order details"
                continue
            status = _order_row_status(order)
            if status == "filled":
                entry.update({
                    "status": "closed",
                    "reason": (
                        f"{label} order {oid} filled in the close race window — the venue "
                        "consumed this leg's share before the mirror close was placed"
                    ),
                    "exit_price": _order_row_fill_price(order),
                    "closed_quantity": _order_row_filled_size(order) or entry.get("quantity"),
                    "closed_at": now.isoformat(),
                    "bracket_filled": label,
                })
                log.warning(
                    "Propr mirror: %s for trade %s filled before its close could be "
                    "placed — retiring the leg instead of closing", label, trade_id,
                )
                return
            if status in _CANCELLED:
                # Even if the cancellation call itself failed, the fresh order
                # row proves this bracket can no longer race the close.
                cancel_errors.pop(leg_key, None)
            if status == "partially_filled" or status in _CANCELLED:
                filled_so_far = float(_order_row_filled_size(order) or 0.0)
                accounted_key = f"bracket_partial_accounted_{leg_key}"
                accounted = float(_num(entry.get(accounted_key)) or 0.0)
                delta = filled_so_far - accounted
                if delta > 1e-12:
                    entry[accounted_key] = filled_so_far
                    quantity = max(0.0, quantity - delta)
                    entry["quantity"] = round(quantity, 10)
        if quantity <= 1e-12:
            entry.update({
                "status": "closed",
                "reason": "brackets consumed the whole claim before the close was placed",
                "closed_at": now.isoformat(),
            })
            return
        if cancel_errors:
            failed_legs = ", ".join(sorted(cancel_errors))
            details = "; ".join(
                f"{leg_key}: {reason}" for leg_key, reason in sorted(cancel_errors.items())
            )
            _defer_close(trade_id, entry, (
                f"bracket cancellation unverified ({failed_legs}) — deferring to avoid "
                f"a bracket/close race that could consume a sibling claim: {details}"
            ))
            entry["bracket_cancel_unverified"] = sorted(cancel_errors)
            log.error(
                "Propr mirror: close for trade %s deferred because bracket cancellation "
                "could not be verified: %s", trade_id, details,
            )
            _notify_mirror_failure(trade_id, entry, "bracket cancellation")
            # Re-arm only when the old stop is known not to be live. If its
            # cancellation is the uncertainty, another reduce-only stop could
            # later fire as well and consume a same-side sibling's share.
            if "stop_order_id" not in cancel_errors:
                _rearm_deferred_leg(propr, trade_id, entry, asset, direction)
            return
        entry.pop("bracket_cancel_unverified", None)
        try:
            positions = _positions(propr, entry.get("account_id"))
        except Exception:
            # Unreadable venue + shared side: deferring is the only close that
            # cannot be wrong. Brackets are already cancelled, so re-arm the
            # stop while we wait. Bounded, so a persistent outage still
            # surfaces as close_failed instead of deferring forever.
            _defer_close(trade_id, entry, (
                f"venue positions unreadable — deferring: another mirrored leg shares "
                f"this {key[0]} {key[1]} position and a blind close could consume its share"
            ))
            _rearm_deferred_leg(propr, trade_id, entry, asset, direction)
            return
        venue_qty = 0.0
        for pos in positions:
            if not isinstance(pos, dict):
                continue
            pos_asset = propr.normalize_asset(str(pos.get("asset") or pos.get("coin") or pos.get("base") or ""))
            if pos_asset == key[0] and propr.position_side(pos) == key[1]:
                venue_qty += _position_size(pos)
        claims = [_num(e.get("quantity")) for _, e in others]
        if None in claims:
            _defer_close(trade_id, entry, "Cannot verify another leg's share of the position.")
            _rearm_deferred_leg(propr, trade_id, entry, asset, direction)
            return
        other_claims = sum(claims)
        if venue_qty <= 1e-12:
            # One flat read is NOT proof: _retire_venue_missing_legs demands
            # _VENUE_MISSING_TICKS consecutive misses precisely because a
            # single partial positions response can omit a real leg. Defer —
            # the venue_missing hysteresis retires the leg (and releases its
            # claim) once the flat side is corroborated, and the re-armed stop
            # keeps any REAL residual protected meanwhile (a reduce-only stop
            # on a truly flat side is inert and is cancelled at retire time).
            _defer_close(trade_id, entry, (
                f"venue side {key[0]} {key[1]} reads flat — deferring for "
                "venue_missing corroboration before treating the leg as consumed"
            ))
            _rearm_deferred_leg(propr, trade_id, entry, asset, direction)
            return
        closable = min(quantity, venue_qty - other_claims)
        if closable <= 0:
            # The venue holds LESS than the same-side claims but is not flat:
            # some leg was (partly) consumed, and which one is unknowable from
            # position data alone. Guessing here retires brackets on a possibly
            # live leg — defer instead and let the attribution pass (which
            # reads per-order status) resolve identity. Bounded, so a
            # persistent mismatch still alarms as close_failed. Brackets are
            # already cancelled, so re-arm the stop while we wait.
            _defer_close(trade_id, entry, (
                f"deferred: venue {key[0]} {key[1]} holds {venue_qty:.10g} against "
                f"{other_claims + quantity:.10g} of same-side mirror claims — the deficit "
                "cannot be attributed to a specific leg yet"
            ))
            _rearm_deferred_leg(propr, trade_id, entry, asset, direction)
            return
        if closable < quantity:
            clamped_from = quantity
            log.warning(
                "Propr mirror: clamping close for trade %s from %.10g to %.10g — venue %s %s "
                "holds %.10g and other mirrored legs claim %.10g; the residual stays open "
                "and bracketed",
                trade_id, quantity, closable, key[0], key[1], venue_qty, other_claims,
            )

    ask_qty = quantity if clamped_from is None else closable
    # A reduce-only order can still consume a same-side sibling. Persist the
    # outstanding request before dispatch, including on the emergency path.
    pending = {"quantity": ask_qty, "submitted_at": now.isoformat(), "shared": bool(others)}
    entry["close_pending"] = pending
    if state is not None:
        try:
            _save_state(state)
        except Exception:
            entry.pop("close_pending")
            _defer_close(trade_id, entry, "Could not record the exit request. Check local storage.")
            if others:
                _rearm_deferred_leg(propr, trade_id, entry, asset, direction)
            return

    try:
        result = propr.close_position(asset, ask_qty, "sell" if direction == "long" else "buy")
    except Exception:
        result = None  # Dispatch may have succeeded. Never repeat it on a timeout.

    if isinstance(result, dict) and matches_account(result, entry.get("account_id") or ""):
        # Only a definite venue rejection without a fill can authorize a retry.
        code = result.get("error_code")
        if result.get("error") and isinstance(code, int) and not isinstance(code, bool) and not result.get("filled_size"):
            entry.pop("close_pending")
            if code == _PROPR_CODE_NO_POSITION:
                entry.update(status="closed", venue_position_missing=True, closed_at=now.isoformat(),
                             reason="Venue reported no open position to reduce (13065).")
                _cancel_bracket_legs(propr, asset, entry, trade_id=trade_id)
            else:
                _defer_close(trade_id, entry, f"Venue rejected the close (code {code}).")
                if others:
                    _rearm_deferred_leg(propr, trade_id, entry, asset, direction)
            return
        oid = result.get("order_id") or result.get("exit_order_id")
        if isinstance(oid, (str, int)) and not isinstance(oid, bool) and str(oid).strip():
            if str(result.get("exit_order_id", oid)) == str(oid):
                pending["order_id"] = str(oid)

    fill = confirmed_close_receipt(result, ask_qty, entry.get("account_id"))
    if fill is None:
        entry["reason"] = "Exit unconfirmed: no fill confirmed. Check the order and remaining exposure at Propr."
        if others:
            # The pre-close procedure removed our own stop. A blind replacement
            # after an unknown fill could consume the other leg.
            entry["stop_unarmed"] = True
        _notify_mirror_failure(trade_id, entry, "close")
        return
    _apply_close_fill(propr, trade_id, entry, fill, now)


def _verify_pending_close(propr: Any, trade_id: str, entry: dict, now: datetime) -> None:
    """Recover lost exit receipts from the exact order, never a net position change."""
    pending = entry.get("close_pending")
    if not isinstance(pending, dict) or not pending.get("order_id"):
        return
    readable, order = _read_order_row(propr, str(pending["order_id"]))
    fill = confirmed_close_order(entry, order) if readable and order else None
    if fill is not None:
        _apply_close_fill(propr, trade_id, entry, fill, now)


def _apply_close_fill(propr: Any, trade_id: str, entry: dict, fill: EntryFill, now: datetime) -> None:
    """Book only the measured reduction. A clamped or partial fill leaves a live claim."""
    quantity = _num(entry.get("quantity"))
    if not quantity or fill.quantity > quantity * (1 + 1e-9):
        return
    pending = entry.pop("close_pending")
    asset = propr.normalize_asset(entry["asset"])
    if pending.get("order_id"):
        entry["exit_order_id"] = pending["order_id"]
    tolerance = quantity * _CLOSE_FILL_TOLERANCE_FRAC
    if fill.quantity > 0 and quantity - fill.quantity <= tolerance:
        entry.update(status="closed", reason=None, exit_price=fill.price,
                     closed_quantity=fill.quantity, closed_at=now.isoformat())
        _cancel_bracket_legs(propr, asset, entry, trade_id=trade_id)
        log.info("Propr mirror CLOSE %s %s for trade %s", asset, entry["direction"], trade_id)
        return

    if fill.quantity:
        residual = quantity - fill.quantity
        entry.update(
            quantity=residual, exit_price=fill.price, partial_close_at=now.isoformat(),
            partial_close_filled=float(entry.get("partial_close_filled") or 0.0) + fill.quantity,
        )
        reason = f"partial close ({fill.quantity:.10g}/{quantity:.10g}) — residual {residual:.10g} still open"
    else:
        reason = "Propr confirmed the exit order expired or was rejected without a fill."
    _defer_close(trade_id, entry, reason)
    if pending.get("shared"):
        _rearm_deferred_leg(propr, trade_id, entry, asset, entry["direction"])


# Order-row readers, local to the mirror because forven/exchange/ is
# off-limits without explicit instruction (AGENTS.md "Do NOT"). The key lists
# mirror forven.exchange.propr's private _order_* readers — keep them in sync.
def _order_row_id(order: dict) -> str | None:
    value = order.get("orderId") or order.get("order_id") or order.get("id")
    return str(value) if value is not None else None


def _order_row_status(order: dict) -> str:
    return str(order.get("status") or "").strip().lower()


def _order_row_fill_price(order: dict) -> float | None:
    for key in ("averageFillPrice", "average_fill_price", "avgFillPrice", "fillPrice"):
        value = _num(order.get(key))
        if value and value > 0:
            return float(value)
    return None


_FILL_QUANTITY_KEYS = ("cumulativeQuantity", "cumulative_quantity", "filledQuantity", "executedQuantity")


def _order_row_filled_size(order: dict) -> float | None:
    for key in _FILL_QUANTITY_KEYS:
        value = _num(order.get(key))
        if value is not None:
            return float(value)
    return None


def _order_row_trigger_price(order: dict) -> float | None:
    for key in ("triggerPrice", "trigger_price", "stopPrice", "stop_price", "price"):
        value = _num(order.get(key))
        if value and value > 0:
            return float(value)
    return None


def _read_order_rows(propr) -> dict[str, dict] | None:
    """Order id -> row for the venue's current listing window, or None when the
    listing is unreadable (callers must treat that as unverifiable, never as
    empty)."""
    try:
        rows: dict[str, dict] = {}
        orders = propr.list_orders()
        if not isinstance(orders, list):
            return None
        for order in orders:
            oid = _order_row_id(order)
            if oid:
                if oid in rows and rows[oid] != order:
                    return None
                rows[oid] = order
        return rows
    except Exception:
        log.debug("Propr mirror: order read failed")
        return None


def _read_order_row(propr, order_id: str) -> tuple[bool, dict | None]:
    """Return (readable, exact row) without treating a list window as history."""
    wanted = str(order_id)
    getter = getattr(propr, "get_order", None)
    if callable(getter):
        try:
            order = getter(wanted)
            if order is None:
                return True, None
            if not isinstance(order, dict) or _order_row_id(order) != wanted:
                log.error("Propr mirror: exact order read returned a mismatched row for %s", wanted)
                return False, None
            return True, order
        except Exception:
            log.debug("Propr mirror: exact order read failed for %s", wanted)
            return False, None
    rows = _read_order_rows(propr)
    return rows is not None, rows.get(wanted) if rows is not None else None


def _resize_sibling_bracket(propr, trade_id: str, entry: dict, filled_leg_key: str,
                            orders: dict, remaining: float) -> None:
    """PROPR-LEG-3: after a partial bracket fill shrinks a leg's claim, the
    SURVIVING bracket still rests at the original size — on a netted book its
    trigger would reduce the residual plus a sibling leg's share. Cancel it and
    re-place at the residual: a stop that cannot be re-placed raises the
    critical unprotected notification; a take-profit that cannot is left off
    (the stop is the protection, the TP is opportunistic)."""
    asset = propr.normalize_asset(str(entry.get("asset") or ""))
    direction = str(entry.get("direction") or "").strip().lower()
    sibling_key = (
        "take_profit_order_id" if filled_leg_key == "stop_order_id" else "stop_order_id"
    )
    sibling_oid = entry.get(sibling_key)
    if not sibling_oid:
        # A previous stop resize may already have confirmed cancellation and
        # failed only while placing the replacement. Retry that placement
        # without another cancel/order id.
        if sibling_key == "stop_order_id" and entry.get("bracket_resize_pending"):
            _rearm_deferred_leg(propr, trade_id, entry, asset, direction)
            if entry.get("stop_unarmed"):
                entry["bracket_resize_error"] = (
                    "protective stop replacement is still unavailable after resize"
                )
            else:
                entry.pop("bracket_resize_pending", None)
                entry.pop("bracket_resize_error", None)
                entry["reason"] = "protective stop resize recovered"
        else:
            entry.pop("bracket_resize_pending", None)
        return
    sibling_row = orders.get(str(sibling_oid))
    trigger = _order_row_trigger_price(sibling_row) if sibling_row else None
    cancelled = None
    if not sibling_row or not _bracket_identity_conflicts(entry, sibling_key, sibling_row):
        try:
            cancelled = propr.cancel_order(asset, sibling_oid)
        except Exception:
            pass
    if not isinstance(cancelled, dict) or cancelled.get("error") or cancelled.get("sim") or (
        entry.get("account_id") and not matches_account(cancelled, entry["account_id"])
    ) or (
        str(cancelled.get("order_id", sibling_oid)) != str(sibling_oid)
    ):
        cancelled = {"error": "venue did not confirm the requested cancellation"}
    elif cancelled.get("already_filled_or_cancelled"):
        # A 400 deliberately conflates already-filled with already-cancelled.
        # Re-read once: only an explicit terminal cancellation permits a
        # replacement; filled/partial/absent remains for the attribution pass.
        _, refreshed_row = _read_order_row(propr, str(sibling_oid))
        refreshed_status = _order_row_status(refreshed_row) if refreshed_row else ""
        if (refreshed_status in _CANCELLED
                and not _bracket_identity_conflicts(entry, sibling_key, refreshed_row)
                and not _order_row_filled_size(refreshed_row)):
            sibling_row = refreshed_row
            trigger = _order_row_trigger_price(sibling_row) or trigger
            cancelled = {"cancelled": True, "order_id": str(sibling_oid)}
        else:
            cancelled = {
                "error": (
                    "cancel response was already-filled-or-cancelled but the fresh order "
                    f"state was {refreshed_status or 'absent'}"
                )
            }
    elif cancelled.get("cancelled") is not True:
        cancelled = {"error": "venue did not confirm cancellation"}
    if cancelled.get("error"):
        message = f"could not verify cancellation of sibling bracket {sibling_oid}: {cancelled['error']}"
        entry["bracket_resize_error"] = message
        entry["bracket_resize_pending"] = {
            "filled_leg_key": filled_leg_key,
            "remaining": float(remaining),
        }
        entry["reason"] = message
        log.critical("Propr mirror: %s (trade %s)", message, trade_id)
        _notify_mirror_failure(trade_id, entry, "bracket resize")
        return
    entry.pop("bracket_resize_error", None)
    entry[sibling_key] = None
    entry.pop(f"bracket_partial_accounted_{sibling_key}", None)
    if sibling_key == "stop_order_id":
        if trigger and not _num(entry.get("stop_price")):
            entry["stop_price"] = float(trigger)
        _rearm_deferred_leg(propr, trade_id, entry, asset, direction)
        if entry.get("stop_unarmed"):
            entry["bracket_resize_pending"] = {
                "filled_leg_key": filled_leg_key,
                "remaining": float(remaining),
            }
            entry["bracket_resize_error"] = (
                "protective stop cancellation succeeded but its residual replacement failed"
            )
        else:
            entry.pop("bracket_resize_pending", None)
        return
    entry.pop("bracket_resize_pending", None)
    if trigger and remaining > 0:
        placed = None
        try:
            placed = propr.place_take_profit(asset, direction, float(remaining), float(trigger))
        except Exception as exc:
            placed = {"error": str(exc)}
        if isinstance(placed, dict) and not placed.get("error") and placed.get("take_profit_order_id"):
            entry["take_profit_order_id"] = str(placed["take_profit_order_id"])
            log.warning(
                "Propr mirror: resized the take-profit for trade %s to the residual %.10g",
                trade_id, remaining,
            )
            return
    log.warning(
        "Propr mirror: take-profit for trade %s cancelled after a partial stop fill and "
        "not re-placed (trigger %s) — the stop still protects the residual",
        trade_id, trigger,
    )


def _retire_bracket_filled_legs(propr, state: dict, now: datetime, summary: dict) -> None:
    """PROPR-LEG-2 (Codex P1 on #113): per-LEG stop/take-profit fill attribution.

    Propr nets one position per asset, so when two mirrored legs share the
    SAME side a venue stop fill on leg A leaves the aggregate position
    present — the (asset, side)-keyed venue_missing check can never see it,
    A keeps reporting open, and A's eventual mirror close would reduce what
    is by then B's share of the netted position. The leg's OWN bracket
    orders are its venue identity: a stop/TP order reported ``filled`` means
    the venue consumed exactly this leg's share — retire it as closed at the
    recorded fill price and cancel the surviving sibling leg.

    ``filled`` retires the leg outright; ``partially_filled`` shrinks the
    leg's ledger claim by the newly-filled delta (cumulative-tracked) while
    keeping it open and bracketed, so sibling closes clamp against fresh
    claims. An unreadable order book skips the pass entirely (attribution can
    wait a tick; a wrong retire cannot be waited back)."""
    # close_failed included: an unconfirmed close means the leg's venue share
    # and brackets may still be live — a later bracket fill must still retire
    # it (and drop its claim) exactly like an open leg's.
    open_legs = [
        (tid, e) for tid, e in state.items()
        if isinstance(e, dict) and e.get("status") in _UNRESOLVED_CLAIM_STATUSES
        and (e.get("stop_order_id") or e.get("take_profit_order_id"))
    ]
    if not open_legs:
        return
    orders = _read_order_rows(propr)
    if orders is None:
        log.debug("Propr mirror: order read failed — skipping leg attribution")
        for trade_id, entry in open_legs:
            if entry.get("stop_order_id"):
                _check_protection(trade_id, entry, None)
        return
    for trade_id, entry in open_legs:
        checked_stop_id = entry.get("stop_order_id")
        # The venue list is only a recent window. Query older orders by id,
        # particularly when a protection order previously needed review.
        for leg_key in _BRACKET_KEYS:
            oid = entry.get(leg_key)
            if (oid and str(oid) not in orders and (entry.get("account_id") or entry.get("bracket_review"))
                    and callable(getattr(propr, "get_order", None))):
                _, exact = _read_order_row(propr, str(oid))
                if exact:
                    orders[str(oid)] = exact
        conflicts = [
            key for key in _BRACKET_KEYS if entry.get(key) and (
                (_bracket_identity_conflicts(entry, key, orders[str(entry[key])]))
                if str(entry[key]) in orders else key in (entry.get("bracket_review") or [])
            )
        ]
        if conflicts:
            entry["bracket_review"] = conflicts
            entry["reason"] = "Conflicting protective order details. Check the orders at Propr."
            continue
        if entry.pop("bracket_review", None):
            entry["reason"] = None
        resize_pending = entry.get("bracket_resize_pending")
        if isinstance(resize_pending, dict):
            filled_leg_key = str(resize_pending.get("filled_leg_key") or "")
            if filled_leg_key in ("stop_order_id", "take_profit_order_id"):
                _resize_sibling_bracket(
                    propr,
                    trade_id,
                    entry,
                    filled_leg_key,
                    orders,
                    float(_num(entry.get("quantity")) or 0.0),
                )
        for leg_key, label in (("stop_order_id", "stop"), ("take_profit_order_id", "take-profit")):
            oid = entry.get(leg_key)
            order = orders.get(str(oid)) if oid else None
            if order is None:
                continue
            status = _order_row_status(order)
            if status == "partially_filled" or status in _CANCELLED:
                # Book the partially-filled bracket against THIS leg's claim so
                # sibling closes clamp against fresh numbers (Codex P1 on #116).
                # Cumulative-tracked PER BRACKET (stop and TP can both partially
                # fill): the venue reports total filled, we shrink by the
                # newly-filled delta only.
                filled_so_far = float(_order_row_filled_size(order) or 0.0)
                accounted_key = f"bracket_partial_accounted_{leg_key}"
                accounted = float(_num(entry.get(accounted_key)) or 0.0)
                delta = filled_so_far - accounted
                if delta > 1e-12:
                    remaining = max(0.0, float(_num(entry.get("quantity")) or 0.0) - delta)
                    entry[accounted_key] = filled_so_far
                    if remaining <= 1e-12:
                        # The bracket consumed the whole claim piecemeal. Retire
                        # NOW, with the sibling bracket cancelled — a qty-0 leg
                        # left "open" would be closed by the zero-quantity close
                        # branch, stranding a live reduce-only sibling on the
                        # venue that can fire into another leg's share.
                        entry.update({
                            "status": "closed",
                            "reason": (
                                f"{label} order {oid} filled the leg's whole claim in "
                                "partial fills — retired venue-side"
                            ),
                            "exit_price": _order_row_fill_price(order),
                            "closed_quantity": filled_so_far,
                            "closed_at": now.isoformat(),
                            "bracket_filled": label,
                        })
                        summary["bracket_filled"] = summary.get("bracket_filled", 0) + 1
                        log.warning(
                            "Propr mirror: %s for trade %s consumed the whole claim in "
                            "partial fills — retiring the leg and cancelling its sibling",
                            label, trade_id,
                        )
                        _cancel_bracket_legs(
                            propr, propr.normalize_asset(str(entry.get("asset") or "")), entry,
                            trade_id=trade_id, skip_leg_keys={leg_key},
                        )
                        break
                    entry["quantity"] = round(remaining, 10)
                    entry["reason"] = (
                        f"{label} order {oid} partially filled venue-side "
                        f"({filled_so_far:.10g} total) — leg claim reduced to "
                        f"{remaining:.10g}"
                    )
                    log.warning(
                        "Propr mirror: %s for trade %s partially filled venue-side "
                        "(%.10g total) — shrinking the leg's claim to %.10g",
                        label, trade_id, filled_so_far, remaining,
                    )
                    # PROPR-LEG-3: the surviving bracket still rests at the
                    # ORIGINAL size — resize it to the residual so its trigger
                    # cannot reduce a sibling's share of the netted position.
                    _resize_sibling_bracket(propr, trade_id, entry, leg_key, orders, remaining)
                continue
            if status != "filled":
                continue
            entry.update({
                "status": "closed",
                "reason": (
                    f"{label} order {oid} filled venue-side — the venue consumed this "
                    "leg's share of the netted position"
                ),
                "exit_price": _order_row_fill_price(order),
                "closed_quantity": _order_row_filled_size(order) or entry.get("quantity"),
                "closed_at": now.isoformat(),
                "bracket_filled": label,
            })
            summary["bracket_filled"] = summary.get("bracket_filled", 0) + 1
            log.warning(
                "Propr mirror: %s for trade %s filled venue-side — retiring the leg "
                "and cancelling its sibling bracket order", label, trade_id,
            )
            _cancel_bracket_legs(
                propr, propr.normalize_asset(str(entry.get("asset") or "")), entry,
                trade_id=trade_id, skip_leg_keys={leg_key},
            )
            break
        if entry.get("status") in _UNRESOLVED_CLAIM_STATUSES and entry.get("stop_order_id"):
            stop = orders.get(str(entry["stop_order_id"]))
            if not stop and entry.get("account_id") and str(entry["stop_order_id"]) != str(checked_stop_id):
                # A partial TP fill can replace the stop after the list read.
                _, stop = _read_order_row(propr, str(entry["stop_order_id"]))
            if stop or entry.get("account_id"):
                _check_protection(trade_id, entry, stop)


def _retire_venue_missing_legs(propr, state: dict, venue_keys: set, now: datetime, summary: dict) -> None:
    """PROPR-LEDGER-2: retire tracked-open legs whose venue position is GONE.

    The reverse of the unmanaged report. Propr nets one position per asset, so
    a leg this mirror tracks as open can be consumed venue-side (its stop
    fills, or an opposite-side fill nets it away — observed 2026-07-31, where
    a netted-away leg kept reporting "open" for days). Leaving it "open" keeps
    phantom exposure on the page and burns MAX_CLOSE_ATTEMPTS rejected closes
    when the source finally exits. A leg absent for _VENUE_MISSING_TICKS
    consecutive successful reads is retired as ``venue_missing`` and notified
    once; the hysteresis exists so one partial positions response cannot
    retire a real leg, and a wrongly retired leg still surfaces through the
    unmanaged report, so either failure mode stays visible."""
    for trade_id, entry in state.items():
        # close_failed included so an unresolved close's claim can be proven
        # flat by venue state and released (it counts in the close clamp's
        # sibling claims until then).
        if not isinstance(entry, dict) or entry.get("status") not in _UNRESOLVED_CLAIM_STATUSES:
            continue
        key = _position_key(propr, entry.get("asset"), entry.get("direction"))
        if not key[0] or key in venue_keys:
            entry.pop("venue_missing_ticks", None)
            continue
        misses = int(entry.get("venue_missing_ticks") or 0) + 1
        entry["venue_missing_ticks"] = misses
        if misses < _VENUE_MISSING_TICKS:
            continue
        entry.update({
            "status": "venue_missing",
            "reason": (
                f"no {key[1]} {key[0]} position on the venue for {misses} consecutive "
                "reads — the leg was closed venue-side (stop fill or netted away); "
                "nothing is left for this mirror to manage"
            ),
            "recorded_at": now.isoformat(),
        })
        summary["venue_missing"] = summary.get("venue_missing", 0) + 1
        log.warning(
            "Propr mirror: tracked leg for trade %s (%s %s) has no venue position — "
            "retiring it as venue_missing", trade_id, key[0], key[1],
        )
        _cancel_bracket_legs(propr, key[0], entry, trade_id=trade_id)
        try:
            from forven.notifications import emit_notification
            emit_notification(
                "propr_mirror_venue_missing",
                severity="warning",
                source="propr_mirror",
                title=f"Propr mirrored leg vanished venue-side ({key[0]})",
                summary=(
                    f"{entry.get('strategy')} {key[0]} {key[1]} (trade {trade_id}): the venue "
                    "no longer holds this position — retired from the mirror ledger as "
                    "venue_missing (stop fill or netted away)."
                ),
                body=str(entry.get("reason") or ""),
                dedupe_key=f"propr_mirror_venue_missing:{trade_id}",
            )
        except Exception as exc:
            log.debug("Could not emit propr mirror venue-missing notification: %s", exc)


def _reconcile_unmanaged_positions(
    propr: Any, state: dict, now: datetime, summary: dict, *, account: str | None = None,
) -> None:
    """PROPR-LEDGER-1: report venue positions this mirror is not tracking.

    KV state is the ONLY record of a mirrored position — a dropped write, a
    wiped key or a crash between the fill and the save leaves a REAL leveraged
    position on the challenge account that nothing here will ever close. Read
    the venue every tick and flag any (asset, side) with no open state entry.

    Deliberately REPORT-only: the challenge account is the operator's, and a
    reduce-only close fired at an unrecognized position would be this module
    placing a real order it never sized against a position it does not
    understand (a hand-placed hedge, a leftover from a previous roster). The
    orphan is surfaced in kv ``forven:propr-mirror:unmanaged`` and notified
    once, so the operator can adopt or flatten it deliberately. A read failure
    is never fatal — the mirror keeps working.

    The same read feeds the reverse check, PROPR-LEDGER-2 (see
    ``_retire_venue_missing_legs``): tracked legs with no venue position left
    are retired instead of tracked forever."""
    accounts = {str(e["account_id"]) for e in state.values() if e.get("account_id")
                and e.get("status") in _UNRESOLVED_CLAIM_STATUSES}
    try:
        positions = _positions(propr, account or next(iter(accounts), None))
    except Exception:
        summary.setdefault("halted", []).append("Cannot verify open positions. Check account access and retry.")
        log.debug("Propr mirror: venue position read failed")
        return

    venue_keys = _venue_position_keys(propr, positions)
    _retire_venue_missing_legs(propr, state, venue_keys, now, summary)

    tracked: set[tuple[str, str]] = set()
    for entry in state.values():
        if entry.get("status") not in _UNRESOLVED_CLAIM_STATUSES:
            continue
        key = _position_key(propr, entry.get("asset"), entry.get("direction"))
        if key[0]:
            tracked.add(key)

    unmanaged: dict = {}
    for pos in positions:
        if not isinstance(pos, dict):
            continue
        asset = propr.normalize_asset(str(pos.get("asset") or pos.get("coin") or pos.get("base") or ""))
        side = propr.position_side(pos)
        if not asset or (asset, side) in tracked:
            continue
        unmanaged[f"{asset}:{side}"] = {
            "asset": asset,
            "direction": side,
            "quantity": pos.get("quantity") or pos.get("size") or pos.get("szi"),
            "account_id": pos.get("accountId") or pos.get("account_id") or account or next(iter(accounts), None),
            "position_id": pos.get("positionId") or pos.get("id"),
            "seen_at": now.isoformat(),
        }

    try:
        kv_set(UNMANAGED_STATE_KEY, unmanaged)
    except Exception as exc:
        log.debug("Propr mirror: could not persist the unmanaged-position report: %s", exc)
    if not unmanaged:
        return
    summary["unmanaged"] = sorted(unmanaged)
    log.warning(
        "Propr mirror: %d venue position(s) not tracked by mirror state (%s) — this "
        "mirror will never close them; adopt or flatten them on the venue",
        len(unmanaged), ", ".join(sorted(unmanaged)),
    )
    try:
        from forven.notifications import emit_notification
        emit_notification(
            "propr_mirror_unmanaged_position",
            severity="warning",
            source="propr_mirror",
            title="Propr position not tracked by the mirror",
            summary=(
                f"{', '.join(sorted(unmanaged))} open on the challenge account with no "
                "mirror state entry — the mirror will not close it."
            ),
            body=json.dumps(unmanaged, default=str),
            dedupe_key=f"propr_mirror_unmanaged:{','.join(sorted(unmanaged))}",
        )
    except Exception as exc:
        log.debug("Could not emit propr mirror unmanaged notification: %s", exc)


def _mark_deferred(state: dict, rows: list[dict], why: str) -> None:
    """Record that a halt is holding these entries back (status stays
    pending, so they mirror normally if the halt clears in time)."""
    for row in rows:
        entry = state.setdefault(str(row["id"]), {"status": "pending", "attempts": 0})
        if entry.get("status") not in ("pending", "error"):
            continue
        entry.update({
            "status": "pending",
            "reason": f"deferred: {why}",
            "asset": row.get("asset"),
            "strategy": str(row.get("strategy_id") or row.get("strategy") or ""),
            "direction": str(row.get("direction") or ""),
        })


def mirror_tick() -> dict:
    """A scheduler pass must never overlap a manual pass or another worker."""
    if not propr_enabled():
        return {"skipped": "propr disabled"}
    lock = mirror_lock()
    try:
        lock.acquire()
    except Timeout:
        return {"skipped": "mirror tick already running"}
    except OSError:
        return {"errors": 1, "error": "Cannot lock the mirror ledger. Check storage permissions and retry."}
    try:
        return run_locked()
    finally:
        lock.release()


def run_locked(*, exits_only: bool = False) -> dict:
    """Caller holds the profile lock, including during any manual review checks."""
    try:
        result = _mirror_tick_locked(exits_only=exits_only)
    except Exception as exc:
        log.error("Propr mirror stopped during reconciliation (%s). Check the ledger.", type(exc).__name__)
        result = {"errors": 1, "error": "Could not verify mirror state. Review orders and local storage before retrying."}
    if result.get("skipped") != "mirror disabled":
        try:
            kv_set(LAST_RUN_KEY, run_report(result, exits_only=exits_only))
        except Exception:
            log.warning("Could not record the last Propr run.")
    return result


def _mirror_tick_locked(*, exits_only: bool = False) -> dict:
    settings = _settings_for_edit()
    if not mirror_enabled(settings) and not exits_only:
        return {"skipped": "mirror disabled"}
    try:
        state = get_state()
        binding = mirror_binding()
    except LedgerError as exc:
        return {"errors": 1, "error": str(exc)}
    roster = {} if exits_only else mirror_roster(settings)
    evidence_failed = False
    if not exits_only and roster_mode(settings) == "track_record":
        try:
            roster = _sync_track_record_roster(settings, datetime.now(timezone.utc))
        except Exception:
            # Failure to verify roster eligibility must not strand existing
            # legs or grant new entries based on the previous verdict.
            log.warning("Cannot refresh Propr evidence. Holding new entries until the next roster check.")
            roster = {}
            evidence_failed = True
    outstanding = [leg for leg in state.values() if _needs_management(leg)]
    review_required = kv_get(ACCOUNT_REVIEW_KEY, False)
    if review_required and (not exits_only or any(not leg.get("account_id") for leg in outstanding)):
        return {"errors": 1, "error": "Review the mirror account after the Propr key change."}
    if not mirror_enabled(settings) and not outstanding:
        return {"skipped": "mirror disabled"}
    if not roster and not evidence_failed and not exits_only and not outstanding:
        # Nothing to open and nothing to unwind. With mirrored legs still
        # open the tick must run on: an emptied roster (operator edit or a
        # track-record bench) must never strand a leg without its close pass.
        return {"skipped": "empty roster"}
    from forven.sim.clock import is_sim_active
    if is_sim_active():
        return {"skipped": "sim active"}

    from forven.exchange import propr
    from forven.portfolio.ownership import incumbent_hold

    if incumbent_hold():
        return {"errors": 1, "error": "Propr order access is unavailable in the current allocation mode."}

    now = datetime.now(timezone.utc)
    summary = {"opened": 0, "closed": 0, "errors": 0, "skipped": 0}
    if evidence_failed:
        summary.update(errors=1, halted=["Cannot verify the track-record roster. New entries are paused."])
    roster_ids = set(roster)
    account_id, attempt_id = None, None
    configured = bool(propr.get_api_key())
    if binding and not configured:
        return {**summary, "errors": 1, "error": "Reconnect the Propr key to manage the mirror account."}
    if configured or any(e.get("account_id") or e.get("attempt_id") for e in outstanding):
        try:
            # The adapter's in-memory cache can predate a key rotation in
            # another worker. Refresh before any reads, cancellations or exits.
            if configured:
                account_id, attempt_id = propr.resolve_account(force_refresh=True)
            else:
                account_id, attempt_id = propr.resolve_account()
        except Exception:
            return {**summary, "errors": 1, "error": "Cannot verify the Propr account. Check the connection."}
        if (not account_id or (binding and binding["scope"] != challenge_key("mirror", account_id, attempt_id))
                or any(_wrong_challenge(leg, account_id, attempt_id) for leg in outstanding)):
            return {**summary, "errors": 1, "halted": [
                "The Propr account changed. Reconnect the original account and verify its positions and orders."
            ]}
        if not binding and configured and not review_required:
            # Upgrade a previously enabled mirror without allowing future key
            # changes or a newly purchased challenge to redirect the roster.
            _bind_mirror(account_id, attempt_id)
            binding = mirror_binding()
    rechecked: set[str] = set()
    for trade_id, entry in state.items():
        if entry.get("close_pending") and entry.get("status") in _UNRESOLVED_CLAIM_STATUSES:
            rechecked.add(trade_id)
            _verify_pending_close(propr, trade_id, entry, now)
            summary["closed" if entry.get("status") == "closed" else "errors"] += 1
            _save_state(state)
            continue
        if entry.get("status") != "entry_unconfirmed":
            continue
        _confirm_mirror_entry(propr, trade_id, entry, now, state)
        if entry["status"] == "entry_unconfirmed":
            summary["errors"] += 1
            summary["halted"] = [_ENTRY_REVIEW]
        elif entry["status"] == "open":
            summary["opened"] += 1
        _save_state(state)

    # --- venue reconcile: state is bookkeeping, the venue is the truth -------
    # Retry only failures carried over from the previous tick. Reconciliation
    # can retire additional legs whose first cancel must not be retried here.
    pending = {
        tid: entry for tid, entry in state.items()
        if isinstance(entry, dict) and entry.get("bracket_cancel_pending")
    }
    _reconcile_unmanaged_positions(propr, state, now, summary, account=account_id)
    _retry_pending_bracket_cancellations(propr, pending, summary)
    # PROPR-LEG-2: attribute venue-side stop/TP fills to their exact leg BEFORE
    # the close pass, so a consumed leg is retired instead of closing into a
    # same-side sibling's share of the netted position.
    _retire_bracket_filled_legs(propr, state, now, summary)

    # --- close pass first: reducing risk always outranks adding it ----------
    for trade_id, entry in list(state.items()):
        if (entry.get("status") != "open" or trade_id in rechecked
                or entry.get("close_pending") or entry.get("bracket_review")):
            continue
        source_status = _trade_status(trade_id)
        if source_status == "OPEN" and not (entry.get("stop_unarmed") and not entry.get("bracket_resize_pending")):
            continue
        try:
            _mirror_close(propr, trade_id, entry, now, state)
            summary["closed" if entry.get("status") == "closed" else "errors"] += 1
        except Exception:
            summary["errors"] += 1
            entry["reason"] = "Could not verify the exit. Check exposure and protective orders at Propr."
            log.warning("Propr mirror could not verify the exit for %s", trade_id)
        _save_state(state)

    unresolved_cancels = sum(bool(e.get("bracket_cancel_pending")) for e in state.values())
    if unresolved_cancels:
        summary["bracket_cancel_pending"] = unresolved_cancels
    if any(e.get("status") in _UNRESOLVED_CLAIM_STATUSES and (
        e.get("close_pending") or e.get("stop_unarmed") or e.get("bracket_review") or e.get("protection_warning")
        or e.get("bracket_resize_pending") or e.get("bracket_cancel_unverified")
    ) for e in state.values()):
        summary.setdefault("halted", []).append(
            "An exit or protective stop is unconfirmed. Check the original Propr account before opening new positions."
        )

    # --- account read + PROPR-3 halt evaluation ------------------------------
    # Every active tick (not just when there's something to open) so the
    # day-start equity anchor is captured early and the page's halt readout
    # stays current.
    equity = None
    attempt_payload: dict = {}
    try:
        account = propr.get_account_value() or {}
        equity = _num(account.get("accountValue"))
        attempt_payload = account.get("attempt") if isinstance(account.get("attempt"), dict) else {}
    except Exception:
        log.debug("Propr mirror: account read failed")
    if binding:
        if not matches_attempt(attempt_payload, account_id, attempt_id):
            _save_state(state)
            return {**summary, "errors": summary["errors"] + 1,
                    "error": "Challenge details do not match the current Propr account."}
        attempt_payload = {**attempt_payload, "accountId": account_id, "attemptId": attempt_id}
        if propr._attempt_status(attempt_payload) not in propr._ACTIVE_ATTEMPT_STATUSES:
            summary.setdefault("halted", []).append("Cannot verify an active Propr challenge.")
        kind = attempt_payload.get("account")
        if not exits_only and not propr.allow_live() and (
            not isinstance(kind, dict) or str(kind.get("type") or "").strip().lower() != "paper"
        ):
            summary.setdefault("halted", []).append(
                "New entries require a verified paper account or explicit live trading permission."
            )
        if not equity:
            summary.setdefault("halted", []).append("Challenge equity is unavailable.")
            summary["errors"] += 1
    halt = _evaluate_halt(attempt_payload, equity, now) if equity else None
    if exits_only:
        _save_state(state)
        return summary

    # --- open pass -----------------------------------------------------------
    try:
        open_rows = _roster_trades(roster_ids)
    except Exception:
        _save_state(state)
        return {**summary, "errors": summary["errors"] + 1, "error": "Could not read the source trades."}

    # RETRY-1: the signal snapshot is only needed when some entry is (or was)
    # in the signal-gated retry path — don't read it on every quiet tick.
    _retry_candidates = any(
        isinstance(e, dict) and (e.get("status") == "failed" or e.get("retry_signal_gated"))
        for e in state.values()
    )
    signal_snapshot = _entry_signal_snapshot(now) if _retry_candidates else None

    to_open = []
    for row in open_rows:
        trade_id = str(row["id"])
        existing = state.get(trade_id)
        signal_gated = bool(existing and existing.get("retry_signal_gated"))
        if existing and existing.get("status") not in ("pending", "error"):
            if existing.get("status") != "failed":
                continue
            # RETRY-1 re-arm: the open failed terminally, but the source trade
            # is still OPEN and the strategy is still emitting this entry —
            # it is still asking for this exact trade, so retry a full round.
            rearmed_at = _parse_when(existing.get("retry_rearmed_at"))
            if rearmed_at and (now - rearmed_at) < timedelta(
                minutes=RETRY_REARM_COOLDOWN_MINUTES
            ):
                continue
            if not _entry_signal_active(row, signal_snapshot):
                continue
            existing.update({
                "status": "pending",
                "attempts": 0,
                "retry_signal_gated": True,
                "retry_rearmed_at": now.isoformat(),
                "reason": "re-armed after terminal failure: entry signal still active",
            })
            summary["rearmed"] = summary.get("rearmed", 0) + 1
            signal_gated = True
        elif signal_gated and not _entry_signal_active(row, signal_snapshot):
            # Mid-round: the signal that justified the late retry is gone —
            # entering NOW would be a trade the strategy is no longer asking
            # for. Stop chasing.
            existing.update({
                "status": "failed",
                "reason": "retry abandoned: entry signal no longer active",
            })
            continue
        sid = _trade_roster_key(row, roster_ids)
        added_at = _parse_when(roster.get(sid or ""))
        opened_at = _parse_when(row.get("opened_at"))
        if added_at and opened_at and opened_at < added_at:
            state[trade_id] = {"status": "skipped", "reason": "opened before strategy joined the roster",
                               "asset": row.get("asset"), "strategy": sid}
            summary["skipped"] += 1
            continue
        # A signal-gated retry is exempt from the freshness window: the ACTIVE
        # entry signal (checked above, every tick) is the stronger form of the
        # same "is this still the trade the strategy took?" question.
        if not signal_gated and opened_at and (now - opened_at) > timedelta(minutes=OPEN_FRESHNESS_MINUTES):
            # PROPR-SCORE-1: keep WHY it sat out its window. A bare "too old"
            # hid a month of netting/halt deferrals behind one generic reason.
            prior = str((existing or {}).get("reason") or "")
            reason = "entry older than the freshness window"
            if prior.startswith("deferred: "):
                reason += f" (held by {prior[len('deferred: '):]})"
            state[trade_id] = {"status": "skipped", "reason": reason,
                               "asset": row.get("asset"), "strategy": sid}
            summary["skipped"] += 1
            continue
        to_open.append(row)

    # PROPR-GLOBAL-HALT-1: the operator's single "stop everything" control has to
    # mean everything. The kill-switch / daily-loss halt / operator STOP used to
    # be invisible here, so the mirror kept placing venue orders every 60s
    # through a system-wide halt. OPEN pass only — the close pass above runs
    # unconditionally (reducing risk is never halted). Trades are not stamped in state,
    # same rationale as the PROPR-3 halt below.
    _global_ok, _global_why = (True, "OK")
    if to_open:
        from forven.exchange.risk import is_trading_allowed
        _global_ok, _global_why = is_trading_allowed()

    if to_open and summary.get("halted"):
        _mark_deferred(state, to_open, summary["halted"][0])
    elif to_open and paper_test_blocks_orders(settings):
        summary["halted"] = ["paper test mode is active or invalid"]
        _mark_deferred(state, to_open, summary["halted"][0])
    elif to_open and not _global_ok:
        summary["halted"] = [f"trading halted: {_global_why}"]
        _mark_deferred(state, to_open, f"trading halted: {_global_why}")
    elif to_open and halt and halt.get("halted"):
        # PROPR-3: opens blocked near the challenge limits. Trades are only
        # marked pending (with the reason) — if the halt clears inside their
        # freshness window they mirror normally; past it they expire to a
        # stale-skip that names the halt, which is correct (a delayed entry is
        # a different trade than the strategy took).
        summary["halted"] = halt.get("reasons")
        _mark_deferred(
            state, to_open,
            "challenge halt: " + "; ".join(str(r) for r in (halt.get("reasons") or [])),
        )
    elif to_open:
        if not equity:
            for row in to_open:
                entry = state.setdefault(str(row["id"]), {"attempts": 0})
                entry.update({"status": "error", "reason": "challenge equity unavailable — fail closed"})
            summary["errors"] += len(to_open)
        else:
            # Remaining daily risk room = the halt line, minus realized daily
            # loss, minus loss-at-stop of every mirrored position still open —
            # so concurrent stop-outs can't stack past the venue's daily cap.
            risk_budget = None
            if halt is not None:
                open_risk = sum(
                    _num(e.get("risk_usd")) or 0.0
                    for e in state.values()
                    if e.get("status") in _UNRESOLVED_CLAIM_STATUSES
                )
                daily_room = max(
                    0.0,
                    float(halt["daily_halt_at_usd"]) - float(halt["daily_loss"]) - open_risk,
                )
                risk_budget = {"remaining": daily_room, "limit": "daily"}
                # PROPR-RECOVER-1: open stops must also all fit above the
                # drawdown hard floor, so a recovery-mode cluster of stop-outs
                # can never carry the account into the venue's fail line.
                dd_room = halt.get("drawdown_room_usd")
                if isinstance(dd_room, (int, float)):  # 0.0 is a real (empty) room
                    dd_left = max(0.0, dd_room - open_risk)
                    if dd_left < daily_room:
                        risk_budget = {"remaining": dd_left, "limit": "drawdown-floor"}
                if halt.get("recovery_mode"):
                    risk_budget["risk_scale"] = RECOVERY_RISK_SCALE
                    summary["recovery_mode"] = True
            for row in to_open[:MAX_OPENS_PER_TICK]:
                try:
                    _mirror_open(propr, row, state, equity, now, risk_budget=risk_budget)
                    status = state.get(str(row["id"]), {}).get("status")
                    if status == "open":
                        summary["opened"] += 1
                    elif status == "skipped":
                        summary["skipped"] += 1
                    elif status == "pending":
                        summary["deferred"] = summary.get("deferred", 0) + 1
                    else:
                        summary["errors"] += 1
                except Exception as exc:
                    summary["errors"] += 1
                    log.warning("Propr mirror could not verify entry for %s (%s)", row["id"], type(exc).__name__)
                latest = state.get(str(row["id"]), {})
                if latest.get("status") == "entry_unconfirmed" or (
                    latest.get("status") in _UNRESOLVED_CLAIM_STATUSES
                    and (latest.get("stop_unarmed") or latest.get("close_pending") or latest.get("protection_warning"))
                ):
                    message = (_ENTRY_REVIEW if latest.get("status") == "entry_unconfirmed" else
                               "Protective stop or exit unconfirmed. Check open exposure at Propr.")
                    summary["halted"] = [message]
                    _mark_deferred(state, to_open, message)
                    break

    if to_open:
        summary["deferred"] = sum(
            state.get(str(row["id"]), {}).get("status") == "pending" for row in to_open
        )

    # --- settle deferrals whose source trade is already gone ---------------
    # A pending entry is only ever re-examined while its source row is OPEN;
    # once the source closes it would sit "pending" forever and never age out.
    for trade_id, entry in state.items():
        if isinstance(entry, dict) and entry.get("status") == "pending":
            if _trade_status(str(trade_id)) not in (None, "OPEN"):
                prior = str(entry.get("reason") or "")
                reason = "source trade closed before the mirror could open"
                if prior.startswith("deferred: "):
                    reason += f" (held by {prior[len('deferred: '):]})"
                entry.update({"status": "skipped", "reason": reason})

    # --- prune aged terminal entries ----------------------------------------
    cutoff = now - timedelta(days=_STATE_RETENTION_DAYS)
    for trade_id, entry in list(state.items()):
        if (
            entry.get("status") in ("closed", "skipped", "failed", "venue_missing")
            and not entry.get("bracket_cancel_pending")
        ):
            # Terminal records without their own timestamp (skips/failures) are
            # stamped now so they show on the page for the retention window
            # instead of being pruned in the same tick that wrote them.
            entry.setdefault("recorded_at", now.isoformat())
            stamp = _parse_when(
                entry.get("closed_at") or entry.get("recorded_at") or entry.get("opened_at")
            )
            if stamp is None or stamp < cutoff:
                state.pop(trade_id, None)

    _save_state(state)
    return summary
