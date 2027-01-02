"""The paper pool: how many strategies paper-trade at once, who waits, and who leaves.

The 2026-10 gate plan opened the paper door (forven.paper_door) so research
strategies reach forward testing instead of dying on selection-bias tests. A
wide door needs three things so paper stays useful:

* **An optional cap.** ``max_strategies`` strategies paper-trade at once (0 = no
  cap, the default since 2026-10-23: each paper strategy is its own simulated
  test, so the pool is bounded by retirement, not a slot count). One strategy's
  signal plus execution pass costs about 45-85 ms per bar close on a 4-core
  machine, so an operator on a slow install can set a cap here.
* **An evidence-ranked queue for optional caps.** When an operator sets a cap, a
  strategy that passes the door while the pool is full (or while its family
  already holds ``max_per_family`` paper strategies, or its market
  ``max_per_market``) waits in
  ``paper_queue``, ranked by trade pace and timeframe first (what the 2026-10
  forward replay found predictive) and the evidence the door recorded as a
  tie-breaker (``evidence_score``). Free slots go to the
  highest-ranked waiting strategy first. Waiting is capacity, not merit: it
  never counts towards the repeated-failure auto-archive.
* **Automatic forward retirement.** A paper strategy leaves (archived with
  ``status_reason = paper_retired:<why>``) when its forward record shows it is
  losing: ``retire_min_trades`` closed trades with a negative mean and a t-stat
  below ``retire_max_t_stat``; a forward drawdown of ``retire_max_drawdown_pct``;
  or a sequential live-evidence FAIL (forward contradicts its backtest).
  Idle exits are recorded separately as insufficient observations. Ordinary
  reviews wait for open positions to exit. Measured loss and drawdown stops
  can still close managed paper trades. Live strategies are never touched here.

A LEAF (no first-party imports): every database function takes the caller's
connection, and the glue that needs the rest of Forven lives where that already
is: admission in ``forven.policy`` (``paper_admission_reason``, called by the
gauntlet->paper gate) and the scheduled retire-then-admit pass in
``forven.evolution`` (``paper_pool_tick``). That keeps this module out of the
first-party import cycle (tests/test_finish_db_layering.py).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from statistics import mean, stdev
from typing import Any, Callable, Mapping

log = logging.getLogger("forven.paper_pool")

DEFAULTS: dict[str, Any] = {
    # 0 = no cap. All three caps are off by default (per coin since 2026-10-20,
    # total and per family since 2026-10-23): each paper strategy is its own
    # simulated test, so several at once cost nothing but CPU, and losing ones
    # are retired below.
    "max_strategies": 0,
    "max_per_market": 0,
    "max_per_family": 0,
    "retire_enabled": True,
    # Losing: at least this many forward trades with a negative mean and a t-stat
    # below retire_max_t_stat (15 until 2026-11-24; ten trades at t < -1 is
    # already a clear loser, and waiting longer kept hundreds in paper).
    "retire_min_trades": 10,
    "retire_max_t_stat": -1.0,
    "retire_max_drawdown_pct": 0.15,
    "retire_idle_days": 60,
    "retire_on_sequential_fail": True,
    # A failed one-shot held-back test: the strategy can never pass the live
    # gate with these parameters, so it leaves paper.
    "retire_on_holdout_fail": True,
    # A measured failure on a current live-required robustness test (e.g. WFA
    # degradation after fold-rescue or cost-stress degradation): the strategy
    # cannot pass the live gate with these parameters.
    "retire_on_robustness_fail": True,
    # The edge can't cover costs on either basis: the backtest's average trade is
    # under the probation bar AND at least this many matching paper trades on the
    # home coin average under it too (0 = off).
    "retire_edge_min_trades": 20,
    # Auto-ports: when a paper strategy's breadth test finds coins where the
    # frozen rule works, the same rule is submitted on up to this many of them as
    # single-coin siblings, each through the normal pipeline (0 = off).
    "auto_port_max": 2,
}

RETIREMENT_ACTOR = "paper_retirement"
ADMISSION_ACTOR = "paper_pool"
LIVE_RECHECK_KEY = "forven:paper_pool:live_recheck"

_PAPER_STAGES = ("paper", "paper_trading")
_KIND_CAPACITY = "capacity"
_KIND_DIVERSITY = "diversity"
_KIND_RECHECK = "recheck"
# Queue entries not re-confirmed for this long are dropped (the strategy left the
# gauntlet, or its evidence went stale and the next gate run re-queues it).
_QUEUE_TTL_DAYS = 14
# Gauntlet->paper rejection codes the research door no longer blocks on: the
# re-admission report lists recent archives whose last rejection was one of these.
_RECORD_ONLY_REASON_CODES = {
    "wfa_reject",
    "robustness_reject",
    "monte_carlo_reject",
    "holdout_reject",
    "holdout_pending",
    "holdout_budget_exhausted",
    "dsr_unavailable",
    "source_reconciliation_pending",
}
_RECORD_ONLY_TEXT = ("dsr reject", "deflated sharpe", "deflated-sharpe", "jitter", "walk-forward")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_queue (
    strategy_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    score REAL NOT NULL DEFAULT 0,
    market TEXT,
    family TEXT,
    reason TEXT,
    queued_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _int(value: object, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return int(default)


def _float(value: object, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    return number if math.isfinite(number) else float(default)


def settings(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """The ``paper_pool`` block with defaults filled and values bounded."""
    block = config.get("paper_pool") if isinstance(config, Mapping) else None
    block = block if isinstance(block, Mapping) else {}
    return {
        "max_strategies": max(0, _int(block.get("max_strategies"), DEFAULTS["max_strategies"])),
        "max_per_market": max(0, _int(block.get("max_per_market"), DEFAULTS["max_per_market"])),
        "max_per_family": max(0, _int(block.get("max_per_family"), DEFAULTS["max_per_family"])),
        "retire_enabled": bool(block.get("retire_enabled", DEFAULTS["retire_enabled"])),
        "retire_min_trades": max(2, _int(block.get("retire_min_trades"), DEFAULTS["retire_min_trades"])),
        "retire_max_t_stat": _float(block.get("retire_max_t_stat"), DEFAULTS["retire_max_t_stat"]),
        "retire_max_drawdown_pct": max(
            0.0, _float(block.get("retire_max_drawdown_pct"), DEFAULTS["retire_max_drawdown_pct"])
        ),
        "retire_idle_days": max(0, _int(block.get("retire_idle_days"), DEFAULTS["retire_idle_days"])),
        "retire_on_sequential_fail": bool(
            block.get("retire_on_sequential_fail", DEFAULTS["retire_on_sequential_fail"])
        ),
        "retire_on_holdout_fail": bool(block.get("retire_on_holdout_fail", DEFAULTS["retire_on_holdout_fail"])),
        "retire_on_robustness_fail": bool(
            block.get("retire_on_robustness_fail", DEFAULTS["retire_on_robustness_fail"])
        ),
        "retire_edge_min_trades": max(
            0, _int(block.get("retire_edge_min_trades"), DEFAULTS["retire_edge_min_trades"])
        ),
        "auto_port_max": max(0, min(15, _int(block.get("auto_port_max"), DEFAULTS["auto_port_max"]))),
    }


def ensure_schema(conn) -> None:
    conn.execute(_SCHEMA)


def market_of(symbol: object) -> str:
    """The market a strategy trades, for the diversity cap ("BTC/USDT:USDT" -> "BTC/USDT")."""
    text = str(symbol or "").strip().upper()
    return text.split(":", 1)[0]


# Breadth test verdict (forven.breadth) added to the queue rank: a rule that
# works on most coins goes first, one fitted to its home coin goes last.
BREADTH_RANK_BONUS = {"general": 0.2, "mixed": 0.05, "too_few": 0.0, "home_only": -0.2}

# 2026-10 forward replay (627 strategies re-run on the months after their
# evidence was made): the gauntlet's scores barely separated forward winners
# from losers, while trade pace and timeframe did. By backtest trades per month,
# the slowest fifth (~1/month) made money forward 46% of the time and the
# busiest fifth (~21/month) 29%; 15m strategies 23%, 1h 38%, 4h 43%. So the
# queue ranks on pace and timeframe first and keeps the old evidence blend as a
# tie-breaker.
PACE_WEIGHT = 0.45
TIMEFRAME_WEIGHT = 0.35
EVIDENCE_WEIGHT = 0.2
# Trades per month at which the pace score is 0.5 (1/month -> ~0.86, 20/month -> ~0.23).
PACE_HALF_TRADES_PER_MONTH = 6.0
# Average net trade below this many round-trip costs (i.e. a gross move under
# twice the cost) is mostly eaten by fees and slippage.
MIN_COST_COVERAGE = 2.0
THIN_EDGE_PENALTY = 0.15
# Default round trip: (4.5 bps fee + 2 bps slippage) on each side.
DEFAULT_ROUND_TRIP_COST = 2 * (4.5 + 2.0) / 10000.0

_TIMEFRAME_UNITS = {"m": 1, "h": 60, "d": 1440, "w": 10080}


def timeframe_minutes(timeframe: object) -> float | None:
    """Bar length in minutes ("15m" -> 15, "4h" -> 240), None when unreadable."""
    text = str(timeframe or "").strip().lower()
    if len(text) < 2 or text[-1] not in _TIMEFRAME_UNITS:
        return None
    try:
        count = float(text[:-1])
    except ValueError:
        return None
    return count * _TIMEFRAME_UNITS[text[-1]] if count > 0 else None


def pace_score(trades_per_month: object) -> float:
    """0-1, higher for strategies that trade less often (missing = 0)."""
    pace = _float(trades_per_month, -1.0)
    if pace < 0:
        return 0.0
    return 1.0 / (1.0 + pace / PACE_HALF_TRADES_PER_MONTH)


def timeframe_score(timeframe: object) -> float:
    """0-1: 15m and faster 0, 30m 0.4, 1h 0.7, 2h and slower 1 (unknown = 0)."""
    minutes = timeframe_minutes(timeframe)
    if minutes is None or minutes <= 15:
        return 0.0
    if minutes < 60:
        return 0.4
    if minutes < 120:
        return 0.7
    return 1.0


def cost_coverage(avg_trade: object, round_trip_cost: object = DEFAULT_ROUND_TRIP_COST) -> float | None:
    """Gross average trade as a multiple of the round-trip cost (None when unmeasured).

    Backtest trade returns are net of costs, so the gross move is the net average
    plus one round trip.
    """
    cost = _float(round_trip_cost, 0.0)
    if avg_trade is None or cost <= 0:
        return None
    net = _float(avg_trade, math.nan)
    if not math.isfinite(net):
        return None
    return (net + cost) / cost


def evidence_score(
    deflated_sharpe: object,
    robustness_points: object,
    oos_sharpe: object,
    breadth_verdict: object = None,
    *,
    trades_per_month: object = None,
    timeframe: object = None,
    avg_trade: object = None,
    round_trip_cost: object = DEFAULT_ROUND_TRIP_COST,
) -> float:
    """Rank of a door-passing strategy in the paper queue (higher goes first).

    PACE_WEIGHT x pace_score + TIMEFRAME_WEIGHT x timeframe_score +
    EVIDENCE_WEIGHT x the recorded evidence (0.4 x deflated Sharpe 0-1, 0.3 x
    robustness score scaled to 0-1, 0.3 x out-of-sample Sharpe squashed by
    tanh), plus the breadth verdict's BREADTH_RANK_BONUS, minus
    THIN_EDGE_PENALTY when the average trade covers less than MIN_COST_COVERAGE
    round trips. A missing component counts as zero.
    """
    dsr = min(max(_float(deflated_sharpe, 0.0), 0.0), 1.0)
    robustness = min(max(_float(robustness_points, 0.0) / 100.0, 0.0), 1.0)
    oos = max(math.tanh(_float(oos_sharpe, 0.0)), 0.0)
    evidence = 0.4 * dsr + 0.3 * robustness + 0.3 * oos
    breadth = BREADTH_RANK_BONUS.get(str(breadth_verdict or ""), 0.0)
    coverage = cost_coverage(avg_trade, round_trip_cost)
    thin = THIN_EDGE_PENALTY if coverage is not None and coverage < MIN_COST_COVERAGE else 0.0
    score = (
        PACE_WEIGHT * pace_score(trades_per_month)
        + TIMEFRAME_WEIGHT * timeframe_score(timeframe)
        + EVIDENCE_WEIGHT * evidence
        + breadth
        - thin
    )
    return round(score, 6)


def strategy_row(conn, strategy_id: str):
    return conn.execute(
        "SELECT id, name, type, runtime_type, params, symbol, timeframe, stage, status, metrics, "
        "deflated_sharpe FROM strategies WHERE id = ?",
        (strategy_id,),
    ).fetchone()


_PAPER_FIELDS = (
    "id", "name", "type", "runtime_type", "params", "metrics", "symbol", "timeframe", "stage",
    "stage_changed_at", "created_at", "status", "owner", "status_reason", "source_ref", "pinned_backtest_id",
)


def paper_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        f"SELECT {', '.join(_PAPER_FIELDS)} "
        "FROM strategies WHERE LOWER(TRIM(COALESCE(stage, ''))) IN ('paper', 'paper_trading')"
    ).fetchall()


def release_waiter(conn: sqlite3.Connection, strategy_id: str) -> None:
    """Release capacity rank only on an accepted transition or pending approval."""
    ensure_schema(conn)
    conn.execute("DELETE FROM paper_queue WHERE strategy_id = ?", (strategy_id,))


def occupied_slots(conn: sqlite3.Connection) -> int:
    return int(conn.execute(
        "SELECT COUNT(*) FROM strategies WHERE LOWER(TRIM(COALESCE(stage, ''))) IN ('paper', 'paper_trading')"
    ).fetchone()[0])


def capped(knobs: Mapping[str, Any]) -> bool:
    return any(knobs[key] for key in ("max_strategies", "max_per_market", "max_per_family"))


def _stale_cutoff() -> str:
    return (_now() - timedelta(days=_QUEUE_TTL_DAYS)).isoformat()


def defer_waiter(conn: sqlite3.Connection, entry: Mapping[str, Any], reason: str) -> None:
    """Keep the original age for revalidation without reserving a slot.

    A newer gate decision owns the rank. Do not edit a row restored or
    refreshed while this sweep evaluated the older evidence.
    """
    conn.execute(
        """UPDATE paper_queue SET kind = ?, reason = ?
           WHERE strategy_id = ? AND kind = ? AND updated_at = ? AND queued_at = ? AND score = ?""",
        (_KIND_RECHECK, reason, entry["strategy_id"], entry["kind"],
         entry["updated_at"], entry["queued_at"], entry["score"]),
    )


def _occupancy(
    conn: sqlite3.Connection, knobs: Mapping[str, Any], family_of: Callable[[Any], str],
) -> tuple[int, Counter[str], Counter[str]]:
    """No metrics or result files under the writer lock."""
    markets: Counter[str] = Counter()
    families: Counter[str] = Counter()
    # A full global pool rules out every incoming strategy. Reading and
    # classifying all incumbent parameter blobs cannot change that decision.
    if knobs["max_strategies"]:
        occupied = occupied_slots(conn)
        if occupied >= knobs["max_strategies"] or not (knobs["max_per_market"] or knobs["max_per_family"]):
            return occupied, markets, families
    elif not (knobs["max_per_market"] or knobs["max_per_family"]):
        return 0, markets, families
    fields = "symbol, type, runtime_type, name, params" if knobs["max_per_family"] else "symbol"
    rows = conn.execute(
        f"SELECT {fields} FROM strategies WHERE LOWER(TRIM(COALESCE(stage, ''))) IN ('paper', 'paper_trading')"
    )
    count = 0
    for row in rows:
        count += 1
        if knobs["max_per_market"]:
            markets[market_of(row["symbol"])] += 1
        if knobs["max_per_family"]:
            families[family_of(row)] += 1
    return count, markets, families


def _saturated(
    knobs: Mapping[str, Any], markets: Counter[str], families: Counter[str], market: str, family: str,
) -> bool:
    return bool(
        (market and knobs["max_per_market"] and markets[market] >= knobs["max_per_market"])
        or (family and knobs["max_per_family"] and families[family] >= knobs["max_per_family"])
    )


def _queue_position(
    conn: sqlite3.Connection, strategy_id: str, score: float, market: str, family: str,
    knobs: Mapping[str, Any], markets: Counter[str], families: Counter[str], *, full: bool,
) -> tuple[int, int, bool]:
    """Allocate the seats ahead of this applicant in displayed score and age order.

    A former diversity hold can compete as soon as its market frees up. A
    still-saturated market cannot reserve another market's place. Consider
    earlier offers together, so five waiters for one market take only one
    remaining market slot. A recheck must first pass the door again.
    """
    rows = conn.execute(
        """
        SELECT q.market, q.family, q.score > :score OR
               (q.score = :score AND (candidate.queued_at IS NULL OR
                (q.queued_at, q.strategy_id) < (candidate.queued_at, :sid))) AS ahead
        FROM paper_queue q JOIN strategies s ON s.id = q.strategy_id
        LEFT JOIN paper_queue candidate ON candidate.strategy_id = :sid
        WHERE LOWER(TRIM(COALESCE(s.stage, ''))) = 'gauntlet'
          AND q.kind IN ('capacity','diversity') AND q.strategy_id <> :sid
          AND julianday(q.updated_at) >= julianday(:cutoff)
          AND NOT EXISTS (SELECT 1 FROM approvals a WHERE a.target_type='strategy'
              AND a.target_id=q.strategy_id AND a.status IN ('pending_approval','pending'))
        ORDER BY q.score DESC, q.queued_at, q.strategy_id
        """,
        {"score": score, "sid": strategy_id, "cutoff": _stale_cutoff()},
    )
    position = waiting = 1
    offered_markets, offered_families = markets.copy(), families.copy()
    for entry in rows:
        if full:
            # Show raw queue rank until there is an actual seat to allocate.
            waiting += 1
            position += int(entry["ahead"])
            continue
        m, f = entry["market"], entry["family"]
        if _saturated(knobs, markets, families, m, f):
            continue
        waiting += 1
        if entry["ahead"] and not _saturated(knobs, offered_markets, offered_families, m, f):
            offered_markets[m] += 1
            offered_families[f] += 1
            position += 1
    return position, waiting, _saturated(knobs, offered_markets, offered_families, market, family)


# Bound the number of expensive gate evaluations and new approval requests.
# The next sweep continues with other applicants before retrying stale evidence.
MAX_OFFERS_PER_TICK = 25


def queue_offers(
    conn: sqlite3.Connection, knobs: Mapping[str, Any], family_of: Callable[[Any], str],
) -> tuple[int, list[dict[str, Any]]]:
    """Pick candidates for the next sweep. Only the stage writer grants a place."""
    cap = knobs["max_strategies"]
    free = MAX_OFFERS_PER_TICK
    if cap:
        occupied = occupied_slots(conn)
        if occupied >= cap:
            return 0, []
        # Outstanding operator decisions limit new requests. They do not
        # reserve capacity or change the final checks when approved.
        pending = conn.execute(
            """SELECT COUNT(DISTINCT a.target_id) FROM approvals a JOIN strategies s ON s.id=a.target_id
               WHERE a.target_type='strategy' AND a.approval_type='strategy_promotion_approval'
                 AND a.requested_status='paper' AND a.status IN ('pending_approval','pending')
                 AND LOWER(TRIM(s.stage))='gauntlet'"""
        ).fetchone()[0]
        free = min(free, cap - occupied - pending)
        if free <= 0:
            return 0, []
    if not conn.execute("SELECT 1 FROM paper_queue LIMIT 1").fetchone():
        return 0, []
    _, markets, families = _occupancy(conn, knobs, family_of)
    rows = conn.execute(
        """SELECT q.* FROM paper_queue q JOIN strategies s ON s.id=q.strategy_id
           WHERE LOWER(TRIM(s.stage))='gauntlet' AND julianday(q.updated_at) >= julianday(?)
             AND NOT EXISTS (SELECT 1 FROM approvals a WHERE a.target_type='strategy'
                 AND a.target_id=q.strategy_id AND a.status IN ('pending_approval','pending'))
           ORDER BY q.kind='recheck', q.score DESC, q.queued_at, q.strategy_id""",
        (_stale_cutoff(),),
    )
    offers = []
    for entry in rows:
        if _saturated(knobs, markets, families, entry["market"], entry["family"]):
            continue
        offers.append(dict(entry))
        if len(offers) >= MAX_OFFERS_PER_TICK:
            break
    return free, offers


def _record(conn, strategy_id: str, kind: str, score: float, market: str, family: str, reason: str) -> None:
    now = _now().isoformat()
    conn.execute(
        "INSERT INTO paper_queue (strategy_id, kind, score, market, family, reason, queued_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(strategy_id) DO UPDATE SET kind = excluded.kind, score = excluded.score, "
        "market = excluded.market, family = excluded.family, reason = excluded.reason, "
        "updated_at = excluded.updated_at",
        (strategy_id, kind, score, market, family, reason, now, now),
    )


def admission_reason(
    conn,
    strategy_id: str,
    knobs: Mapping[str, Any],
    *,
    family_of: Callable[[Any], str],
    score_of: Callable[[Any], float],
    record: bool = True,
    keep_place: bool = False,
) -> str | None:
    """None when a door-passing strategy may take a paper slot now, else why it waits.

    ``knobs`` is ``settings(config)``; ``family_of`` / ``score_of`` map a strategy
    row to its family and evidence rank. With ``record`` the decision is
    persisted: a waiting strategy is (re)queued with its rank, an admitted one
    leaves the queue. Preflight uses keep_place so only the stage writer can
    consume an earned slot. The returned text starts "Paper pool" and contains
    "waiting for a paper slot", which the gate maps to the non-merit
    ``paper_queue_full`` reason code.
    """
    cap = knobs["max_strategies"]
    if not capped(knobs):
        if record and not keep_place:
            release_waiter(conn, strategy_id)
        return None
    ensure_schema(conn)
    row = strategy_row(conn, strategy_id)
    if row is None:
        return None
    if str(row["stage"] or "").strip().lower() in _PAPER_STAGES:
        return None
    occupied, markets, families = _occupancy(conn, knobs, family_of)
    market = market_of(row["symbol"])
    family = family_of(row)
    score = score_of(row)

    reason: str | None = None
    kind = _KIND_CAPACITY
    if knobs["max_per_market"] and market:
        in_market = markets[market]
        if in_market >= knobs["max_per_market"]:
            kind = _KIND_DIVERSITY
            reason = (
                f"Paper pool diversity cap: {in_market} strategies already paper-trade {market} "
                f"(max {knobs['max_per_market']} per market) — waiting for a paper slot"
            )
    if reason is None and knobs["max_per_family"] and family:
        in_family = families[family]
        if in_family >= knobs["max_per_family"]:
            kind = _KIND_DIVERSITY
            reason = (
                f"Paper pool diversity cap: {in_family} '{family}' strategies already paper-trade "
                f"(max {knobs['max_per_family']} per family) — waiting for a paper slot"
            )
    if reason is None:
        position, waiting, reserved = _queue_position(
            conn, strategy_id, score, market, family, knobs, markets, families, full=bool(cap and occupied >= cap),
        )
        free = cap - occupied
        if cap and free <= 0:
            reason = (
                f"Paper pool full: {occupied}/{cap} strategies in paper — waiting for a paper slot "
                f"(queue position {position} of {waiting}, ranked by trade pace, timeframe and recorded evidence)"
            )
        elif reserved:
            kind = _KIND_DIVERSITY
            reason = (
                "Paper pool diversity cap: higher-ranked strategies are first for this market "
                "or family — waiting for a paper slot"
            )
        elif cap and position > free:
            reason = (
                f"Paper pool: {free} free slot(s) go to higher-ranked waiting strategies first — "
                f"waiting for a paper slot (queue position {position} of {waiting})"
            )
    if record:
        if reason is None:
            if not keep_place:
                conn.execute("DELETE FROM paper_queue WHERE strategy_id = ?", (strategy_id,))
        else:
            _record(conn, strategy_id, kind, score, market, family, reason)
    return reason


def queue_head(conn: sqlite3.Connection, limit: int) -> tuple[list[dict[str, Any]], int]:
    """Read the queue head and full depth in the same snapshot."""
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT q.*, COUNT(*) OVER () AS waiting FROM paper_queue q "
        "JOIN strategies s ON s.id = q.strategy_id "
        "WHERE LOWER(TRIM(COALESCE(s.stage, ''))) = 'gauntlet' "
        "AND julianday(q.updated_at) >= julianday(?) "
        "ORDER BY q.score DESC, q.queued_at ASC, q.strategy_id ASC LIMIT ?",
        (_stale_cutoff(), int(limit)),
    ).fetchall()
    waiting = int(rows[0]["waiting"]) if rows else 0
    queue = [dict(row) for row in rows]
    for entry in queue:
        del entry["waiting"]
    return queue, waiting


def queue_snapshot(conn: sqlite3.Connection, limit: int = 100) -> list[dict[str, Any]]:
    """Waiting strategies, best evidence first."""
    return queue_head(conn, limit)[0]


def prune_queue(conn) -> int:
    """Drop queue entries whose strategy left the gauntlet or that went stale."""
    ensure_schema(conn)
    cur = conn.execute(
        "DELETE FROM paper_queue WHERE strategy_id NOT IN "
        "(SELECT id FROM strategies WHERE LOWER(TRIM(COALESCE(stage, ''))) = 'gauntlet') "
        "OR julianday(updated_at) < julianday(?)",
        (_stale_cutoff(),),
    )
    return int(cur.rowcount or 0)


def pool_summary(
    knobs: Mapping[str, Any], in_paper: int, queue: list[dict[str, Any]], *, waiting: int | None = None,
) -> dict[str, Any]:
    """Occupancy, limits and the queue head, for the gate report and pipeline explain."""
    return {
        "in_paper": int(in_paper),
        "max_strategies": knobs["max_strategies"],
        "max_per_market": knobs["max_per_market"],
        "max_per_family": knobs["max_per_family"],
        "waiting": len(queue) if waiting is None else waiting,
        "queue": queue,
        "retirement": {key: value for key, value in knobs.items() if key.startswith("retire_")},
    }


def parse_ts(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _max_drawdown(pnls: list[float]) -> float:
    equity = peak = 1.0
    worst = 0.0
    for pnl in pnls:
        equity *= 1.0 + pnl
        peak = max(peak, equity)
        if peak > 0:
            worst = max(worst, 1.0 - equity / peak)
    return worst


def retirement_reason(
    pnls: list[float],
    *,
    knobs: Mapping[str, Any],
    days_idle: float | None,
    has_open_trade: bool,
    sequential_state: str | None = None,
    sequential_reason: str = "",
    expected_gap_days: float | None = None,
) -> tuple[str, str] | None:
    """(code, detail) when a paper strategy's forward record retires it, else None. Pure.

    ``expected_gap_days`` is the strategy's average gap between backtest trades: the
    idle limit stretches to ``IDLE_GAP_MULTIPLE`` of it, so a strategy that trades
    once a month is not retired for an ordinary quiet spell.
    """
    n = len(pnls)
    if n >= knobs["retire_min_trades"] and n >= 2:
        avg = mean(pnls)
        sd = stdev(pnls)
        t_stat = avg / (sd / math.sqrt(n)) if sd > 0 else (-math.inf if avg < 0 else 0.0)
        if avg < 0 and t_stat < knobs["retire_max_t_stat"]:
            return "losing", f"{n} forward trades, mean {avg:+.4f}, t {t_stat:.2f} below {knobs['retire_max_t_stat']:.2f}"
    if knobs["retire_max_drawdown_pct"] > 0 and pnls:
        drawdown = _max_drawdown(pnls)
        if drawdown >= knobs["retire_max_drawdown_pct"]:
            return "drawdown", f"forward drawdown {drawdown:.1%} reached {knobs['retire_max_drawdown_pct']:.0%}"
    if knobs["retire_on_sequential_fail"] and sequential_state == "fail":
        return "sequential_fail", sequential_reason or "forward trades contradict the backtest"
    idle_limit = idle_limit_days(knobs["retire_idle_days"], expected_gap_days)
    if idle_limit and not has_open_trade and days_idle is not None and days_idle >= idle_limit:
        return "idle", f"no trade for {int(days_idle)} days (limit {idle_limit})"
    return None


# A slow strategy may sit this many of its own average trade gaps without a trade
# before it counts as idle: a monthly trader goes 60 days quiet ~14% of the time.
IDLE_GAP_MULTIPLE = 3.0


def idle_limit_days(base_days: int, expected_gap_days: float | None) -> int:
    """Days without a trade before retirement: the setting, or longer for a slow strategy (0 = never)."""
    if not base_days:
        return 0
    gap = expected_gap_days if expected_gap_days is not None and math.isfinite(expected_gap_days) else 0.0
    return max(int(base_days), int(math.ceil(max(0.0, gap) * IDLE_GAP_MULTIPLE)))


def expected_trade_gap_days(trades: float | None, span_days: float | None) -> float | None:
    """Average days between trades over a backtest window, or None when unmeasured."""
    if not trades or trades <= 0 or not span_days or span_days <= 0:
        return None
    return float(span_days) / float(trades)


_LEDGER_OWNER = "(strategy_id = :sid OR (strategy = :sid AND COALESCE(strategy_id, '') = ''))"


def retirement_settings(conn: sqlite3.Connection) -> tuple[dict, str]:
    """Read the persisted rules and their version together, without repairing KV inside a writer."""
    pipeline, holdout = conn.execute(
        """SELECT (SELECT value FROM kv WHERE key='forven:pipeline_thresholds'),
                  (SELECT CASE WHEN json_valid(value)
                               THEN json_extract(value, '$.research_settings.research_holdout') ELSE value END
                   FROM kv WHERE key='forven:settings')"""
    ).fetchone()
    return json.loads(pipeline or "{}"), hashlib.sha256(repr((pipeline, holdout)).encode()).hexdigest()


def retirement_version(
    conn: sqlite3.Connection, row: sqlite3.Row, rules: str, *, approved_since: datetime | None = None,
) -> str | None:
    """Bind the paper stay and its ledger before reading any performance evidence.

    Repeat under the lifecycle writer. Read only this strategy's indexed
    rows, including opens from earlier stays. No artifact I/O or gate reruns.
    """
    from forven.multi_coin import kv_key
    from forven.probation_rules import STATE_DEMOTED

    sid = row["id"]
    if (str(row["stage"]).strip().lower() not in _PAPER_STAGES
            or str(row["status"]).strip().lower() not in _PAPER_STAGES
            or str(row["owner"]).strip().lower() == "system"):
        return None
    probation = conn.execute("SELECT state FROM strategy_probation WHERE strategy_id=?", (sid,)).fetchone()
    if probation and probation["state"] != STATE_DEMOTED:
        return None
    digest = hashlib.sha256(rules.encode())
    digest.update(repr(tuple(row[key] for key in _PAPER_FIELDS)).encode())
    # An operator can create and decide a request during the same sweep.
    for approval in conn.execute(
        """SELECT id, approval_type, requested_status, status, owner, updated_at, decided_at
           FROM approvals WHERE target_type='strategy' AND target_id=? ORDER BY id""", (sid,),
    ):
        status = str(approval["status"]).strip().lower()
        if status in {"pending_approval", "pending", "running"}:
            return None
        if approved_since and status == "approved" and approval["approval_type"] == "strategy_promotion_approval":
            # Approval commits before its promotion does. The reader screens
            # recent decisions and the writer catches any change to the row.
            decision = parse_ts(approval["decided_at"] or approval["updated_at"])
            if decision is None or decision >= approved_since:
                return None
        digest.update(repr(tuple(approval)).encode())
    # A same-second re-entry can have identical fields but a different
    # admission. Also cover an in-place correction or a paper-only replay.
    for event in conn.execute(
        """SELECT id, from_state, to_state, actor, details_json, created_at FROM strategy_events
           WHERE id IN (
              (SELECT MAX(id) FROM strategy_events WHERE strategy_id=? AND from_state IS NOT to_state),
              (SELECT MAX(id) FROM strategy_events WHERE strategy_id=? AND actor='paper_engine_revalidation')
           ) ORDER BY id""", (sid, sid),
    ):
        digest.update(repr(tuple(event)).encode())
        if event["to_state"] == "paper" and event["from_state"] in {"live_graduated", "deployed", "live"}:
            # Demotions can inherit an earlier operator-accepted baseline.
            from forven.strategies.execution_contract import accepted_execution

            digest.update(repr(accepted_execution(conn, sid, include_paper_recheck=True)).encode())
    coins = conn.execute("SELECT value FROM kv WHERE key=?", (kv_key(sid),)).fetchone()
    digest.update(repr(coins[0] if coins else None).encode())
    since = row["stage_changed_at"] or row["created_at"]
    for trade in conn.execute(
        f"""SELECT rowid, * FROM trades WHERE {_LEDGER_OWNER}
            AND LOWER(execution_type) LIKE 'paper%'
            AND (UPPER(status)='OPEN' OR datetime(:since) IS NULL OR datetime(closed_at) IS NULL
                 OR datetime(closed_at)>=datetime(:since) OR datetime(opened_at)>=datetime(:since))
            ORDER BY rowid""", {"sid": sid, "since": since},
    ):
        digest.update(repr(tuple(trade)).encode())
    return digest.hexdigest()


def retirement_holdout_version(conn: sqlite3.Connection, strategy_id: str) -> str:
    """Only an unchanged recorded failure may retire the book for a held-back test."""
    digest = hashlib.sha256()
    for result in conn.execute(
        """SELECT b.result_id, b.metrics_json, b.config_json, b.symbol, b.timeframe, b.created_at, b.deleted_at,
                  EXISTS (SELECT 1 FROM backtest_result_trash t WHERE t.result_id=b.result_id)
           FROM backtest_results b WHERE b.strategy_id=? AND +b.result_type='holdout' ORDER BY b.rowid""",
        (strategy_id,),
    ):
        digest.update(repr(tuple(result)).encode())
    return digest.hexdigest()


def retirement_robustness_version(conn: sqlite3.Connection, strategy_id: str) -> str:
    """Only unchanged current robustness evidence may retire the book for a robustness failure."""
    digest = hashlib.sha256()
    for result in conn.execute(
        """SELECT b.result_id, b.result_type, b.metrics_json, b.config_json, b.symbol, b.timeframe,
                  b.created_at, b.deleted_at,
                  EXISTS (SELECT 1 FROM backtest_result_trash t WHERE t.result_id=b.result_id)
           FROM backtest_results b
           WHERE b.strategy_id=?
             AND LOWER(TRIM(b.result_type)) IN (
                 'cost_stress', 'param_jitter', 'parameter_jitter',
                 'monte_carlo', 'walk_forward', 'regime_split'
             )
           ORDER BY b.rowid""",
        (strategy_id,),
    ):
        digest.update(repr(tuple(result)).encode())
    return digest.hexdigest()


def retirement_reference(conn: sqlite3.Connection, strategy_id: str, *, result_id: str | None = None,
                         measured: sqlite3.Row | None = None) -> str:
    """Bind the actual reference. Only legacy sequential checks use the latest visible report."""
    from forven.transition_evidence import VISIBLE_BASELINE_SQL

    if measured is None:
        measured = conn.execute(
            f"""SELECT result_id, metrics_json, config_json, symbol, timeframe, start_date, end_date, created_at
                FROM backtest_results br WHERE br.strategy_id=? AND (? IS NULL OR br.result_id=?)
                  AND {VISIBLE_BASELINE_SQL}
                ORDER BY julianday(br.created_at) DESC, br.created_at DESC, br.rowid DESC LIMIT 1""",
            (strategy_id, result_id, result_id),
        ).fetchone()
    keys = ("result_id", "metrics_json", "config_json", "symbol", "timeframe", "start_date", "end_date", "created_at")
    values = tuple(measured[key] for key in keys) if measured else None
    return hashlib.sha256(repr(values).encode()).hexdigest()


def retirement_current(conn: sqlite3.Connection, row: sqlite3.Row, evidence: dict) -> bool:
    """Verify only the inputs used by the selected retirement rule, under the lifecycle lock."""
    review = evidence["retirement_review"]
    _, rules = retirement_settings(conn)
    if not review.get("version") or review["version"] != retirement_version(conn, row, rules):
        return False
    code = str(evidence.get("reason_code") or "").removeprefix("paper_retired:")
    if retirement_position_held(conn, row["id"], code):
        return False
    if code == "idle" and idle_scan_held(conn, row["id"], row["stage_changed_at"]):
        return False
    if code == "idle" and "resumed" in review:
        resumed = parse_ts(review["resumed"])
        if not resumed or not replay_scan_quiet(conn, row, resumed, _now()):
            return False
    if code == "holdout_fail":
        return review.get("holdout") == retirement_holdout_version(conn, row["id"])
    if code == "robustness_fail":
        return review.get("robustness") == retirement_robustness_version(conn, row["id"])
    if "reference" in review:
        return review["reference"] == retirement_reference(conn, row["id"], result_id=review.get("result_id"))
    return True


def retirement_position_held(conn: sqlite3.Connection, strategy_id: str, code: str) -> bool:
    """Preserve normal exits and never strand a reservation or real position.

    Only actual loss controls may use the terminal paper-close hook. Match
    its exact supported ledger rows, including the legacy empty-ID fallback.
    """
    stop = code in {"losing", "drawdown"}
    managed = "status='OPEN' AND LOWER(COALESCE(execution_type,'')) IN ('paper','paper_challenger')"
    return conn.execute(
        f"""SELECT 1 FROM trades WHERE {_LEDGER_OWNER} AND UPPER(TRIM(status))='OPEN'
                AND NOT (:stop AND {managed})
            UNION ALL
            SELECT 1 FROM portfolio_positions p WHERE {_LEDGER_OWNER}
                AND NOT (:stop AND LOWER(COALESCE(p.execution_type,'')) IN ('paper','paper_challenger')
                        AND EXISTS (SELECT 1 FROM trades WHERE id=p.trade_id AND {_LEDGER_OWNER} AND {managed}))
            LIMIT 1""",
        {"sid": strategy_id, "stop": stop},
    ).fetchone() is not None


def idle_scan_held(conn: sqlite3.Connection, strategy_id: str, since: str | None) -> bool:
    """A skipped evaluation cannot establish that an executable strategy was quiet."""
    latest = conn.execute(
        """SELECT ts, signal_type, block_reason FROM scanner_signal_results
           WHERE strategy_id=? ORDER BY ts DESC, id DESC LIMIT 1""", (strategy_id,),
    ).fetchone()
    if not latest or latest["signal_type"] != "evaluate" or latest["block_reason"] in (None, "", "no_signal"):
        return False
    started, seen = parse_ts(since), parse_ts(latest["ts"])
    return not started or not seen or seen >= started


def replay_scan_quiet(conn: sqlite3.Connection, row: sqlite3.Row, resumed: datetime, now: datetime) -> bool:
    """Require a recent successful home-market evaluation after the engine hold.

    A recheck can pass while the scanner is still offline. Silence before it
    resumes cannot tell us that the strategy had a chance to trade.
    """
    home = market_of(row["symbol"]).split("/")[0]
    interval = timeframe_minutes(row["timeframe"])
    if not home or not interval or not math.isfinite(interval):
        return False
    last = conn.execute(
        """SELECT ts, signal_type, block_reason FROM scanner_signal_results
           WHERE strategy_id=? AND UPPER(symbol) IN (?, ?) ORDER BY ts DESC, id DESC LIMIT 1""",
        (row["id"], home, market_of(row["symbol"])),
    ).fetchone()
    if not last or last["signal_type"] != "evaluate" or last["block_reason"] != "no_signal":
        return False
    at = parse_ts(last["ts"])
    # At least one day for intraday markets, two candles on slower intervals.
    return bool(at and resumed <= at <= now and (now - at).total_seconds() <= max(86400, 120 * interval))


def trade_activity(conn: sqlite3.Connection, strategy_id: str, since: str | None) -> tuple[bool, str | None]:
    """Retain every open position, but measure activity on real paper evidence."""
    from forven.transition_evidence import PAPER_FORWARD_SQL

    # Retain open positions even when they predate the current paper stint or
    # use the legacy empty-ID fallback. Only closed activity is windowed.
    where_since = ""
    if since:
        where_since = " AND datetime(COALESCE(closed_at, opened_at, created_at)) >= datetime(:since)"
    row = conn.execute(
        "SELECT COALESCE(closed_at, opened_at, created_at) AS last_at FROM trades "
        f"WHERE {_LEDGER_OWNER} "
        "AND LOWER(COALESCE(execution_type, '')) LIKE 'paper%' "
        f"AND {PAPER_FORWARD_SQL}{where_since} ORDER BY julianday(last_at) DESC, rowid DESC LIMIT 1",
        {"sid": strategy_id, "since": since},
    ).fetchone()
    return retirement_position_held(conn, strategy_id, "idle"), row["last_at"] if row else None


def readmit_candidates(conn, *, days: int = 30, limit: int = 100) -> list[dict[str, Any]]:
    """Recent archives whose last gauntlet->paper rejection the research door no longer blocks on.

    A report only: nothing is re-queued until the operator runs ``requeue``.
    """
    cutoff = (_now() - timedelta(days=int(days))).isoformat()
    rows = conn.execute(
        """
        SELECT s.id, s.symbol, s.timeframe, s.stage_changed_at, g.reason_code, g.reason_text
        FROM strategies s
        JOIN gate_rejections g ON g.id = (
            SELECT id FROM gate_rejections WHERE strategy_id = s.id AND gate = 'gauntlet'
            ORDER BY datetime(created_at) DESC, id DESC LIMIT 1
        )
        WHERE LOWER(TRIM(COALESCE(s.stage, ''))) = 'archived'
          AND datetime(s.stage_changed_at) >= datetime(?)
          AND COALESCE(s.status_reason, '') NOT LIKE 'untestable:%'
        ORDER BY datetime(s.stage_changed_at) DESC
        """,
        (cutoff,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        code = str(row["reason_code"] or "")
        # This measured failure still blocks the research door. The legacy
        # text matcher below also matches the words "walk-forward".
        if code == "wfa_both_reject":
            continue
        text = str(row["reason_text"] or "").lower()
        if code in _RECORD_ONLY_REASON_CODES or any(marker in text for marker in _RECORD_ONLY_TEXT):
            out.append({
                "strategy_id": row["id"],
                "symbol": row["symbol"],
                "timeframe": row["timeframe"],
                "archived_at": row["stage_changed_at"],
                "last_rejection_code": code,
                "last_rejection": row["reason_text"],
            })
            if len(out) >= int(limit):
                break
    return out


# Breadth readings that show the rule working on several other coins: general
# (most other coins made money) or mixed (some did). home_only and too_few do not.
PORT_VERDICTS = frozenset({"general", "mixed"})
PORT_ACTOR = "paper_auto_port"
PORT_KV_PREFIX = "forven:paper_ports:"


def port_coins(breadth_state: Mapping[str, Any] | None, max_ports: int) -> list[str]:
    """Coins to port a paper strategy's frozen rule to, best Sharpe first.

    Needs a finished, current breadth result reading ``general`` or ``mixed``.
    A coin qualifies when the rule traded there and made money in the test; the
    home coin never does (the strategy already trades it).
    """
    state = breadth_state if isinstance(breadth_state, Mapping) else {}
    if state.get("status") != "done" or state.get("stale") or max_ports <= 0:
        return []
    summary = state.get("summary") if isinstance(state.get("summary"), Mapping) else {}
    if str(summary.get("verdict") or "") not in PORT_VERDICTS:
        return []
    home = str(state.get("home") or summary.get("home") or "").strip().upper()
    winners: list[tuple[float, str]] = []
    for row in state.get("rows") or []:
        if not isinstance(row, Mapping) or row.get("error"):
            continue
        asset = str(row.get("asset") or "").strip().upper()
        if not asset or asset == home:
            continue
        try:
            trades = int(row.get("trades") or 0)
            ret = float(row.get("return_pct"))
        except (TypeError, ValueError):
            continue
        if trades <= 0 or not math.isfinite(ret) or ret <= 0:
            continue
        try:
            sharpe = float(row.get("sharpe"))
            sharpe = sharpe if math.isfinite(sharpe) else -math.inf
        except (TypeError, ValueError):
            sharpe = -math.inf
        winners.append((sharpe, asset))
    winners.sort(key=lambda item: (-item[0], item[1]))
    return [asset for _sharpe, asset in winners][: int(max_ports)]
