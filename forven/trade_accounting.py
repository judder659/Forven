"""Consistent dollar accounting for legacy live and kernel paper records."""

import math
import sqlite3
from datetime import datetime, timezone
from typing import Any

from forven.evidence_quality import SUSPECT_STOP_SQL
from forven.execution_results import COST_AMOUNT_FIELDS, UNRESOLVED_COST_FLAGS
from forven.trade_measurement import (
    MeasurementStatus as MeasurementStatus,
    ReportTotals as ReportTotals,
    measurement_status as measurement_status,
    report_totals as report_totals,
)
from forven.trade_payload import parse_trade_signal_data


def missing_reference_sql() -> str:
    """Honor unmeasured flags even when an older finalizer echoed a fill."""
    return """CASE WHEN json_valid(signal_data) THEN
        COALESCE(json_extract(signal_data, '$.entry_reference_unavailable'),0)
        OR COALESCE(json_extract(signal_data, '$.exit_reference_unavailable'),0)
        WHEN signal_data IS NULL OR signal_data='' THEN 0 ELSE 1 END"""


def round_trip_bps(trade: dict, *, lag: bool = False) -> float | None:
    """Require two measured, finite legs. Keep real zero measurements."""
    if trade.get("reference_missing"):
        return None
    info = parse_trade_signal_data(trade.get("signal_data"))
    if info.get("entry_reference_unavailable") or info.get("exit_reference_unavailable"):
        return None
    component = "lag_bps" if lag else "slippage_bps"
    entry, exit_ = trade.get(f"entry_{component}"), trade.get(f"exit_{component}")
    if type(entry) not in (float, int) or type(exit_) not in (float, int):
        return None
    total = float(entry) + float(exit_)
    return total if math.isfinite(total) else None


_SIGNAL_SQL = "CASE WHEN json_valid(signal_data) THEN signal_data ELSE '{}' END"
_MARGIN_SQL = (
    "ABS(COALESCE(fill_entry_price, entry_price, signal_entry_price, 0) * COALESCE(size, 0))"
    " / CASE WHEN COALESCE(leverage, 0) > 0 THEN leverage ELSE 1.0 END"
)


def gross_pnl_sql() -> str:
    """Return recorded price P&L. The paper kernel and fee-adjusted bots store net dollars."""
    return f"""CASE
        WHEN json_type({_SIGNAL_SQL}, '$.gross_pnl_usd') IN ('real', 'integer')
            THEN json_extract({_SIGNAL_SQL}, '$.gross_pnl_usd')
        WHEN json_extract({_SIGNAL_SQL}, '$.gross_pnl_usd') IS NOT NULL
          OR json_extract({_SIGNAL_SQL}, '$.pnl_is_equity_fraction') = 1 THEN NULL
        WHEN typeof(COALESCE(pnl_usd, pnl)) IN ('integer','real') THEN COALESCE(pnl_usd, pnl)
        END"""


def net_pnl_sql() -> str:
    """SQL expression over a trades row, using recorded costs without rewriting it.

    Kernel paper dollars already include fees, slippage and funding. Legacy/live
    net percentages are margin returns; their dollar field remains gross.
    This legacy expression falls back to gross dollars if no costs are present.
    Reporting callers use reported_trades_sql to reject that fallback.
    """
    sd = _SIGNAL_SQL
    gross = "COALESCE(pnl_usd, pnl)"
    margin = _MARGIN_SQL
    return f"""CASE
        WHEN json_extract({sd}, '$.gross_pnl_usd') IS NOT NULL
          OR json_extract({sd}, '$.pnl_is_equity_fraction') = 1 THEN {gross}
        WHEN net_pnl_pct IS NOT NULL AND ({margin}) > 0 THEN net_pnl_pct * ({margin})
        ELSE {gross} - COALESCE(fees_pct, 0) * ({margin})
          - COALESCE(json_extract({sd}, '$.funding_usd'), json_extract({sd}, '$.close_funding_usd'), 0)
        END"""


def _report_utc(stamp: object) -> str | None:
    """Canonical UTC including microseconds. SQLite rounds Julian days to milliseconds."""
    if not isinstance(stamp, str) or len(stamp) < 10:
        return None
    try:
        dt = datetime.fromisoformat(stamp)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, OverflowError):
        return None


def install_report_clock(conn: sqlite3.Connection) -> None:
    """Install the UTC clock and a fresh local receipt cache for this report."""
    from forven.probation_costs import report_receipt_reader

    conn.create_function("report_utc", 1, _report_utc, deterministic=True)
    conn.create_function("report_costs", 3, report_receipt_reader(conn))


def reported_trades_sql(
    fields: str, where: str, *, source: str = "trades", preserve_tests: bool = False, latest: str | None = None,
) -> str:
    """Project only measured closes for reports. All arguments are internal SQL fragments.

    The operational cost expression remains unchanged. Apply its result once
    per closed row, after the requested population filter. An unresolved
    execution or a gross-only fallback cannot yield a measured win or loss.
    """
    unresolved = " OR ".join(
        f"COALESCE(json_extract(info, '$.{flag}'), 0) != 0" for flag in UNRESOLVED_COST_FLAGS
    )
    # SQLite silently coerces text to zero in arithmetic and SUM. Check the
    # source types before adding individual legs or trusting a receipt.
    malformed_cost = " OR ".join(
        f"COALESCE(json_type(info, '$.{field}'), 'null') NOT IN ('integer','real','null') "
        f"OR ABS(COALESCE(json_extract(info, '$.{field}'), 0.0) * 1.0) >= 1e999"
        for field in COST_AMOUNT_FIELDS
    )
    test_signal = (
        "COALESCE(json_extract({info}, '$.paper_test_simulation'), 0) != 0 "
        "OR COALESCE(json_extract({info}, '$.forced_test_signal'), 0) != 0"
    )
    exclude_tests = "" if preserve_tests else f"WHERE NOT ({test_signal.format(info='info')})"
    if latest:
        # Only measure a page of fills, even when the desk has years of history.
        population = "" if preserve_tests else "AND NOT (" + test_signal.format(info=_SIGNAL_SQL) + ")"
        source = f"(SELECT * FROM {source} {where} {population} ORDER BY {latest} LIMIT ?)"
        where = ""
        exclude_tests = ""
    # OFFSET 0 prevents SQLite from duplicating expensive JSON expressions at every aggregate.
    return f"""
        WITH ledger AS (
          SELECT {fields}, UPPER(status) AS state, id AS ledger_id,
                 execution_type AS evidence_mode, direction AS evidence_side,
                 opened_at AS evidence_opened, closed_at AS evidence_closed,
                 COALESCE(fill_entry_price,entry_price) AS evidence_entry,
                 COALESCE(fill_exit_price,exit_price) AS evidence_exit,
                 COALESCE(strategy_id, strategy) AS ledger_owner, asset AS ledger_asset,
                 CASE WHEN signal_data IS NULL OR TRIM(signal_data) = '' THEN '{{}}'
                      WHEN json_valid(signal_data) THEN signal_data END AS info,
                 CASE WHEN UPPER(status)='CLOSED' THEN ({net_pnl_sql()}) END AS recorded,
                 ({gross_pnl_sql()}) AS raw_gross, ({_MARGIN_SQL}) AS margin, fees_pct, net_pnl_pct, leverage,
                 COALESCE(fill_entry_price, entry_price, signal_entry_price) AS basis_price, size
            FROM {source} {where} LIMIT -1 OFFSET 0
        ), receipts AS (
          SELECT *, {SUSPECT_STOP_SQL} AS disputed_exit, CASE WHEN state='CLOSED' AND (
                    COALESCE(json_extract(info, '$.netting'), 0) != 0
                    OR json_type(info, '$.netting_account') IS NOT NULL
                    OR json_type(info, '$.netting_close_account') IS NOT NULL
                    OR json_type(info, '$.netting_close_mode') IS NOT NULL)
                THEN COALESCE(report_costs(ledger_id, ledger_owner, ledger_asset), '{{}}')
                END AS receipt
            FROM ledger {exclude_tests}
           LIMIT -1 OFFSET 0
        ), amounts AS (
          SELECT *, CASE WHEN NOT disputed_exit AND ABS(raw_gross * 1.0) < 1e999 THEN raw_gross END AS gross,
                 json_extract(info, '$.pnl_is_equity_fraction') IS 1 AS equity,
                 json_extract(info, '$.gross_pnl_usd') IS NOT NULL AS itemized,
                 CASE WHEN receipt IS NOT NULL THEN json_extract(receipt, '$.funding_usd')
                      ELSE COALESCE(json_extract(info, '$.funding_usd'),
                                    json_extract(info, '$.close_funding_usd')) END AS funding,
                 json_extract(info, '$.slippage_usd') AS slippage,
                 COALESCE(json_extract(info, '$.total_fees_usd'),
                          json_extract(info, '$.entry_fee_usd') + json_extract(info, '$.exit_fee_usd')) AS fees,
                 (info IS NULL OR json_type(info) != 'object' OR {unresolved} OR {malformed_cost} OR disputed_exit
                  OR COALESCE(json_extract(info, '$.emergency_ledger_adjustment'), 0) != 0
                  OR COALESCE(json_extract(info, '$.funding_complete'), 1) != 1) AS pending
            FROM receipts
           LIMIT -1 OFFSET 0
        ), measured AS (
          SELECT *,
                 CASE WHEN state IS NOT 'CLOSED' OR pending THEN NULL
                      WHEN receipt IS NOT NULL THEN json_extract(receipt, '$.net_usd')
                      WHEN typeof(recorded) NOT IN ('integer','real') OR ABS(recorded * 1.0) >= 1e999 THEN NULL
                      WHEN typeof(basis_price) NOT IN ('integer','real') OR basis_price <= 0 OR basis_price >= 1e999
                        OR typeof(size) NOT IN ('integer','real') OR size <= 0 OR size >= 1e999 THEN NULL
                      WHEN itemized AND (gross IS NULL OR (NOT equity AND fees IS NULL)) THEN NULL
                      WHEN equity OR itemized THEN recorded
                      WHEN typeof(leverage) NOT IN ('integer','real') OR leverage <= 0
                        OR margin <= 0 OR margin >= 1e999 THEN NULL
                      WHEN typeof(fees_pct) NOT IN ('integer','real','null') OR fees_pct < 0 OR fees_pct >= 1e999 THEN NULL
                      WHEN typeof(net_pnl_pct) IN ('integer','real') THEN recorded
                      WHEN net_pnl_pct IS NULL AND gross IS NOT NULL
                        AND fees_pct IS NOT NULL AND funding IS NOT NULL THEN recorded
                 END AS net
            FROM amounts
           LIMIT -1 OFFSET 0
        )
        SELECT *, CASE WHEN receipt IS NOT NULL THEN json_extract(receipt, '$.fees_usd')
                       WHEN equity OR itemized THEN fees ELSE fees_pct * margin END AS fee_dollars,
               CASE WHEN net IS NULL THEN NULL
                    WHEN receipt IS NOT NULL THEN CASE WHEN margin > 0 AND margin < 1e999
                        AND typeof(leverage) IN ('integer','real') AND leverage > 0 THEN net / margin END
                    WHEN equity AND typeof(net_pnl_pct) IN ('integer','real') AND ABS(net_pnl_pct) < 1e999 THEN net_pnl_pct
                    WHEN NOT equity AND NOT itemized THEN net / margin END AS fraction,
               CASE WHEN state IS NOT 'CLOSED' THEN 'no_closes'
                    WHEN net IS NULL THEN 'unavailable' ELSE 'complete' END AS measurement_status
          FROM measured
    """


def ledger_page_sql(source: str, columns: str) -> str:
    """Keep all raw rows, including test trades. Price only the bounded page."""
    rows = reported_trades_sql("*", "", source=f"({source})", preserve_tests=True)
    return f"SELECT {columns}, net AS net_pnl_usd, measurement_status FROM ({rows})"


def strategy_returns_sql(fields: str, where: str, *, source: str = "trades") -> str:
    """Keep the strategy table and growth series on the same return basis.

    The scanner's stored percentages may still reflect a fee model. Allocate
    the measured components over entry margin only for margin returns. A
    missing funding payment is distinct from a recorded zero or a credit.
    """
    rows = reported_trades_sql(fields, where, source=source)
    return f"""
        SELECT *, CASE WHEN fraction IS NULL THEN NULL
                       WHEN equity AND receipt IS NULL THEN 'equity' ELSE 'margin' END AS return_basis,
               CASE WHEN fraction IS NOT NULL AND (NOT equity OR receipt IS NOT NULL)
                    THEN fee_dollars / margin END AS measured_fee_fraction,
               CASE WHEN fraction IS NOT NULL AND (NOT equity OR receipt IS NOT NULL)
                    THEN funding / margin END AS measured_funding_fraction
          FROM ({rows})
    """


def trade_reports(
    conn: sqlite3.Connection, *, window: tuple[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Group recorded outcomes by strategy or by activity scope in a half-open UTC window.

    Strategy history excludes bots. The overnight rollup counts bot activity
    separately. Neither includes test signals. P&L is realized on close only.
    Keep the desk's net calculation, but do not upgrade its gross-only legacy
    fallback or a pending receipt into a measured result. This is a reporting
    projection, never an input to lifecycle or execution decisions.
    """
    scope = "CASE WHEN COALESCE(source, '') LIKE 'bot:%' THEN 'bot' ELSE 'strategy' END"
    mode = "LOWER(COALESCE(NULLIF(TRIM(execution_type), ''), 'unknown'))"
    install_report_clock(conn)
    opened = "UPPER(status) IN ('OPEN', 'CLOSED')"
    closed = "UPPER(status) = 'CLOSED'"
    if window is None:
        include = f"COALESCE(source, '') NOT LIKE 'bot:%' AND {opened}"
        dimensions = (
            "sid AS strategy_id, CASE WHEN MIN(strategy) = MAX(strategy) "
            "THEN MAX(strategy) ELSE sid END AS strategy, asset,"
        )
        group = "sid, CASE WHEN sid IS NULL THEN strategy END, asset, scope, mode"
    else:
        opened += " AND report_utc(opened_at) >= report_utc(:since) AND report_utc(opened_at) < report_utc(:before)"
        closed += " AND report_utc(closed_at) >= report_utc(:since) AND report_utc(closed_at) < report_utc(:before)"
        include = f"({opened}) OR ({closed})"
        dimensions = ""
        group = "scope, mode"

    rows = reported_trades_sql(
        f"NULLIF(TRIM(strategy_id), '') AS sid, strategy, UPPER(asset) AS asset, {scope} AS scope, "
        f"{mode} AS mode, ({opened}) IS TRUE AS entered, ({closed}) IS TRUE AS exited",
        f"WHERE {include}",
    )
    sql = f"""
        WITH results AS (
            SELECT *, CASE WHEN exited THEN net END AS realized,
                   CASE WHEN exited THEN fraction END AS realized_fraction
              FROM ({rows})
        )
        SELECT {dimensions} scope, mode AS execution_type, COUNT(*) AS total_trades,
               COUNT(*) FILTER (WHERE state = 'OPEN') AS open_count,
               COUNT(*) FILTER (WHERE entered AND json_extract(info, '$.partial_of') IS NULL) AS entries,
               COUNT(*) FILTER (WHERE exited) AS closed_count,
               COUNT(realized) AS measured_count, SUM(realized) AS measured_net_pnl_usd,
               COUNT(*) FILTER (WHERE realized > 0) AS wins,
               COUNT(*) FILTER (WHERE realized < 0) AS losses,
               COUNT(*) FILTER (WHERE realized = 0) AS breakeven,
               CASE WHEN COUNT(gross) FILTER (WHERE exited) = SUM(exited)
                    THEN SUM(gross) FILTER (WHERE exited) END AS gross_pnl_usd,
               CASE WHEN COUNT(fee_dollars) FILTER (WHERE realized IS NOT NULL) = SUM(exited)
                    THEN SUM(fee_dollars) FILTER (WHERE realized IS NOT NULL) END AS fees_usd,
               CASE WHEN COUNT(funding) FILTER (WHERE realized IS NOT NULL) = SUM(exited)
                    THEN SUM(funding) FILTER (WHERE realized IS NOT NULL) END AS funding_usd,
               CASE WHEN COUNT(slippage) FILTER (WHERE realized IS NOT NULL) = SUM(exited)
                    THEN SUM(slippage) FILTER (WHERE realized IS NOT NULL) END AS slippage_usd,
               COUNT(realized_fraction) AS fraction_count, AVG(realized_fraction) AS avg_pnl,
               MIN(realized_fraction) AS worst_trade, MAX(realized_fraction) AS best_trade,
               SUM(equity) FILTER (WHERE realized IS NOT NULL) AS equity_count
          FROM results GROUP BY {group} ORDER BY {group}
    """
    reports = []
    params = {"since": window[0], "before": window[1]} if window else {}
    for record in conn.execute(sql, params):
        row = {key: None if isinstance(v, float) and not math.isfinite(v) else v for key, v in dict(record).items()}
        closed_count, measured = row["closed_count"], row["measured_count"]
        row.update(report_totals(closed_count, measured, row["measured_net_pnl_usd"]))
        row["total_pnl_usd"] = row["net_pnl_usd"]
        # Average only like-for-like fractions. An equity return cannot be
        # compared to a margin return from a different accounting generation.
        equity_count, fraction_count = row.pop("equity_count"), row.pop("fraction_count")
        if measured and fraction_count == closed_count and equity_count in (0, measured):
            row["return_basis"] = "equity" if equity_count else "margin"
        else:
            row["avg_pnl"] = row["best_trade"] = row["worst_trade"] = row["return_basis"] = None
        reports.append(row)
    return reports
