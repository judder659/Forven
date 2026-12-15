"""The live gate for bots: what a bot must show before GO LIVE unlocks.

It mirrors the strategies' live gate: a forward record of at least
``MIN_TRADES`` closed trades over at least ``MIN_DAYS`` days, in profit, plus
a replay of its current settings on older data that also made money. AI cost
is left out: most installs reach models through a subscription login. Typing GO LIVE is still required after it
passes. Pure functions; callers fetch the ledger, cost and replays.
"""

from __future__ import annotations

from datetime import datetime

from forven.bot_factory.models import BotConfigCreate
from forven.bot_factory.performance import finite_metric, incomplete_replay, parse_time

MIN_TRADES = 20
MIN_DAYS = 30


def supports_live_execution(bot: dict) -> bool:
    """Only the AI bot implements a protected live order path."""
    return bot.get("bot_type", "ai") == "ai"


def _check(key: str, ok: bool, label: str, detail: str) -> dict:
    return {"key": key, "ok": bool(ok), "label": label, "detail": detail}


def _replay_check(
    replays: list[dict], changed_at: object, now: datetime, current_config: dict | None,
) -> dict:
    """Never fall back to an older winner after a losing or incomplete run."""
    def result(ok: bool, detail: str) -> dict:
        return _check("replay", ok, "A profitable replay of its current settings", detail)

    replay = next((row for row in replays if row.get("status") == "done"), None)
    changed = parse_time(changed_at)
    created = parse_time((replay or {}).get("created_at"))
    if (not replay or not created or created > now or (changed and created < changed)
            or (changed is None and (changed_at is not None or current_config is not None))):
        return result(False, "No verified replay since its settings last changed. Run one from the Replay tab.")

    summary = replay.get("summary")
    if not isinstance(summary, dict):
        return result(False, "The result is unreadable. Run a new replay from the Replay tab.")
    if current_config is not None:
        snapshot = replay.get("config")
        # Compare saved inputs, never heartbeat, execution mode or daily usage.
        keys = (*BotConfigCreate.model_fields, "id", "tools", "web_allowlist", "web_rate_limit")
        if not isinstance(snapshot, dict) or any(
            key not in snapshot or snapshot[key] != current_config.get(key) for key in keys
        ):
            return result(False, "This replay used different settings. Run a replay of the saved bot.")
        if summary.get("coverage_complete") is not True:
            return result(False, summary.get("coverage_warning") or
                          "The replay lacks verified candle coverage. Load the data and run it again.")
        if (finite_metric(summary.get("closed_trades")) or 0) < 1:
            return result(False, "No closed trades were verified. Run a replay over a longer window.")
    if reason := incomplete_replay(summary, current_config):
        return result(False, reason)
    pnl = finite_metric(summary.get("pnl_usd"))
    if pnl is None:
        return result(False, "Profit could not be measured. Check the data and run the replay again.")
    return result(
        pnl > 0,
        f"Latest replay ({str(replay.get('window_start'))[:10]} to {str(replay.get('window_end'))[:10]}) "
        f"made ${pnl:,.2f}." + (" Review the result and replay the revised settings." if pnl <= 0 else ""),
    )


def evaluate(
    *,
    ledger: list[dict],
    replays: list[dict],
    settings_changed_at: object,
    now: datetime,
    current_config: dict | None = None,
    funding_accrued: object = 0.0,
    paper_test_active: bool = False,
) -> dict:
    """Each check with a plain reason, and whether all of them pass.

    ``ledger`` is the bot's trades (status, pnl_usd, opened_at); ``replays``
    are its replays, newest first, with ``status``, ``created_at`` and
    ``summary``; ``settings_changed_at`` is when its settings last changed.
    """
    closed = [
        t for t in ledger if t.get("status") == "CLOSED" and not t.get("test_signal")
        and str(t.get("execution_type") or "").strip().lower() != "simulation"
    ]
    first = min((at for t in closed if (at := parse_time(t.get("opened_at")))), default=None)
    days = (now - first).total_seconds() / 86400 if first else 0.0
    profits = [finite_metric(t.get("pnl_usd")) for t in closed]
    funding = finite_metric(funding_accrued)
    gross = finite_metric(sum(p for p in profits if p is not None))
    net = finite_metric(gross - funding) if gross is not None and funding is not None else None
    attributable = all(
        t.get("test_signal", 0) is not None and t.get("execution_type", "paper") in ("paper", "paper_challenger", "live")
        for t in closed
    )
    verified = attributable and None not in profits and net is not None and gross is not None
    if not attributable:
        profit_detail = "Trade source data is incomplete. Reconcile the bot's ledger before going live."
    elif not verified:
        profit_detail = "Profit or funding is missing. Reconcile the bot's ledger before going live."
    else:
        profit_detail = f"${gross:,.2f} from closed trades, ${net:,.2f} after funding."
        if gross <= 0 or net <= 0:
            profit_detail += " Keep trading on paper until both are positive."

    checks = [
        _check(
            "trades", len(closed) >= MIN_TRADES, f"{MIN_TRADES}+ closed trades",
            f"{len(closed)} closed so far.",
        ),
        _check(
            "days", days >= MIN_DAYS, f"{MIN_DAYS}+ days of trading",
            f"{days:.1f} days since the first trade that has closed." if first else "No closed trades yet.",
        ),
        _check(
            "profit", verified and gross > 0 and net > 0, "In profit", profit_detail,
        ),
        _replay_check(replays, settings_changed_at, now, current_config),
    ]
    if current_config is not None and not supports_live_execution(current_config):
        checks.append(_check("bot_type", False, "Live execution", "This bot type runs on paper only."))
    if paper_test_active:
        checks.append(_check("paper_test", False, "Paper test mode",
                             "Stop paper test mode in the trading desk before arming a live bot."))
    return {"passed": all(c["ok"] for c in checks), "checks": checks}


def refusal(result: dict) -> str | None:
    """The message GO LIVE shows when the gate hasn't passed, else None."""
    if result.get("passed"):
        return None
    missing = [c for c in result.get("checks", []) if not c["ok"]]
    return "This bot hasn't passed the live gate yet: " + " ".join(
        f"{c['label']}: {c['detail']}" for c in missing
    )
