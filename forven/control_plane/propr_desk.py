"""Operator-facing reads and reviewed changes for the Propr desk."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException

from forven import propr_mirror as mirror
from forven.control_plane import propr_overview
from forven.control_plane.credentials import propr_connection_info
from forven.control_plane.propr_review import (
    ReviewedAccount, exclusive_write, reviewed_account, row_snapshot, write_block,
)
from forven.db import get_db_best_effort, kv_get, kv_read_scope, paper_test_blocks_orders
from forven.propr_accounts import matches_attempt
from forven.propr_runs import LAST_RUN_KEY, run_report
from forven.propr_scorecard import invalidate_scorecard
from forven.system_pause import is_autonomy_paused


def connection_test(adapter: Any) -> dict:
    """Use the bounded, authenticated read path. No profiles or raw errors leave the probe."""
    overview = propr_overview.load_overview(adapter)
    status = overview["status"]
    user = bool(status.get("connected") and status.get("user_id") and not status.get("connection_error"))
    account = bool(user and status.get("account_id") and not status.get("account_error"))
    reads = {
        "user": user,
        "attempts": user and isinstance(overview.get("attempts"), list),
        "account": account,
        "positions": account and isinstance(overview.get("positions"), list),
    }
    return {"ok": all(reads.values()), "checks": [{"name": key, "ok": ok} for key, ok in reads.items()]}


def _entry_block(adapter: Any, status: dict) -> str | None:
    from forven.exchange.risk import is_trading_allowed

    if not status.get("orders_allowed"):
        return "New entries require a verified paper account or explicit live trading permission."
    if str(status.get("attempt_status") or "").lower() not in adapter._ACTIVE_ATTEMPT_STATUSES:
        return "No active challenge could be verified. Check your attempt at Propr."
    if not mirror._num(status.get("account_value")):
        return "The challenge has no verified positive equity."
    if paper_test_blocks_orders(mirror._settings_for_edit()):
        return "Forven paper test mode blocks new orders."
    allowed, reason = is_trading_allowed()
    if not allowed:
        return reason
    return None


def permissions(adapter: Any, status: dict) -> dict:
    if not status.get("connected") or not status.get("account_id") or status.get("account_error"):
        return status
    status = dict(status)
    if blocked := write_block():
        status.update(closes_allowed=False, orders_allowed=False, entry_block=blocked, exit_block=blocked)
    else:
        try:
            reason = _entry_block(adapter, status)
        except Exception:
            reason = "Cannot verify trading safeguards. Refresh before enabling new entries."
        if reason:
            status.update(orders_allowed=False, entry_block=reason)
    return status


def _capital(equity: float, settings: dict) -> dict | None:
    if not mirror.mirror_roster(settings):
        return None
    amount, meta = mirror.mirror_equity_slice(equity, settings)
    risk = mirror.mirror_risk_fraction(settings)
    return {**meta, "risk_pct": round(risk * 100, 4), "risk_usd_per_trade": round(amount * risk, 2)}


def _preview(overview: dict, status: dict, equity: float) -> dict | None:
    """Preview published limits before the first run. Never establish a daily anchor here."""
    account, attempt_id = status["account_id"], status.get("attempt_id")
    attempt = next((row for row in overview.get("attempts") or []
                    if mirror.attempt_identity(row) == (account, attempt_id) and matches_attempt(row, account, attempt_id)), None)
    if not attempt:
        return None
    challenge = attempt.get("challenge") or {}
    challenge_id = attempt.get("challengeId") or challenge.get("id") or challenge.get("challengeId")
    if challenge_id and not challenge.get("phases"):
        detail = next((row for row in overview.get("challenges") or []
                       if (row.get("challengeId") or row.get("id")) == challenge_id), None)
        if detail:
            attempt = {**attempt, "challenge": {**challenge, **detail}}
    previous = mirror.challenge_halt(account, attempt_id)
    limits = mirror.calculate_limits(attempt, equity, datetime.now(timezone.utc), previous)
    if limits["rules_source"] != "challenge":
        return None
    if not previous:
        limits.update(day_start_equity=None, daily_loss=None)
    limits.update(preview=True, account_id=account, attempt_id=attempt_id,
                  daily_rule_fully_enforced=bool(previous and limits["anchor_source"] != "first_observation"))
    return limits


def desk_overview(adapter: Any) -> dict:
    before = propr_connection_info()["credential_revision"]
    raw = propr_overview.load_overview(adapter)
    if not raw["status"].get("account_id"):
        return raw
    if before != propr_connection_info()["credential_revision"]:
        raise HTTPException(409, "The Propr key changed. Refresh the connection.")
    status = {**permissions(adapter, raw["status"]), "credential_revision": before}
    result = {**raw, "status": status}
    for key in ("positions", "orders"):
        if isinstance(raw.get(key), list):
            result[key] = [{**row, "review_snapshot": row_snapshot(row, position=key == "positions")}
                           for row in raw[key]]
    if equity := mirror._num(status.get("account_value")):
        try:
            result["capital_slice"] = _capital(equity, mirror._settings_for_edit())
            result["limits"] = _preview(raw, status, equity)
            if result["limits"] and result["limits"]["halted"]:
                status.update(orders_allowed=False, entry_block="The challenge loss limit is on hold.")
        except (ValueError, TypeError, AttributeError, ArithmeticError):
            # A damaged limit or incomplete challenge response must not hide exits.
            result["limits"] = None
    return result


def mirror_payload() -> dict:
    """Return the schedule and the last completed pass separately from the enable switch."""
    with get_db_best_effort(timeout_seconds=1.0) as conn, kv_read_scope(connection=conn):
        conn.execute("BEGIN")
        settings = mirror._settings_for_edit()
        halt = mirror.get_halt_state()
        equity = mirror._num(halt.get("equity"))
        schedule = conn.execute(
            "SELECT enabled, last_run_at, next_run_at, last_status, running_since "
            "FROM scheduler_jobs WHERE id = 'forven-propr-mirror'"
        ).fetchone()
        # The job row is seeded even on a control-plane-only API. Only a
        # progressing scheduler is evidence that automatic checks can run.
        progress = max((stamp for key in ("last_progress_at", "last_successful_tick", "last_tick_started")
                        if (stamp := mirror._parse_when(kv_get("scheduler:" + key)))), default=None)
        binding, state, revision, ledger_error = {}, {}, None, None
        try:
            binding = mirror.mirror_binding()
            revision = mirror.mirror_revision(settings)
            state = mirror.get_state()
        except mirror.LedgerError as exc:
            # Leave the operator's off switch available even if the ownership
            # record cannot be read. Never present this as an empty account.
            ledger_error = str(exc)
        payload = {
            "enabled": mirror.mirror_enabled(settings),
            "mode": mirror.roster_mode(settings),
            "strategies": mirror.mirror_roster(settings),
            "revision": revision,
            "ledger_error": ledger_error,
            "has_outstanding": any(mirror._needs_management(leg) for leg in state.values()),
            "account_review_required": bool(kv_get(mirror.ACCOUNT_REVIEW_KEY, False)),
            "account_id": binding.get("account_id"),
            "attempt_id": binding.get("attempt_id"),
            "state": state,
            "halt": halt,
            "unmanaged": mirror.get_unmanaged_state(),
            "capital_slice": _capital(equity, settings) if equity else None,
            "risk_pct": round(mirror.mirror_risk_fraction(settings) * 100, 4),
            "schedule": {
                **dict(schedule), "enabled": bool(schedule["enabled"]),
                "autonomy_paused": is_autonomy_paused(),
                "last_progress_at": progress.isoformat() if progress else None,
            } if schedule else None,
            "last_run": kv_get(LAST_RUN_KEY, None),
        }
    return {**payload, "candidates": mirror.roster_candidates()}


def _verified_identity(adapter: Any, review: ReviewedAccount | None) -> tuple[str, str | None]:
    if not adapter.get_api_key():
        raise HTTPException(400, "Configure the Propr API key first.")
    if review:
        with reviewed_account(adapter, review):
            return review.account_id, review.attempt_id
    try:
        account, attempt = adapter.resolve_account(force_refresh=True)
        if not account:
            raise ValueError
        return account, attempt
    except Exception as exc:
        raise HTTPException(503, "Cannot verify the Propr challenge. Check the connection.") from exc


def update_mirror(adapter: Any, *, enabled: bool | None, strategies: list[str] | None, mode: str | None,
                  revision: str | None, review: ReviewedAccount | None) -> dict:
    def save(account: tuple[str, str | None] | None = None) -> dict:
        return mirror.set_mirror_config(enabled=enabled, strategy_ids=strategies, mode=mode,
                                        revision=revision, account=account)

    if enabled is None and strategies is None and mode is None:
        raise HTTPException(400, "Nothing to update.")
    try:
        if enabled is False and strategies is None and mode is None:
            # An operator stop can interrupt a slow pass. Entry dispatch rechecks it.
            result = save()
        else:
            with exclusive_write():
                if enabled and kv_get(mirror.ACCOUNT_REVIEW_KEY, False) and (not review or not revision):
                    raise HTTPException(409, "Review the account after the Propr key change.")
                account = _verified_identity(adapter, review) if enabled or review else None
                if strategies is not None:
                    known = set(mirror.mirror_roster()) | {row["id"] for row in mirror.roster_candidates()}
                    if any(sid not in known for sid in strategies):
                        raise HTTPException(409, "Strategy eligibility changed. Refresh and check the roster.")
                result = save(account)
    except (mirror.MirrorChanged, mirror.LedgerError) as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, "Could not update the roster. Check the mode and selected strategies.") from exc
    invalidate_scorecard()
    return {"ok": True, **result}


def run_mirror(adapter: Any, *, review: ReviewedAccount | None, revision: str | None, exits_only: bool) -> dict:
    with exclusive_write():
        if exits_only and (not review or not revision):
            raise HTTPException(409, "Review the account and mirror before a one-time exit check.")
        if revision is not None and revision != mirror.mirror_revision():
            raise HTTPException(409, "Mirror settings changed. Refresh and review the roster.")
        if review:
            _verified_identity(adapter, review)
        result = mirror.run_locked(exits_only=exits_only)
        report = run_report(result, exits_only=exits_only)
        if report["outcome"] != "skipped":
            invalidate_scorecard()
        return {"ok": report["outcome"] == "ok", "result": result, "report": report}
