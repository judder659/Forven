"""Non-authoritative scanner instrumentation, scoped to one serial live pass.

Only whitelist values are copied. Every hook is best effort: a telemetry failure
may create a coverage gap, never a new trade, retry or suppressed exit.
"""

from __future__ import annotations

import logging
import re
import time
from collections import Counter
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from typing import Any

from forven.portfolio import book, ledger, scanner_reporting
from forven.portfolio.execution import clean_receipt, latest_quote
from forven.portfolio.models import identity
from forven.portfolio.pool_receipts import reporting_stages
from forven.portfolio.sizing import decimal, fmt

Connection = Callable[[float], AbstractContextManager[sqlite3.Connection]]
log = logging.getLogger(__name__)
_current: ContextVar[Capture | None] = ContextVar("portfolio_capture", default=None)


def _ms() -> int:
    return time.time_ns() // 1_000_000


def _label(raw: object, default: str = "unknown") -> str:
    value = str(raw or "")
    return (
        value
        if re.fullmatch(r"[A-Za-z0-9_.:/+@-]{1,128}", value)
        and not value.startswith("0x")
        else default
    )


def _bar_ms(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int) and 1_000_000_000_000 <= value < 253402300799999:
        return value
    if isinstance(value, str) and value.isdigit():
        return _bar_ms(int(value))
    return book.timestamp(value)


def _number(value: object) -> str | None:
    try:
        return fmt(decimal(value))
    except ValueError:
        return None


class Capture:
    def __init__(
        self, expected: set[str], rows: list[dict], connect: Connection
    ) -> None:
        self.connect = connect

        self.at = _ms()
        self.started = time.monotonic_ns()
        self.expected = sorted(_label(s) for s in expected)
        self.candidates: dict[str, dict] = {}
        self.latest: dict[tuple[str, str, str], dict] = {}
        self.reports: dict[str, dict] = {}
        self.stress_holds: dict[str, str] = {}
        self.signals = {}
        self.evaluations: dict[str, int] = {}
        for row in rows:
            strategy, source = row.get("strategy") or {}, row.get("signal") or {}
            key = _label(row.get("strategy_id"))
            evaluation = row.get("evaluation_result_id") or (row.get("signal_result_ids") or {}).get("entry")
            if type(evaluation) is int and evaluation > 0:
                self.evaluations[key] = evaluation
            self.signals[key] = {
                "asset": _label(strategy.get("asset")),
                "price": _number(source.get("price")),
                "entry": bool(source.get("entry_signal")),
                "exit": bool(source.get("exit_signal")),
                "bar": _label(source.get("bar_time")),
                "side": _label(source.get("direction")),
            }
        with self.connect(0.025) as conn:
            conn.execute("BEGIN")
            self.snapshot = book.read(conn, now_ms=self.at)
            current = reporting_stages(conn, set(self.expected))
            if current is not None:
                self.stages = current
            else:
                stages = conn.execute(
                    "SELECT strategy_id,state,size_pct FROM strategy_probation WHERE state IN ('active','graduated','paused')"
                )
                self.stages = {
                    r[0]: (_label(r[1]), _number(r[2])) for r in stages if r[0] in expected
                }
        self.scope = identity(self.snapshot["scope"])
        self.batch_id = identity(
            "scan", self.scope, self.at, self.expected, self.snapshot["snapshot_id"]
        )

    def candidate(
        self,
        sid: str,
        strat: dict,
        asset: str,
        side: str,
        bar: object,
        position: dict,
        reference: object,
        capital: object,
        leverage: object,
        engine: str,
    ) -> None:
        sid, asset, side = _label(sid), _label(asset), _label(side)
        bar_label = _label(bar)
        if bar_label == "unknown":
            bar_label = self.signals.get(sid, {}).get("bar", "unknown")
        tf = _label(strat.get("timeframe"))
        key = identity(self.scope, "scanner", sid, asset, side, tf, bar_label, 0)
        state, size = self.stages.get(sid, ("unknown", None))
        stage = "probation" if state in {"active", "paused"} else state
        contract = strat.get("execution_contract") or {}
        controls = (
            contract.get("execution_controls")
            or (strat.get("params") or {}).get("execution_profile")
            or {}
        )
        from forven.venue_observations import context

        known = _ms()
        row = self.candidates.setdefault(
            key,
            {
                "decision_id": identity(self.batch_id, key),
                "batch_id": self.batch_id,
                "intent_id": key,
                "snapshot_id": self.snapshot["snapshot_id"],
                "mode": "observe",
                "source": "scanner",
                "strategy_id": sid,
                "asset": asset,
                "side": side,
                "stage": stage,
                "stage_pct": size,
                "family": _label(strat.get("family_type") or strat.get("type")),
                "result_revision": _label(contract.get("result_id")),
                "timeframe": tf,
                "bar": bar_label,
                "bar_ms": _bar_ms(bar),
                "known_ms": known,
                "venue_context": context(self.snapshot["scope"]["network"], asset, known),
                "first_quote": latest_quote(
                    self.snapshot["scope"]["network"], asset, known
                ),
                "engine": engine,
                "reference_usd": _number(capital),
                "raw_price": _number(reference),
                "leverage": _number(leverage),
                "original_stop": _number(
                    position.get("stop_price", position.get("stop_loss"))
                ),
                "original_target": _number(
                    position.get("target_price", position.get("take_profit"))
                ),
                "raw_fraction": _number(position.get("size_fraction")),
                "sizing_mode": _label(controls.get("sizing_mode")),
                "sizing_inputs": {
                    key: _number(controls.get(key))
                    for key in (
                        "fixed_size",
                        "risk_per_trade",
                        "atr_stop_multiplier",
                        "stop_loss_pct",
                        "kelly_multiplier",
                    )
                    if key in controls
                },
                "outcome": "observed",
                "reasons": [],
                "approved_units": None,
                "competitor_ids": [],
            },
        )
        self.latest[sid, asset, side] = row

    def sized(
        self,
        sid: str,
        asset: str,
        side: str,
        full_units: float,
        units: float,
        price: float,
        stop: float | None,
        step: float | None,
        rounded: float | None,
        reason: str | None,
        worst: float | None = None,
        upper: float | None = None,
        bounded: float | None = None,
    ) -> None:
        from forven.portfolio.sizing import floor_lots, minimum_units, positive

        row = self.latest.get((sid, asset, side))
        if not row:
            return
        stage = decimal(row["stage_pct"]) / 100 if row.get("stage_pct") else None
        if stage is not None and not 0 < stage <= 1:
            stage = None
        decided = _ms()
        row.update(
            full_units=_number(full_units),
            stage_units=fmt(decimal(full_units) * stage) if stage else None,
            authorized_units=_number(units),
            reference_price=_number(price),
            worst_price=_number(worst),
            upper_price=_number(upper),
            rounded_stop=_number(stop),
            rounded_units=_number(rounded),
            step=_number(step),
            decision_ms=decided,
            decision_quote=latest_quote(
                self.snapshot["scope"]["network"], asset, decided
            ),
        )
        if reason:
            code = _label(reason.split(":")[0])
            skipped = code in {"below_minimum", "zero_after_rounding"}
            row.update(outcome="skipped" if skipped else "held", reasons=[code])
            if not skipped:
                return
        limit = positive(worst if worst is not None else price)
        if step:
            row["minimum_units"] = fmt(
                minimum_units(decimal(10), min(positive(price), limit), positive(step))
            )
        # A skipped order has no submitted quantity. Keep its actual
        # downward-rounded limit so the receipt can explain the deficit.
        if step and bounded is not None:
            full = positive(full_units)
            fitted = floor_lots(min(full, decimal(bounded)), positive(step))
            minimum = positive(row["minimum_units"])
            stage_size = decimal(row["stage_units"]) if stage else None
            check = (
                "fits"
                if fitted >= minimum
                else "full_short"
                if full < minimum
                else "stage_short"
                if stage_size is not None and stage_size < minimum
                else "bound_short"
                if stage_size is not None
                else "unknown_short"
            )
            row.update(
                lot_check=check,
                fitted_units=fmt(fitted),
                minimum_gap_units=fmt(max(decimal(0), minimum - fitted)),
            )
        if stop:
            risk = abs(limit - positive(stop))
            row["full_risk_usd"] = fmt(risk * decimal(full_units))
            if row.get("fitted_units") is not None:
                row["fitted_risk_usd"] = fmt(risk * decimal(row["fitted_units"]))
                row["minimum_gap_usd"] = fmt(risk * decimal(row["minimum_gap_units"]))
            row["risk_usd"] = fmt(risk * decimal(rounded)) if rounded else None
            row["stage_risk_usd"] = (
                fmt(risk * decimal(row["stage_units"])) if stage else None
            )
            row["minimum_risk_usd"] = (
                fmt(risk * decimal(row["minimum_units"])) if step else None
            )

    def trade(self, sid: str, asset: str, side: str, signal: dict) -> None:
        row = self.latest.get((sid, asset, side))
        if row:
            signal.update(
                portfolio_decision_id=row["decision_id"],
                portfolio_stage=row["stage"],
                portfolio_family=row["family"],
                portfolio_network=self.snapshot["scope"]["network"],
            )

    def submitted(self, sid: str, asset: str, side: str, trade_id: str) -> None:
        row = self.latest.get((sid, asset, side))
        if row:
            row.update(
                trade_id=trade_id, outcome="pending", reasons=["submission_unknown"]
            )

    def report(self, sid: str, diagnostic: dict, actions: list[str]) -> None:
        failure = diagnostic.get("execution_decision") in {
            "failed",
            "kernel_skip_transient",
            "kernel_impure_refused",
        }
        candidates = [r for r in self.candidates.values() if r["strategy_id"] == sid]
        texts = " ".join(str(action) for action in actions).lower()
        reason = next(
            (
                word
                for text, word in (
                    ("stale", "stale_signal"),
                    ("slot", "slot_full"),
                    ("halt", "trading_halted"),
                    ("account equity", "equity_unavailable"),
                    ("volume", "liquidity"),
                    ("ceiling", "strategy_cap"),
                    ("portfolio budget", "portfolio_budget"),
                    ("stop", "protection_unknown"),
                    ("regime", "regime_gate"),
                    ("probation", "probation_hold"),
                    ("failed", "execution_failed"),
                )
                if text in texts
            ),
            "existing_gate",
        )
        held = bool(
            diagnostic.get("blocked_reason")
            or diagnostic.get("reason")
            or any(flag in texts for flag in ("blocked", "skipped", "held", "failed"))
        )
        if held and not failure and len(candidates) == 1:
            # Only allow the fixed message and two dollar values into the
            # observer index. Never copy arbitrary scanner text or credentials.
            stress = re.search(
                r"shared pool: total open risk under stress \$\d{1,15}\.\d{2} exceeds \$\d{1,15}\.\d{2}(?!\d)",
                " ".join(str(s or "") for s in [*actions, diagnostic.get("blocked_reason"), diagnostic.get("reason")]),
            )
            if stress:
                reason = "portfolio_budget"
                self.stress_holds[candidates[0]["decision_id"]] = stress.group(0)
        for row in candidates:
            if row["outcome"] == "observed" and (failure or held):
                row.update(
                    outcome="held", reasons=["evaluation_failed" if failure else reason]
                )
        self.reports[_label(sid)] = {
            "outcome": "failed"
            if failure
            else "candidates"
            if candidates
            else "ineligible"
            if held
            else "no_signal",
            "reason": reason if held else None,
            "exits": [_label(key) for key in diagnostic.get("exit_trade_ids") or ()],
        }

    def finish(self) -> None:
        from forven.trade_payload import parse_trade_signal_data

        missing = sorted(set(self.expected) - self.reports.keys())
        failed = sorted(
            key for key, report in self.reports.items() if report["outcome"] == "failed"
        )
        received = len(self.reports)
        from forven.venue_observations import depth

        candidates = list(self.candidates.values())
        for item in candidates:
            # Never wait for a quote or substitute a later quote for the decision.
            at = _ms()
            quote = latest_quote(self.snapshot["scope"]["network"], item["asset"], at)
            item["depth"] = depth(item)
            item["scan_end_ms"] = at
            item["delayed_quote"] = quote if quote and quote["at_ms"] > item["known_ms"] else None
        with self.connect(0.025) as conn:
            # These are point-in-time observations only. Never reserve the
            # SQLite writer while reading trade evidence or serializing it.
            conn.execute("BEGIN")
            for item in candidates:
                if not item.get("trade_id"):
                    continue
                trade = conn.execute(
                    "SELECT status,fill_entry_price,size,signal_data FROM trades WHERE id=? AND execution_type='live'",
                    (item["trade_id"],),
                ).fetchone()
                if not trade:
                    continue
                sd = parse_trade_signal_data(trade["signal_data"])
                if sd.get("portfolio_decision_id") != item["decision_id"]:
                    continue
                if trade["status"] == "FAILED":
                    item.update(outcome="held", reasons=["entry_refused"])
                elif trade["fill_entry_price"] and not sd.get("pending_open_reconcile"):
                    item.update(
                        outcome="filled",
                        reasons=[],
                        filled_units=_number(trade["size"]),
                        fill_price=_number(trade["fill_entry_price"]),
                    )
                item["approved_units"] = item.get("rounded_units")
                item["execution"] = clean_receipt(
                    {
                        **(clean_receipt(sd.get("portfolio_execution")) or {}),
                        "first_quote": item.get("first_quote"),
                        "decision_quote": item.get("decision_quote"),
                    }
                )
        complete = not missing and not failed and received == len(self.expected)
        from forven.portfolio.ownership import configured
        from forven.portfolio import pool_observation

        comparison = None
        try:
            if configured() == "compare":
                comparison = pool_observation.compare(
                    self.scope, self.batch_id, self.at, complete, candidates, tuple(self.expected)
                )
        except (ValueError, TypeError, ArithmeticError):
            log.warning("Pool comparison inputs unavailable", exc_info=True)
        prepared = ledger.prepare_batch(
            batch_id=self.batch_id,
            snapshot_id=self.snapshot["snapshot_id"],
            scope=self.scope,
            mode="observe",
            run_id="scanner",
            revision=None,
            as_of_ms=self.at,
            complete=complete,
            expected=len(self.expected),
            received=received,
            inputs={
                "snapshot": self.snapshot,
                "expected": self.expected,
                "signals": self.signals,
                "members": self.reports,
            },
            summary={
                "scope": self.snapshot["scope"],
                "missing": missing,
                "failed": failed,
                "duration_ms": (time.monotonic_ns() - self.started) // 1_000_000,
                "counts": dict(Counter(item["outcome"] for item in candidates)),
                "reasons": [] if complete else ["batch_incomplete"],
            },
            decisions=candidates,
        )
        with self.connect(0.025) as conn:
            conn.execute("BEGIN IMMEDIATE")
            ledger.write_batch(conn, prepared)
            scanner_reporting.record(conn, self.at, candidates, self.evaluations, self.stress_holds)
        if comparison is not None:
            # A failed shadow write must never roll back the incumbent ledger.
            with self.connect(0.025) as conn:
                conn.execute("BEGIN IMMEDIATE")
                pool_observation.persist(conn, comparison)


def note(method: str, *args: Any) -> None:
    capture = _current.get()
    if capture is not None:
        try:
            getattr(capture, method)(*args)
        except Exception:
            log.warning(
                "Portfolio observation unavailable for %s", method, exc_info=True
            )


@contextmanager
def observe(
    expected: set[str], rows: list[dict], connect: Connection
) -> Iterator[None]:
    try:
        capture = Capture(expected, rows, connect)
    except Exception:
        log.warning(
            "Portfolio snapshot unavailable. Scanner retains ownership.", exc_info=True
        )
        capture = None
    token = _current.set(capture)
    try:
        yield
    finally:
        try:
            note("finish")
        finally:
            _current.reset(token)
