"""Tunable paper-to-live policy, evidence audit, first-live verification & R-metrics.

Implements Revision 8 Sections 5, 8, 8a, 8b, and 9 cleanly alongside
``forven.shared_pool`` and ``forven.probation``:
  - Pace-tiered tunable paper requirements (Fast / Regular / Slow) with presets,
    repeated-review windows (n, 2n, 4n), dry-run impact preview, and versioned
    rollback history.
  - Read-only paper evidence audit partitioning paper strategies into
    paper_only_reference, engine_mismatch, stale_validation, and current_ready.
  - Single-trade (configurable 1-5) first-live execution verification for newly
    promoted strategies, smallest-fitting 25/50/75% trial tier selector, and
    bound expiring "Choose normal size" exceptions — while keeping already-live
    grandfathered strategies at 100% normal shared-pool size.
  - R-multiple cycle metrics and configurable loss/cost-overrun holds.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Mapping, Sequence

from forven import shared_pool
from forven.db import get_db, kv_get, kv_set
from forven.portfolio.sizing import decimal, positive

POLICY_KV_KEY = "forven:paper_policy"
POLICY_HISTORY_KV_KEY = "forven:paper_policy:history"
TRIALS_KV_KEY = "forven:first_live_trials"
EXCEPTIONS_KV_KEY = "forven:normal_size_exceptions"
_MAX_HISTORY = 50

PAPER_POLICY_PRESETS: dict[str, dict[str, Any]] = {
    "balanced": {
        "preset": "balanced",
        "fast_pace_per_month": 12.0,
        "fast_trades": 5,
        "fast_days": 3,
        "regular_pace_per_month": 3.0,
        "regular_trades": 3,
        "regular_days": 7,
        "slow_trades": 1,
        "slow_days": 14,
        "first_live_cycles": 1,
        "trial_tiers_pct": [25.0, 50.0, 75.0],
        "r_loss_holds_enabled": False,
        "max_cumulative_r_loss": -5.0,
        "max_peak_drawdown_r": 10.0,
        "max_cost_overrun_streak": 3,
        "adverse_stop_slip_pct": 10.0,
        "enforce_adverse_stop_stress": True,
    },
    "faster": {
        "preset": "faster",
        "fast_pace_per_month": 12.0,
        "fast_trades": 3,
        "fast_days": 2,
        "regular_pace_per_month": 3.0,
        "regular_trades": 2,
        "regular_days": 5,
        "slow_trades": 1,
        "slow_days": 7,
        "first_live_cycles": 1,
        "trial_tiers_pct": [25.0, 50.0, 75.0],
        "r_loss_holds_enabled": False,
        "max_cumulative_r_loss": -5.0,
        "max_peak_drawdown_r": 10.0,
        "max_cost_overrun_streak": 3,
        "adverse_stop_slip_pct": 10.0,
        "enforce_adverse_stop_stress": True,
    },
    "stricter": {
        "preset": "stricter",
        "fast_pace_per_month": 12.0,
        "fast_trades": 8,
        "fast_days": 7,
        "regular_pace_per_month": 3.0,
        "regular_trades": 5,
        "regular_days": 14,
        "slow_trades": 2,
        "slow_days": 21,
        "first_live_cycles": 2,
        "trial_tiers_pct": [25.0, 50.0, 75.0],
        "r_loss_holds_enabled": True,
        "max_cumulative_r_loss": -5.0,
        "max_peak_drawdown_r": 10.0,
        "max_cost_overrun_streak": 3,
        "adverse_stop_slip_pct": 10.0,
        "enforce_adverse_stop_stress": True,
    },
    "legacy": {
        "preset": "legacy",
        "fast_pace_per_month": 12.0,
        "fast_trades": 5,
        "fast_days": 0,
        "regular_pace_per_month": 3.0,
        "regular_trades": 5,
        "regular_days": 0,
        "slow_trades": 2,
        "slow_days": 21,
        "first_live_cycles": 1,
        "trial_tiers_pct": [25.0, 50.0, 75.0],
        "r_loss_holds_enabled": False,
        "max_cumulative_r_loss": -5.0,
        "max_peak_drawdown_r": 10.0,
        "max_cost_overrun_streak": 3,
        "adverse_stop_slip_pct": 10.0,
        "enforce_adverse_stop_stress": True,
    },
}

DEFAULT_POLICY: dict[str, Any] = dict(PAPER_POLICY_PRESETS["balanced"])

_NUM_BOUNDS: dict[str, tuple[float, float, type]] = {
    "fast_pace_per_month": (1.0, 500.0, float),
    "fast_trades": (1, 100, int),
    "fast_days": (0, 365, int),
    "regular_pace_per_month": (0.1, 200.0, float),
    "regular_trades": (1, 100, int),
    "regular_days": (0, 365, int),
    "slow_trades": (1, 100, int),
    "slow_days": (0, 365, int),
    "first_live_cycles": (1, 5, int),
    "max_cumulative_r_loss": (-100.0, -0.5, float),
    "max_peak_drawdown_r": (1.0, 100.0, float),
    "max_cost_overrun_streak": (1, 20, int),
    "adverse_stop_slip_pct": (0.0, 50.0, float),
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None = None) -> str:
    return (dt or _now()).isoformat()


def _parse_ts(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def normalize_policy(raw: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Validate and bound a paper-to-live policy dict."""
    src = dict(raw) if isinstance(raw, Mapping) else {}
    preset_name = str(src.get("preset") or "").strip().lower()
    base = dict(PAPER_POLICY_PRESETS.get(preset_name, DEFAULT_POLICY))
    out = dict(base)
    for key, (low, high, cast) in _NUM_BOUNDS.items():
        if key in src and src[key] is not None and not isinstance(src[key], bool):
            try:
                val = cast(src[key])
                if isinstance(val, float) and not math.isfinite(val):
                    continue
                out[key] = max(low, min(high, val))
            except (TypeError, ValueError):
                pass
    # Keep fast pace strictly above regular pace.
    if out["fast_pace_per_month"] <= out["regular_pace_per_month"]:
        out["fast_pace_per_month"] = round(out["regular_pace_per_month"] + 1.0, 2)
    for bkey in ("r_loss_holds_enabled", "enforce_adverse_stop_stress"):
        if bkey in src and isinstance(src[bkey], bool):
            out[bkey] = src[bkey]
    raw_tiers = src.get("trial_tiers_pct")
    if isinstance(raw_tiers, Sequence) and not isinstance(raw_tiers, (str, bytes)):
        cleaned = sorted(
            {
                round(float(t), 2)
                for t in raw_tiers
                if isinstance(t, (int, float))
                and not isinstance(t, bool)
                and 0 < t < 100 and 0 < round(float(t), 2) < 100
            }
        )
        if cleaned:
            out["trial_tiers_pct"] = cleaned
    out["enforce_adverse_stop_stress"] = True
    out["adverse_stop_slip_pct"] = max(10.0, float(out.get("adverse_stop_slip_pct",10)))
    # Detect whether settings still match a named preset or are custom.
    matched_preset = "custom"
    for name, preset in PAPER_POLICY_PRESETS.items():
        if all(out.get(k) == v for k, v in preset.items() if k != "preset"):
            matched_preset = name
            break
    out["preset"] = matched_preset
    out["version_id"] = policy_digest(out)
    return out


def policy_digest(policy: Mapping[str, Any]) -> str:
    payload = {k: v for k, v in policy.items() if k not in {"version_id", "saved_at", "actor"}}
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]


def pace_requirement(
    policy: Mapping[str, Any],
    pace_per_month: float | None,
) -> dict[str, Any]:
    """Return tier ('fast'|'regular'|'slow'), required closes, days, and n/2n/4n checkpoints."""
    p = normalize_policy(policy)
    if pace_per_month is None or not math.isfinite(float(pace_per_month)) or pace_per_month <= 0:
        tier = "regular"
        need_trades = int(p["regular_trades"])
        need_days = int(p["regular_days"])
    elif float(pace_per_month) >= float(p["fast_pace_per_month"]):
        tier = "fast"
        need_trades = int(p["fast_trades"])
        need_days = int(p["fast_days"])
    elif float(pace_per_month) >= float(p["regular_pace_per_month"]):
        tier = "regular"
        need_trades = int(p["regular_trades"])
        need_days = int(p["regular_days"])
    else:
        tier = "slow"
        need_trades = int(p["slow_trades"])
        need_days = int(p["slow_days"])
    return {
        "tier": tier,
        "need_trades": need_trades,
        "need_days": need_days,
        "checkpoints": [need_trades, need_trades * 2, need_trades * 4],
    }


def active_checkpoint(matched_closes: int, monitored_days: int, req: Mapping[str, Any]) -> dict[str, Any]:
    """Evaluate Sec 8a repeated-review windows (n, 2n, 4n) without regrading."""
    need = max(1, int(req["need_trades"]))
    need_days = max(0, int(req["need_days"]))
    windows = [need, need * 2, need * 4]
    if matched_closes < need or monitored_days < need_days:
        return {
            "ready": False,
            "window": None,
            "next_window": need,
            "skipped_windows": [],
            "exhausted": False,
        }
    reached = [w for w in windows if matched_closes >= w]
    current = reached[-1]
    skipped = reached[:-1]
    return {
        "ready": True,
        "window": current,
        "next_window": next((w for w in windows if w > current), None),
        "skipped_windows": skipped,
        "exhausted": current >= windows[-1],
    }


def get_paper_policy() -> dict[str, Any]:
    """Read current persisted paper-to-live policy (defaults to Balanced)."""
    stored = kv_get(POLICY_KV_KEY, None)
    policy = normalize_policy(stored if isinstance(stored, Mapping) else DEFAULT_POLICY)
    if isinstance(stored, Mapping):
        if stored.get("saved_at"):
            policy["saved_at"] = stored["saved_at"]
        if stored.get("actor"):
            policy["actor"] = stored["actor"]
    return policy


def policy_history() -> list[dict[str, Any]]:
    raw = kv_get(POLICY_HISTORY_KV_KEY, [])
    return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []


def save_paper_policy(patch: Mapping[str, Any], *, actor: str = "operator") -> dict[str, Any]:
    """Save a validated policy revision and append to immutable rollback history."""
    current = get_paper_policy()
    merged = {**current, **dict(patch)}
    # If caller picked a named preset and didn't override numeric fields, start from that preset.
    preset_req = str(patch.get("preset") or "").strip().lower()
    if preset_req in PAPER_POLICY_PRESETS:
        merged = {**PAPER_POLICY_PRESETS[preset_req], **{k: v for k, v in patch.items() if k != "preset"}}
    policy = normalize_policy(merged)
    saved_at = _iso()
    record = {**policy, "saved_at": saved_at, "actor": actor}
    kv_set(POLICY_KV_KEY, record)
    hist = policy_history()
    hist.append(record)
    kv_set(POLICY_HISTORY_KV_KEY, hist[-_MAX_HISTORY:])
    return record


def rollback_paper_policy(version_id: str, *, actor: str = "operator") -> dict[str, Any]:
    """Restore a prior policy revision from history without erasing audit trail."""
    target_id = str(version_id or "").strip()
    for entry in reversed(policy_history()):
        if entry.get("version_id") == target_id:
            return save_paper_policy(entry, actor=f"{actor}:rollback:{target_id}")
    raise ValueError(f"Policy version {target_id!r} not found in history")


# --- Section 8b: Read-only paper evidence audit & dry-run policy preview ----------


def audit_paper_evidence(*, limit_examples: int = 25) -> dict[str, Any]:
    """Partition active paper strategies into Revision 8 Sec 8b evidence buckets.

    Strictly read-only: never mutates strategy records, reruns backtests, or
    consumes holdout attempts.
    """
    from forven.evidence_quality import PAPER_EXIT_OK_SQL
    from forven.strategies.execution_contract import execution_binding

    counts = {
        "total_paper": 0,
        "paper_only_reference": 0,
        "engine_mismatch": 0,
        "stale_validation": 0,
        "current_ready": 0,
        "with_qualifying_paper_trades": 0,
    }
    examples: dict[str, list[dict[str, Any]]] = {
        "paper_only_reference": [],
        "engine_mismatch": [],
        "stale_validation": [],
        "current_ready": [],
    }
    now = _now()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM strategies WHERE LOWER(COALESCE(stage, status, '')) IN ('paper', 'paper_trading') ORDER BY id"
        ).fetchall()
        counts["total_paper"] = len(rows)
        trade_counts = {
            str(r[0]): int(r[1])
            for r in conn.execute(
                f"""SELECT COALESCE(strategy_id, strategy) AS sid, COUNT(*)
                   FROM trades
                   WHERE LOWER(COALESCE(execution_type, '')) = 'paper'
                     AND UPPER(COALESCE(status, '')) = 'CLOSED' AND ({PAPER_EXIT_OK_SQL})
                   GROUP BY sid"""
            ).fetchall()
        }
        for raw_row in rows:
            row = dict(raw_row)
            sid = str(row["id"])
            closed = trade_counts.get(sid, 0)
            if closed > 0:
                counts["with_qualifying_paper_trades"] += 1
            _, err = execution_binding(row, read_conn=conn)
            err_l = str(err or "").lower()
            if not err:
                bucket = "current_ready"
            elif "paper" in err_l and ("reference" in err_l or "promotion" in err_l or "research" in err_l):
                bucket = "paper_only_reference"
            elif "engine" in err_l or "version" in err_l or "mismatch" in err_l:
                bucket = "engine_mismatch"
            else:
                bucket = "stale_validation"
            counts[bucket] += 1
            if len(examples[bucket]) < limit_examples:
                started = _parse_ts(row.get("stage_changed_at"))
                days = max(0, (now - started).days) if started else 0
                examples[bucket].append(
                    {
                        "strategy_id": sid,
                        "symbol": row.get("symbol"),
                        "timeframe": row.get("timeframe"),
                        "paper_days": days,
                        "closed_paper_trades": closed,
                        "reason": err,
                    }
                )
    return {
        "audited_at": _iso(now),
        "counts": counts,
        "examples": examples,
    }


def _strategy_pace_from_metrics(metrics_raw: object) -> float | None:
    try:
        m = json.loads(metrics_raw) if isinstance(metrics_raw, str) else metrics_raw
    except (TypeError, ValueError):
        return None
    if not isinstance(m, Mapping):
        return None
    trades = m.get("total_trades") or m.get("oos_trades") or m.get("trades")
    months = m.get("backtest_months") or m.get("oos_months")
    try:
        t = float(trades)
        mo = float(months)
        if math.isfinite(t) and math.isfinite(mo) and t > 0 and mo > 0:
            return t / mo
    except (TypeError, ValueError):
        pass
    return None


def preview_paper_policy(candidate_patch: Mapping[str, Any]) -> dict[str, Any]:
    """Dry-run impact preview: compare current vs candidate paper-to-live policy.

    Read-only: evaluates paper trade counts, monitored days, and binding status
    without promoting anything or spending any holdout attempt.
    """
    from forven.strategies.execution_contract import execution_binding

    current = get_paper_policy()
    preset_req = str(candidate_patch.get("preset") or "").strip().lower()
    if preset_req in PAPER_POLICY_PRESETS:
        merged = {
            **PAPER_POLICY_PRESETS[preset_req],
            **{k: v for k, v in candidate_patch.items() if k != "preset"},
        }
    else:
        merged = {**current, **dict(candidate_patch)}
    candidate = normalize_policy(merged)
    now = _now()

    cur_pass: list[str] = []
    cand_pass: list[str] = []
    newly_qualified: list[dict[str, Any]] = []
    newly_blocked: list[dict[str, Any]] = []
    block_counts: dict[str, int] = {}

    with get_db() as conn:
        full_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM strategies WHERE LOWER(COALESCE(stage, status, '')) IN ('paper', 'paper_trading') ORDER BY id"
            ).fetchall()
        ]
        from forven import probation
        from forven.portfolio.paper_windows import monitored_days
        for full in full_rows:
            sid=str(full["id"])
            binding,bind_err=execution_binding(full,read_conn=conn)
            binding=binding or {}
            closed=days=0
            net_pnl=0.0
            pace=None
            if not bind_err and binding.get("result_id") and binding.get("asset") and not binding.get("paper_only"):
                started=_parse_ts(full.get("stage_changed_at"))
                bound=conn.execute("SELECT created_at FROM backtest_results WHERE result_id=?",(binding["result_id"],)).fetchone()
                bound_at=_parse_ts(bound[0]) if bound else None
                rows=probation._paper_rows(conn,sid,binding["asset"])
                sample=probation._paper_sample(rows,full["stage_changed_at"],binding)
                closed=sample["confirmation"]["matched"]
                net_pnl=sample["return_pct"] or 0.0
                if closed and started and bound_at:
                    days=monitored_days(conn,sid,max(started,bound_at),now)
                    pace,_,_=probation._edge_measurements(sid,binding,binding["asset"],sample["rows"])
            else:
                bind_err="execution_binding"

            cur_req = pace_requirement(current, pace)
            cand_req = pace_requirement(candidate, pace)

            def _eval(req: dict[str, Any]) -> tuple[bool, str | None]:
                if bind_err:
                    return False, "execution_binding"
                if closed < req["need_trades"]:
                    return False, "insufficient_paper_trades"
                if not pace or pace<=0:
                    return False,"missing_pace"
                if days < req["need_days"]:
                    return False, "insufficient_monitored_days"
                if net_pnl <= 0:
                    return False, "non_positive_paper_pnl"
                return True, None

            ok_cur, _ = _eval(cur_req)
            ok_cand, reason_cand = _eval(cand_req)
            if ok_cur:
                cur_pass.append(sid)
            if ok_cand:
                cand_pass.append(sid)
            if reason_cand:
                block_counts[reason_cand] = block_counts.get(reason_cand, 0) + 1
            if ok_cand and not ok_cur:
                newly_qualified.append(
                    {
                        "strategy_id": sid,
                        "symbol": full.get("symbol"),
                        "tier": cand_req["tier"],
                        "closed_trades": closed,
                        "monitored_days": days,
                    }
                )
            elif ok_cur and not ok_cand:
                newly_blocked.append(
                    {
                        "strategy_id": sid,
                        "symbol": full.get("symbol"),
                        "tier": cand_req["tier"],
                        "reason": reason_cand,
                        "closed_trades": closed,
                        "monitored_days": days,
                    }
                )

    return {
        "previewed_at": _iso(now),
        "preliminary":True,
        "total_paper_strategies": len(full_rows),
        "current_policy": current,
        "candidate_policy": candidate,
        "current_qualifying_count": len(cur_pass),
        "candidate_qualifying_count": len(cand_pass),
        "delta": len(cand_pass) - len(cur_pass),
        "newly_qualified": newly_qualified[:50],
        "newly_blocked": newly_blocked[:50],
        "candidate_block_reasons": block_counts,
    }


# --- Section 5 & 9: Structural trial fit, 1-trade confirmation & R-loss holds -----


def structural_trial_fit(
    *,
    equity_usd: object,
    stop_dist_pct: object,
    reference: object = 1,
    requested_fraction: object | None = None,
    size_step: object | None = None,
    risk_fraction: object = Decimal("0.01"),
    leverage: object = Decimal("1"),
    side: str = "long",
    take_profit_dist_pct: object | None = None,
    policy: Mapping[str, Any] | None = None,
    pool_settings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate Sec 5 structural fit at an exact signal against an otherwise free account.

    Returns one of:
      - ``trial_fits``: normal fits AND a smaller 25/50/75% tier fits (picks smallest).
      - ``normal_only``: normal fits, but every smaller tier falls below $12/$10.20 floors.
      - ``neither_fits``: normal order itself fails floors or pool risk limits.
    """
    eq = positive(equity_usd)
    stop_d = positive(stop_dist_pct)
    r_frac = positive(risk_fraction)
    lev = positive(leverage)
    pol = normalize_policy(policy if policy is not None else get_paper_policy())
    basis = shared_pool.sizing_amount(eq, pool_settings)
    collar = shared_pool.slippage_collar(stop_d)
    # Normal notional before lot rounding: B * L * clip(r / (d * L))
    raw_frac = min(Decimal("1"), r_frac / (stop_d * lev))
    from decimal import ROUND_CEILING
    from forven.portfolio.shared_stress import measure
    from forven.portfolio.pool_risk import price_grid

    if requested_fraction is not None:
        raw_frac = positive(requested_fraction)
    price = positive(reference)
    normal_notional = basis * lev * raw_frac
    cfg = shared_pool._read_settings(pool_settings)
    cfg["live_pool_stop_slip_pct"]=max(cfg["live_pool_stop_slip_pct"],pol["adverse_stop_slip_pct"])
    sign = {"long":1, "short":-1}[side]
    worst_px=price*(1+sign*collar)
    stop_px=positive(price*(1-sign*stop_d))
    upper=price*(1+collar)
    tp_px=positive(price*(1+sign*positive(take_profit_dist_pct))) if take_profit_dist_pct is not None else None
    step=positive(size_step) if size_step is not None else None
    if step:
        places=-step.normalize().as_tuple().exponent
        worst_px=price_grid(worst_px,places,up=sign<0)
        upper=price_grid(upper,places,up=True)
        stop_px=price_grid(stop_px,places,up=sign<0)
        if sign*(worst_px-price)<0:
            raise ValueError("nonmarketable_limit")

    def units(notional: Decimal) -> Decimal:
        raw=notional/price
        return (raw//step)*step if step else raw

    def candidate(qty: Decimal) -> dict:
        return {"mark_price":worst_px,"stop_price":stop_px,"units":qty,"asset":"CHECK","direction":side,
                "size_decimals":places if step else None,
                "risk_usd":qty*abs(worst_px-stop_px),"notional_usd":qty*upper}

    def _check_notional(notional: Decimal) -> tuple[bool, str | None, Decimal]:
        qty=units(notional)
        item=candidate(qty)
        ok,why=shared_pool.check_order_floors(units=qty,price=price,worst_price=worst_px,
            stop_price=stop_px,side=side,take_profit=tp_px,settings=cfg)
        if ok:
            ok,why=shared_pool.check_pool_limits(asset="CHECK",direction=side,
                add_risk_usd=item["risk_usd"],add_notional_usd=item["notional_usd"],candidate=item,
                equity_usd=eq,open_positions=[],settings=cfg)
        return ok,why,item["risk_usd"]

    normal_ok,normal_why,normal_risk=_check_notional(normal_notional)
    stress_risk = measure([candidate(units(normal_notional))],
        gap_pct=cfg["live_pool_disaster_gap_pct"],slip_pct=cfg["live_pool_stop_slip_pct"],
        cost_bps=cfg["live_pool_remaining_cost_bps"])["CHECK"]["adverse"].quantize(
            Decimal("0.01"),rounding=ROUND_CEILING) if units(normal_notional) else Decimal(0)
    if not normal_ok:
        return {
            "fit": "neither_fits",
            "recommended_tier_pct": None,
            "sizing_basis_usd": round(float(basis), 2),
            "normal_notional_usd": round(float(units(normal_notional)*price), 2),
            "normal_adverse_risk_usd": round(float(normal_risk), 2),
            "normal_stress_risk_usd": round(float(stress_risk), 2),
            "reason": normal_why,
            "can_offer_normal_exception": False,
        }

    tiers = sorted(float(t) for t in pol.get("trial_tiers_pct", [25.0, 50.0, 75.0]))
    tier_checks: list[dict[str, Any]] = []
    chosen_tier: float | None = None
    for pct in tiers:
        t_notional = normal_notional * decimal(pct) / Decimal(100)
        t_ok, t_why, t_risk = _check_notional(t_notional)
        tier_checks.append(
            {
                "tier_pct": pct,
                "notional_usd": round(float(t_notional), 2),
                "adverse_risk_usd": round(float(t_risk), 2),
                "fits": t_ok,
                "reason": t_why,
            }
        )
        if t_ok and chosen_tier is None:
            chosen_tier = pct

    if chosen_tier is not None:
        return {
            "fit": "trial_fits",
            "recommended_tier_pct": chosen_tier,
            "sizing_basis_usd": round(float(basis), 2),
            "normal_notional_usd": round(float(units(normal_notional)*price), 2),
            "normal_adverse_risk_usd": round(float(normal_risk), 2),
            "normal_stress_risk_usd": round(float(stress_risk), 2),
            "tiers": tier_checks,
            "can_offer_normal_exception": False,
        }

    return {
        "fit": "normal_only",
        "recommended_tier_pct": 100.0,
        "sizing_basis_usd": round(float(basis), 2),
        "normal_notional_usd": round(float(units(normal_notional)*price), 2),
        "normal_adverse_risk_usd": round(float(normal_risk), 2),
        "normal_stress_risk_usd": round(float(stress_risk), 2),
        "tiers": tier_checks,
        "reason": "Smaller trial tiers fall below the $12 entry or $10.20 exit floor.",
        "can_offer_normal_exception": True,
    }


def _load_map(key: str) -> dict[str, dict[str, Any]]:
    raw = kv_get(key, {})
    return dict(raw) if isinstance(raw, dict) else {}


def list_first_live_trials() -> dict[str, dict[str, Any]]:
    return _load_map(TRIALS_KV_KEY)


def get_first_live_trial(strategy_id: str) -> dict[str, Any] | None:
    return _load_map(TRIALS_KV_KEY).get(str(strategy_id))


def grant_normal_size_exception(
    strategy_id: str,
    *,
    terms: str,
    account_scope: str,
    strategy_version: str,
    max_loss_usd: float,
    ttl_hours: int = 72,
    actor: str = "operator",
    confirm: str | None = None,
) -> dict[str, Any]:
    """Grant a bound, expiring one-cycle "Choose normal size" exception (Sec 5)."""
    if str(confirm or "").strip().upper() != "NORMAL SIZE":
        raise ValueError("Type NORMAL SIZE to confirm the one-cycle normal-size exception")
    if not str(account_scope or "").strip() or not str(strategy_version or "").strip():
        raise ValueError("Account scope and strategy version are required for a normal-size exception")
    if not math.isfinite(float(max_loss_usd)) or float(max_loss_usd) <= 0:
        raise ValueError("Displayed max loss must be positive")
    pol = get_paper_policy()
    now = _now()
    expires = now + timedelta(hours=max(1, min(168, int(ttl_hours))))
    exc_id = hashlib.sha256(
        f"{strategy_id}|{account_scope}|{strategy_version}|{now.isoformat()}".encode("utf-8")
    ).hexdigest()[:16]
    rec = {
        "exception_id": exc_id,
        "strategy_id": str(strategy_id),
        "account_scope": str(account_scope),
        "strategy_version": str(strategy_version),
        "policy_version": pol["version_id"],
        "max_loss_usd": round(float(max_loss_usd), 2),
        "granted_at": _iso(now),
        "expires_at": _iso(expires),
        "revoked_at": None,
        "consumed_at": None,
        "actor": actor,
    }
    from forven.db import get_db_immediate
    from forven.portfolio import pool_access as access
    with get_db_immediate() as conn:
        quote = access.offer(conn, strategy_id)
        if (quote["fit"] != "normal_only" or quote["terms"] != terms or quote.get("exception_id")
                or quote["normal_stress_risk_usd"] != float(max_loss_usd)
                or any(rec[k] != quote[k] for k in ("account_scope", "strategy_version", "policy_version"))):
            raise ValueError("Trial terms changed. Refresh this strategy before confirming.")
        rec["terms"] = terms
        excs=access.kv(conn,EXCEPTIONS_KV_KEY)
        excs[strategy_id]=rec
        access.write(conn,EXCEPTIONS_KV_KEY,excs)
    return rec


def revoke_normal_size_exception(strategy_id: str, *, actor: str = "operator") -> dict[str, Any] | None:
    from forven.db import get_db_immediate
    from forven.portfolio import pool_access as access
    with get_db_immediate() as conn:
        excs=access.kv(conn,EXCEPTIONS_KV_KEY)
        rec=excs.get(strategy_id)
        if rec and not rec.get("consumed_at"):
            rec.update(revoked_at=_iso(),revoked_by=actor)
            access.write(conn,EXCEPTIONS_KV_KEY,excs)
        return rec


def active_normal_size_exception(
    strategy_id: str,
    *,
    account_scope: str | None = None,
    strategy_version: str | None = None,
) -> dict[str, Any] | None:
    rec = _load_map(EXCEPTIONS_KV_KEY).get(str(strategy_id))
    if not rec or rec.get("revoked_at") or rec.get("consumed_at"):
        return None
    exp = _parse_ts(rec.get("expires_at"))
    if exp is None or _now() >= exp:
        return None
    if rec.get("policy_version") != get_paper_policy()["version_id"]:
        return None
    if account_scope and rec.get("account_scope") != account_scope:
        return None
    if strategy_version and rec.get("strategy_version") != strategy_version:
        return None
    return rec


def trial_entry_permission(strategy_id: str, *, conn: Any = None) -> tuple[str | None,float,dict|None]:
    """Reading the roster cannot create an approval or settle a trade."""
    from contextlib import nullcontext
    from forven.db import get_db
    from forven.portfolio.pool_access import permission
    try:
        with (nullcontext(conn) if conn is not None else get_db()) as db:
            if conn is None:
                db.execute("BEGIN")
            return permission(db,strategy_id)
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        return f"Shared capital approval held ({exc})",0.0,None


def evaluate_r_cycle_metrics(
    trades: Sequence[Mapping[str, Any]],
    *,
    policy: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute Sec 9 R-multiple cumulative loss, peak drawdown, and cost-overrun streak."""
    pol = normalize_policy(policy if policy is not None else get_paper_policy())
    cum_r = Decimal("0")
    peak_r = Decimal("0")
    max_dd_r = Decimal("0")
    cost_overrun_streak = 0
    max_cost_streak = 0
    cycles: list[dict[str, Any]] = []
    missing_denominator = False
    incomplete_costs = False

    for t in trades:
        sd_raw = t.get("signal_data")
        try:
            sd = json.loads(sd_raw) if isinstance(sd_raw, str) else (sd_raw or {})
        except (TypeError, ValueError):
            sd = {}
        if sd.get("emergency_ledger_adjustment"):
            continue
        init_risk = sd.get("sizing_loss_at_stop_usd") or t.get("initial_adverse_risk_usd")
        pnl = t.get("net_pnl_usd") if t.get("net_pnl_usd") is not None else t.get("pnl_usd")
        try:
            denom = positive(init_risk)
            net = decimal(pnl)
        except ValueError:
            missing_denominator = True
            continue
        try:
            decimal(t.get("actual_cost_usd"))
            positive(t.get("modeled_cost_usd"))
        except ValueError:
            incomplete_costs=True
            cost_overrun_streak=0
            continue
        r_val = net / denom
        cum_r += r_val
        if cum_r > peak_r:
            peak_r = cum_r
        dd = peak_r - cum_r
        if dd > max_dd_r:
            max_dd_r = dd

        actual_cost = t.get("actual_cost_usd")
        modeled_cost = t.get("modeled_cost_usd")
        if actual_cost is not None and modeled_cost is not None and float(modeled_cost) > 0:
            if float(actual_cost) > float(modeled_cost):
                cost_overrun_streak += 1
                max_cost_streak = max(max_cost_streak, cost_overrun_streak)
            else:
                cost_overrun_streak = 0

        cycles.append({"trade_id": t.get("id"), "r": round(float(r_val), 4), "cum_r": round(float(cum_r), 4)})

    holds: list[str] = []
    warnings: list[str] = []
    if missing_denominator:
        (holds if pol["r_loss_holds_enabled"] else warnings).append("missing_initial_risk_denominator")
    if incomplete_costs:
        (holds if pol["r_loss_holds_enabled"] else warnings).append("unverified_execution_costs")
    if float(cum_r) <= float(pol["max_cumulative_r_loss"]):
        msg = f"cumulative_r_loss ({float(cum_r):.2f}R <= {pol['max_cumulative_r_loss']:g}R)"
        (holds if pol["r_loss_holds_enabled"] else warnings).append(msg)
    if float(max_dd_r) >= float(pol["max_peak_drawdown_r"]):
        msg = f"peak_drawdown_r ({float(max_dd_r):.2f}R >= {pol['max_peak_drawdown_r']:g}R)"
        (holds if pol["r_loss_holds_enabled"] else warnings).append(msg)
    if cost_overrun_streak >= int(pol["max_cost_overrun_streak"]):
        warnings.append(f"cost_overrun_streak ({cost_overrun_streak} consecutive cycles)")

    return {
        "cycles": len(cycles),
        "cumulative_r": round(float(cum_r), 3),
        "peak_r": round(float(peak_r), 3),
        "max_drawdown_r": round(float(max_dd_r), 3),
        "cost_overrun_streak": cost_overrun_streak,
        "holds_enforced": bool(pol["r_loss_holds_enabled"]),
        "holds": holds,
        "warnings": warnings,
        "missing_denominator": missing_denominator,
    }
