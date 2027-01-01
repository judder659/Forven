"""Bounded Full Auto data-gap work. Receipts live beside the Brain's other durable KV links."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from forven.research_missions import brain_feedback as feedback, gap_alignment, gap_catalog, gap_coverage, gap_windows, mission_evidence
from forven.research_missions import gap_revisit
from forven.research_missions.gap_alignment import REFERENCE
from forven.transition_evidence import evidence_timestamp

PREFIX = "brain:gap_resolution:"
STATES = ("pending", "investigating", "waiting", "collecting", "reviewing", "operator", "resolved")
BATCH = 64
MAX_JOBS = 2
RECHECK = 600
STREAM_FIELDS = {
    "ohlcv": {"open", "high", "low", "close", "volume"},
    "funding": {"funding_rate"},
    "iv": {"iv_btc", "iv_eth"},
    "oi": {"open_interest"},
    "ls_ratio": {"ls_ratio", "long_pct", "short_pct"},
    "taker": {"taker_buy_sell_ratio", "taker_buy_vol", "sell_vol"},
    "basis": {"basis"},
    "liquidations": {"long_liq_usd", "short_liq_usd", "liq_imbalance"},
}
_SERIES = re.compile(
    r"series:(ohlcv|funding|oi|ls_ratio|taker|basis|liquidations):([A-Z0-9]{1,18}/USDT)@([1-9]\d{0,3}[mhdw])"
)
_UNAVAILABLE = "No exact local source. Supply the missing records or identify the matching local evidence."


def key(gid: str) -> str:
    return PREFIX + gid


def _state(raw: str | None) -> dict:
    if raw is None:
        return {}
    state = feedback._saved_object(raw)
    if state.get("status") not in STATES:
        return {
            "status": "operator",
            "reason": "Unreadable resolution record. Inspect before retrying.",
            "invalid": True,
        }
    return state


def get(conn: sqlite3.Connection, gid: str) -> dict:
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key(gid),)).fetchone()
    return _state(row[0]) if row else {}


def save(conn: sqlite3.Connection, gid: str, state: dict) -> None:
    # Callers compare the previous value and gap version under BEGIN IMMEDIATE.
    conn.execute(
        """INSERT INTO kv(key,value,updated_at) VALUES(?,?,datetime('now'))
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
        (key(gid), json.dumps(state, allow_nan=False)),
    )


def changed(state: dict, status: str, reason: str, delay: int = RECHECK, **values: Any) -> dict:
    now = int(time.time())
    return {
        **state,
        **values,
        "status": status,
        "reason": reason[:480],
        "checked": now,
        "next": now + delay,
    }


def links(conn: sqlite3.Connection) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    prefix = "brain:mission_gaps:"
    for name, value in conn.execute("SELECT key,value FROM kv WHERE key GLOB ?", (prefix + "*",)):
        for gid in feedback._saved_object(value):
            result.setdefault(gid, []).append(name[len(prefix) :])
    return result


def _tables(conn: sqlite3.Connection) -> bool:
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE name='data_gaps'").fetchone())


_JOIN = """FROM data_gaps g LEFT JOIN kv k ON k.key='brain:gap_resolution:' || g.id"""
# A malformed record is never treated as permission to repeat a paid task.
_SAFE = "CASE WHEN json_valid(k.value) THEN k.value ELSE '{}' END"


# Project previous unmatched rows into the AI queue without a mass write.
# Never re-plan a review, override, or collector job.
PLANNABLE = f"""
    json_extract({_SAFE},'$.version')=g.updated_at
    AND json_extract({_SAFE},'$.plan_version') IS NOT g.updated_at
    AND json_extract({_SAFE},'$.override') IS NULL AND json_extract({_SAFE},'$.child_id') IS NULL
    AND coalesce(json_extract({_SAFE},'$.stopped'),0)=0
    AND json_extract({_SAFE},'$.job_id') IS NULL
    AND (json_extract({_SAFE},'$.status')='investigating' OR
        (json_extract({_SAFE},'$.status')='operator' AND
         (json_extract({_SAFE},'$.reason') LIKE 'No exact local source.%'
          OR json_extract({_SAFE},'$.source') LIKE 'series:%')))
"""


# A scheduling hint only. The reader validates the actual interval and every field.
_WINDOW_HINT = """(lower(g.missing_dataset || ' ' || g.title || ' ' || coalesce(g.why_it_matters,''))
                       GLOB '*[0-9][0-9][0-9][0-9]-[0-9][0-9]*'
                   OR lower(g.missing_dataset) LIKE '% bars%')"""


def due(conn: sqlite3.Connection, owners: dict[str, list[str]]) -> list[sqlite3.Row]:
    if not _tables(conn):
        return []
    # Keep the first few unclassified reports and dated reads visible even
    # when more than a full batch of previously assigned work is waiting.
    return conn.execute(
        f"""
        WITH eligible AS (
            SELECT g.id, g.priority_score, g.request_count, g.updated_at,
                coalesce(json_extract({_SAFE},'$.next'),0) AS due_at,
                CASE
                    WHEN json_extract({_SAFE},'$.status') IN ('reviewing','collecting') THEN 0
                    WHEN g.id IN (SELECT value FROM json_each(?)) THEN 1
                    WHEN json_extract({_SAFE},'$.status')='operator'
                        AND json_extract({_SAFE},'$.decision_id') IS NOT NULL
                        AND json_type({_SAFE},'$.plan_remaining') IS NULL
                        AND json_type({_SAFE},'$.plan')='object' THEN 2
                    WHEN json_extract({_SAFE},'$.status') IN ('pending','waiting')
                        AND json_array_length({_SAFE},'$.plan_remaining')>0 THEN 3
                    WHEN k.key IS NULL THEN 4
                    WHEN json_extract({_SAFE},'$.status') IN ('pending','waiting') THEN
                        CASE WHEN coalesce(json_extract({_SAFE},'$.plan.sources[0]'),
                                           json_extract({_SAFE},'$.source'),'') GLOB '*:*@*'
                                  AND {_WINDOW_HINT} THEN 5 ELSE 6 END
                    ELSE 8
                END AS tier
            {_JOIN}
            WHERE k.key IS NULL OR (json_valid(k.value) AND (
                json_extract({_SAFE},'$.next')<=? OR json_extract({_SAFE},'$.version')<>g.updated_at
                OR (json_extract({_SAFE},'$.status') IN ('reviewing','collecting')
                    AND json_type({_SAFE},'$.next') IS NOT 'integer')))
        ), ranked AS (
            SELECT id,tier,row_number() OVER (
                PARTITION BY tier ORDER BY due_at,priority_score DESC,request_count DESC,updated_at DESC,id
            ) AS position FROM eligible
        )
        SELECT g.*,k.value AS saved {_JOIN} JOIN ranked r ON r.id=g.id
        ORDER BY CASE WHEN r.tier IN (4,5) AND r.position>8 THEN 7 ELSE r.tier END,
                 r.position, g.id LIMIT ?
        """,
        (json.dumps(list(owners)), int(time.time()), BATCH),
    ).fetchall()


def read_priority(row: sqlite3.Row, state: dict) -> int:
    """Rank reads, never verdicts. A dated, fully supported request can yield a complete receipt."""
    if state.get("plan_remaining") or state.get("override") or state.get("status") == "collecting":
        return 0
    source = state["source"]
    if source.startswith(("series:", "aligned:", "coverage:")):
        text = gap_windows.text_for(row)
        if gap_windows.WINDOW.search(text) or gap_windows._COUNT.search(text):
            try:
                parts = gap_coverage.partitions(row, STREAM_FIELDS)
            except (TypeError, ValueError):
                return 3
            if parts and "unsupported" not in parts and not any("reason" in c for c in state.get("field_checks", [])):
                return 1
    if source.startswith(("workspace:", "artifact:", "result:", "registry:")):
        return 2
    return 3


def source_for(row: sqlite3.Row, state: dict) -> str:
    """Only infer unambiguous reads. Never turn arbitrary text into a URL, path or command."""
    if state.get("override"):
        return state["override"]
    if state.get("plan_remaining") and state.get("plan_version") == row["updated_at"]:
        return state["plan_remaining"][0]
    if state.get("plan", {}).get("sources") and state.get("plan_version") == row["updated_at"]:
        return state["plan"]["sources"][state.get("plan_index", 0)]
    dataset = row["missing_dataset"].strip()
    explicit = re.search(r"(?im)^source:[ \t]*([^\r\n]+)", dataset)
    candidate = explicit[1].strip() if explicit else dataset
    if _SERIES.fullmatch(candidate) or gap_coverage.REFERENCE.fullmatch(candidate):
        return candidate
    if candidate.partition(":")[0] in mission_evidence.TOOLS and ":" in candidate:
        return candidate
    if explicit:
        return ""
    if gap_catalog.describe(row).kind in {"software", "research"}:
        return ""
    fields = {str(f).lower() for f in json.loads(row["missing_fields"])}
    if (
        row["category"] in {"portfolio_gap", "live_telemetry", "risk_telemetry"}
        and "ledger" in dataset.lower()
        and all(w in dataset.lower() for w in ("live", "paper"))
        and "14 day" in dataset.lower()
        and {"pnl_usd", "pnl_pct", "fees", "funding", "mark_timestamp"} == fields
    ):
        return "ledger:14d"
    if re.search(
        r"(?i)hyperliquid|bybit|okx|coinbase|binance|spot|perpetual|venue|proxy|synthetic",
        dataset,
    ):
        return ""
    pairs = set(re.findall(r"\b[A-Z0-9]{1,18}/USDT\b", dataset))
    frames = set(re.findall(r"\b[1-9]\d{0,3}[mhdw]\b", dataset))
    if len(pairs) != 1 or len(frames) != 1:
        return ""
    if gap_coverage.combined(gap_coverage.partitions(row, STREAM_FIELDS)):
        ref = f"coverage:{next(iter(pairs))}@{next(iter(frames))}"
        if gap_coverage.REFERENCE.fullmatch(ref):
            return ref
    # Infer only a single canonical stream. Richer provenance questions need an explicit source.
    candidates = [
        stream
        for stream, names in STREAM_FIELDS.items()
        if (fields and fields <= names)
        or (
            not fields
            and (
                (stream == "ohlcv" and "ohlcv" in dataset.lower())
                or any(re.search(rf"\b{name}\b", dataset, re.I) for name in names if "_" in name)
            )
        )
    ]
    if len(candidates) != 1:
        return ""
    stream, pair, tf = candidates[0], pairs.pop(), frames.pop()
    aligned = f"aligned:{stream}:{pair}@{tf}"
    if REFERENCE.fullmatch(aligned) and (stream == "iv" or gap_alignment.NATIVE[stream] != tf):
        return aligned
    return f"series:{stream}:{pair}@{tf}"


def unavailable(row: sqlite3.Row, state: dict, reason: str) -> dict:
    """Try the next approved lead before asking an operator. Keep the original findings intact."""
    if state.get("override") or "plan_remaining" in state:
        return changed(state, "operator", reason)
    if state.get("plan_version") == row["updated_at"]:
        plan = state.get("plan", {})
        sources = plan.get("sources", [])
        index = state.get("plan_index", 0) + 1
        if index < len(sources):
            return changed(state, "pending", reason, 0, plan_index=index)
        return changed(
            state,
            "operator",
            plan.get("reason", "") + " " + reason,
            RECHECK if state.get("source") else 86400,
            plan_index=0,
        )
    if reason == _UNAVAILABLE or (not state.get("job_id") and str(state.get("source", "")).startswith(("series:", "aligned:", "coverage:"))):
        return changed(
            state,
            "investigating",
            "Waiting for the Brain to evaluate alternative sources.",
            86400,
            probe_reason=reason,
        )
    return changed(state, "operator", reason)


def series(source: str) -> tuple[str, str, str] | None:
    match = _SERIES.fullmatch(source)
    return match.groups() if match else None


def supply(conn: sqlite3.Connection, gid: str, source: str, version: str) -> None:
    """Operator supplies a lead only. It must still pass the full evidence loop."""
    row = conn.execute("SELECT updated_at FROM data_gaps WHERE id=?", (gid,)).fetchone()
    state = get(conn, gid)
    if (
        not row
        or row[0] != version
        or state.get("invalid")
        or state.get("stopped")
        or state.get("status") in {"reviewing", "collecting", "resolved"}
    ):
        raise ValueError("This gap changed or is already being handled. Refresh the queue.")
    source = source.strip()
    if not series(source) and not gap_coverage.REFERENCE.fullmatch(source) and not re.fullmatch(r"registry:S[0-9]+",source):
        mission_evidence.parse_source(source)
    # An operator amendment supersedes both pending and completed recovery proposals.
    state = {k: v for k, v in state.items() if not k.startswith("plan") and k not in {"probe_reason", "field_checks"}}
    # Invalidate other open tabs under the same writer as the selected source.
    version = datetime.now(timezone.utc).isoformat()
    conn.execute("UPDATE data_gaps SET updated_at=? WHERE id=?", (version, gid))
    save(
        conn,
        gid,
        changed(
            state,
            "pending",
            "Source supplied. Waiting for verification.",
            0,
            override=source,
            source=source,
            version=version,
        ),
    )


def listing(
    conn: sqlite3.Connection,
    status: str = "",
    query: str = "",
    limit: int = 20,
    offset: int = 0,
    *,
    can_investigate: Callable[[sqlite3.Connection], bool] | None = None,
    grouped: bool = False,
    kind: str = "",
    group: str = "",
) -> dict:
    if not _tables(conn):
        return {"items": [], "counts": {}, "total": 0}
    counts = {name: 0 for name in STATES}
    # A pre-upgrade escalation still needs operator attention while Full Auto
    # cannot take it. Check the budget only when there is work to reclassify.
    legacy = conn.execute(
        f"SELECT 1 {_JOIN} WHERE json_extract({_SAFE},'$.status')='operator' AND {PLANNABLE} LIMIT 1"
    ).fetchone()
    project = PLANNABLE if legacy and can_investigate and can_investigate(conn) else "0"
    field = f"""CASE WHEN k.key IS NULL THEN 'pending' WHEN {project} THEN 'investigating'
        ELSE coalesce(json_extract({_SAFE},'$.status'),'operator') END"""
    for name, count in conn.execute(f"SELECT {field}, count(*) {_JOIN} GROUP BY 1"):
        counts[name] = count
    owners = links(conn)
    where = f"""WHERE (?='' OR {field}=?) AND (?='' OR instr(lower(g.id||' '||g.title||' '||g.missing_dataset),lower(?)))"""
    args = (status, status, query, query)
    order = """ORDER BY (g.id IN (SELECT value FROM json_each(?))) DESC,
                 g.priority_score DESC,g.request_count DESC,g.updated_at DESC,g.id"""
    args = (*args, json.dumps(list(owners)))
    groups: dict[str, dict] = {}
    summary = {}
    if grouped or kind or group:
        matches = []
        for row in conn.execute(
            f"""SELECT g.id,g.title,g.category,g.missing_dataset,g.missing_fields,{field} AS stage
                {_JOIN} {where} {order}""",
            args,
        ):
            info = gap_catalog.describe(row)
            if (kind and kind != info.kind) or (group and group != info.group):
                continue
            if info.group not in groups:
                groups[info.group] = {
                    "group_id": info.group,
                    "group_label": info.label,
                    "members": 0,
                    "open_members": 0,
                }
            entry = groups[info.group]
            entry["members"] += 1
            entry["open_members"] += int(row["stage"] != "resolved")
            if not grouped or group or entry["members"] == 1:
                matches.append(row["id"])
        total = len(matches)
        summary = {"report_total": sum(e["members"] for e in groups.values()), "group_total": len(groups)}
        rows = conn.execute(
            f"""SELECT g.*,k.value AS saved,{field} AS stage
            FROM json_each(?) page JOIN data_gaps g ON g.id=page.value
            LEFT JOIN kv k ON k.key='brain:gap_resolution:' || g.id ORDER BY page.key""",
            (json.dumps(matches[offset : offset + limit]),),
        )
    else:
        total = conn.execute(f"SELECT count(*) {_JOIN} {where}", args[:-1]).fetchone()[0]
        rows = conn.execute(
            f"""SELECT g.*, k.value AS saved, {field} AS stage {_JOIN} {where}
                            {order} LIMIT ? OFFSET ?""",
            (*args, limit, offset),
        )
    items = []
    for row in rows:
        state = _state(row["saved"])
        info = gap_catalog.describe(row)
        if row["stage"] == "investigating" and state.get("status") == "operator":
            state["reason"] = "Queued for AI investigation after an earlier unsuccessful source check."
        items.append(
            {
                **{
                    k: row[k]
                    for k in (
                        "id",
                        "title",
                        "category",
                        "missing_dataset",
                        "request_count",
                        "updated_at",
                    )
                },
                "missing_fields": json.loads(row["missing_fields"]),
                "kind": info.kind,
                **(groups.get(info.group, {}) if grouped and not group else {}),
                "stopped": bool(state.get("stopped")),
                "missions": owners.get(row["id"], []),
                "status": row["stage"],
                **{
                    k: state.get(k)
                    for k in (
                        "reason",
                        "source",
                        "plan",
                        "plan_task_id",
                        "plan_model",
                        "field_checks",
                        "job_id",
                        "task_id",
                        "decision_id",
                        "checked",
                        "next",
                    )
                },
            }
        )
    return {"items": items, "counts": counts, "total": total, **summary}


def _ledger_utc(value: object) -> str | None:
    """Normalize legacy and offset timestamps without SQLite's millisecond rounding."""
    stamp = evidence_timestamp(value)
    try:
        return stamp.astimezone(timezone.utc).isoformat(timespec="microseconds") if stamp else None
    except OverflowError:
        return None


def ledger_coverage(conn: sqlite3.Connection, created: str) -> dict:
    """Check all trades overlapping the original 14-day window, never just the latest page."""
    through = _ledger_utc(created)
    if not through:
        raise ValueError("Invalid ledger request timestamp.")
    start = datetime.fromisoformat(through) - timedelta(days=14)
    conn.create_function("gap_utc", 1, _ledger_utc, deterministic=True)
    # Skip old closes before parsing timestamps. Leave a day for local offsets.
    rows = conn.execute(
        """
        SELECT execution_type,status,count(*) AS n,
               count(CASE WHEN typeof(pnl_usd) IN ('integer','real') AND typeof(pnl_pct) IN ('integer','real')
                    AND (status<>'CLOSED' OR gap_utc(closed_at) BETWEEN gap_utc(opened_at) AND :through)
                    THEN 1 END) AS pnl,
               sum(CASE WHEN json_valid(signal_data) THEN gap_utc(json_extract(signal_data,'$.mark_timestamp'))
                   BETWEEN gap_utc(opened_at) AND :through ELSE 0 END) AS marks,
               sum(pnl_usd) AS pnl_usd, sum(typeof(fees_pct) IN ('integer','real')) AS fees,
               sum(CASE WHEN json_valid(signal_data) THEN
                   typeof(coalesce(json_extract(signal_data,'$.funding_usd'),
                                   json_extract(signal_data,'$.close_funding_usd'))) IN ('integer','real') ELSE 0 END) AS funding
        FROM trades WHERE execution_type IN ('live','paper')
          AND (status='OPEN' OR opened_at>=:earliest OR closed_at>=:earliest)
          AND gap_utc(opened_at)<=:through
          AND (status='OPEN' OR gap_utc(opened_at)>=:start OR gap_utc(closed_at)>=:start)
        GROUP BY execution_type,status
    """,
        {
            "through": through,
            "start": start.isoformat(timespec="microseconds"),
            "earliest": (start.date() - timedelta(days=1)).isoformat(),
        },
    ).fetchall()
    count = sum(r["n"] for r in rows)
    missing = sum(r["n"] - r["pnl"] for r in rows if r["status"] in ("OPEN", "CLOSED"))
    if (
        {r["execution_type"] for r in rows if r["status"] in {"OPEN", "CLOSED"}} == {"live", "paper"}
        and not missing
        and all(
            r["funding"] == r["fees"] == r["n"] and (r["status"] != "OPEN" or r["marks"] == r["n"])
            for r in rows
            if r["status"] != "FAILED"
        )
    ):
        return {
            "through": created,
            "days": 14,
            "by_book": [dict(r) for r in rows],
            "limits": "Recorded local fields only. Verify as-of alignment, completeness and costs independently.",
        }
    # Never manufacture marks,
    # reconstruct historical PnL from today's prices or assume null costs are zero.
    raise ValueError(
        f"Checked {count} live/paper ledger rows over 14 days ending {created[:10]}. "
        f"{missing} open/closed rows lack PnL for that window. Supply a reconciled report with timestamped "
        "marks, realized PnL, fees and funding. Local rows cannot verify historical marks."
    )


def series_sample(source: str, row: sqlite3.Row, data: Any, lake: Any, cutoff: Any) -> dict:
    """Use only raw, closed observations. Never treat a forward-filled feature as a reading."""
    import numpy as np
    import pandas as pd

    stream, pair, tf = series(source)
    symbol = data.symbol_to_fs(pair)
    step = pd.Timedelta(milliseconds=data._timeframe_to_ms(tf))
    start, end, window = gap_windows.bounds(row, step, cutoff, diagnostic=False)
    last = end.floor(step) - step
    fields = {name.lower() for name in json.loads(row["missing_fields"])}
    columns = sorted(fields or (STREAM_FIELDS[stream] - {"liq_imbalance"}))
    if not set(columns) <= STREAM_FIELDS[stream]:
        raise ValueError("This series cannot supply all requested fields. Supply an exact report.")
    file = lake.find_series(symbol, tf, stream=stream)
    if not file or file.rows < 2:
        raise FileNotFoundError(f"Missing {stream} series for {pair} at {tf}.")
    if start is None and file.rows > mission_evidence.MAX_BARS:
        raise ValueError("Series exceeds the bounded read size. Supply a scoped report.")
    if stream == "ohlcv":
        frame = data.read_lake_frame(symbol, tf, start=start, end=last)
    else:
        import pyarrow.parquet as parquet

        schema = parquet.read_schema(file.path)
        if not {"timestamp", *columns} <= set(schema.names):
            raise ValueError("Local series lacks a required field. Supply the exact records.")
        # Older derivative archives store naive UTC, newer ones carry a timezone.
        bound = last if getattr(schema.field("timestamp").type, "tz", None) else last.tz_localize(None)
        filters = [("timestamp", "<=", bound.to_pydatetime())]
        if start is not None:
            lower = start if bound.tzinfo else start.tz_localize(None)
            filters.append(("timestamp", ">=", lower.to_pydatetime()))
        frame = pd.read_parquet(file.path, columns=["timestamp", *columns], filters=filters)
    if frame is None or frame.empty:
        raise FileNotFoundError("No permitted observations.")
    if len(frame) > mission_evidence.MAX_BARS:
        raise ValueError("Series exceeds the bounded read size.")
    stamps = pd.to_datetime(frame["timestamp"], utc=True)
    if not stamps.is_monotonic_increasing or not stamps.is_unique or stamps.isna().any():
        raise ValueError("Series timestamps are invalid or duplicated.")
    if start is not None and stamps.iloc[0] != start:
        raise FileNotFoundError(f"Coverage missing at the requested start {start.isoformat()} for {pair} {tf}.")
    if stamps.iloc[-1] != last or len(frame) < 2 or not stamps.diff().iloc[1:].eq(step).all():
        raise FileNotFoundError(f"Coverage incomplete through {last.isoformat()} for {pair} {tf}.")
    values = frame[columns].astype(float)
    if not np.isfinite(values).all().all():
        raise FileNotFoundError("Requested fields contain missing or nonfinite values.")
    if stream == "ohlcv" and (
        (frame[["open", "high", "low", "close"]] <= 0).any().any() or (frame["volume"] < 0).any()
    ):
        raise ValueError("Invalid OHLCV observations.")
    if stream in {"oi", "liquidations"} and not all(
        (values[c].ne(0) if c == "liq_imbalance" else values[c].gt(0)).any() for c in columns
    ):
        raise ValueError("The requested series contains no positive observations.")
    # Give all three reviewers the measured grid, including observed zeroes.
    # Completeness here says nothing about whether a historic run used the data.
    first = stamps.iloc[0]
    expected = int((end - first) // step)
    distinct = int(stamps.nunique())
    return {
        "pair": pair,
        "stream": stream,
        "timeframe": tf,
        "grid_audit": {
            "expected_utc_bars": expected,
            "distinct_opens": distinct,
            "duplicate_opens": len(stamps) - distinct,
            "missing_opens": expected - distinct,
            "null_counts": values.isna().sum().to_dict(),
            "zero_counts": values.eq(0).sum().to_dict(),
            "negative_counts": values.lt(0).sum().to_dict(),
        },
        **gap_alignment.provenance(file, symbol, stream, data),
        "window": window,
        "end_exclusive": end.isoformat(),
        "first": stamps.iloc[0].isoformat(),
        "last_open": last.isoformat(),
        "rows": len(frame),
        "fields": columns,
        "minimum": values.min().to_dict(),
        "maximum": values.max().to_dict(),
        "mean": values.mean().to_dict(),
        "last": values.iloc[-1].to_dict(),
        "sample_id": hashlib.sha256(
            pd.util.hash_pandas_object(frame[["timestamp", *columns]], index=False).values.tobytes()
        ).hexdigest(),
        "limits": "Canonical local series only. Verify the requested dates, venue and meaning. No proof of strategy routing.",
    }


def combined_sample(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    source: str,
    data: Any,
    lake: Any,
    cutoff: Any,
) -> dict:
    import pandas as pd

    match = gap_coverage.REFERENCE.fullmatch(source)
    parts = gap_coverage.partitions(row, STREAM_FIELDS)
    if not match or not gap_coverage.combined(parts, match[1].split(",")):
        raise ValueError("Invalid combined evidence request.")
    pairs, tf = match.groups()
    step = pd.Timedelta(milliseconds=data._timeframe_to_ms(tf))
    scoped = gap_windows.scoped_row(conn, row, source, cutoff)
    start, end, window = gap_windows.bounds(scoped, step, cutoff, diagnostic=False)
    if start is None:
        raise ValueError("Combined coverage needs exact dates, a bar count or an unambiguous saved window.")
    checks, receipts, missing = [], [], []
    for stream, fields in parts.items():
        if stream == "unsupported":
            checks.append(
                {"fields": fields, "reason": "No authorized local feed for " + ", ".join(fields)[:180]}
            )
            continue
        sub = {**dict(scoped), "missing_fields": json.dumps(fields)}
        # Hourly aggregates are visible at close. Funding is visible at its publication stamp.
        aligned = stream in gap_alignment.NATIVE
        refs = (
            [f"aligned:{stream}:{pairs}@{tf}"]
            if aligned
            else [f"series:{stream}:{pair}@{tf}" for pair in pairs.split(",")]
        )
        for ref in refs:
            check = {
                "source": ref,
                "fields": fields,
                "window": window,
                "first": start.isoformat(),
                "end": end.isoformat(),
            }
            try:
                if aligned:
                    sample = gap_alignment.inspect(ref, sub, data, lake, cutoff, STREAM_FIELDS)
                else:
                    sample = series_sample(ref, sub, data, lake, cutoff)
                if (
                    (sample.get("first_open") or sample.get("first")) != start.isoformat()
                    or sample["end_exclusive"] != end.isoformat()
                    or sample["timeframe"] != tf
                    or sample["fields"] != fields
                ):
                    raise ValueError("Feed does not match the exact requested grid.")
                receipts.append({"source": ref, "evidence": sample})
            except FileNotFoundError as exc:
                missing.append(getattr(exc, "reference", ref))
                check["reason"] = "Missing or incomplete observations for " + ref
            except (ValueError, TypeError, KeyError, OSError, OverflowError):
                check["reason"] = "Cannot verify the requested observations for " + ref
            checks.append(check)
    if any("reason" in c for c in checks):
        raise gap_coverage.IncompleteCoverage(checks, missing)
    return {
        "first_open": start.isoformat(),
        "end_exclusive": end.isoformat(),
        "window": window,
        "timeframe": tf,
        "fields": sorted(f for group in parts.values() for f in group),
        "checks": checks,
        "components": receipts,
        "limits": "Local field coverage only. A native series timestamp alone does not establish availability at bar open or historical use.",
    }


def unchanged(conn: sqlite3.Connection, row: sqlite3.Row, state: dict) -> bool:
    return get(conn, row["id"]) == state and bool(
        conn.execute(
            "SELECT 1 FROM data_gaps WHERE id=? AND updated_at=?",
            (row["id"], row["updated_at"]),
        ).fetchone()
    )


def busy(conn: sqlite3.Connection, status: str) -> bool:
    # Pipeline cleanup may leave historical receipts after the gap itself is gone.
    return bool(
        conn.execute(
            f"""SELECT 1 FROM kv k JOIN data_gaps g ON g.id=substr(k.key, ?)
                WHERE k.key GLOB ? AND json_extract({_SAFE},'$.status')=? LIMIT 1""",
            (len(PREFIX) + 1, PREFIX + "*", status),
        ).fetchone()
    )


def _continue_plan(conn: sqlite3.Connection, state: dict, request: dict) -> dict:
    """Use one final assignment for the unread leads, retaining the earlier restriction."""
    sources = state["plan"]["sources"]
    source = request["answer"]["evidence_source"]
    if (not isinstance(sources, list) or not 1 <= len(sources) <= 3
            or source not in sources or request.get("investigation") != state["plan"]
            or request["round"] >= feedback.MAX_ROUNDS or len(state.get("seen", [])) >= feedback.MAX_ROUNDS):
        return {**state, "plan_remaining": []}
    reads = conn.execute(
        """SELECT a.tool_name,a.input_json,a.output_summary FROM task_audit_log a
           JOIN agent_tasks t ON a.task_id=t.display_id AND a.agent_id=t.agent_id
           WHERE t.id=? AND a.output_summary IS NOT NULL""", (state["task_id"],),
    ).fetchall()
    remaining = [
        lead for lead in sources[sources.index(source) + 1:]
        if not any(feedback._matching_read(lead, *read) for read in reads)
    ]
    if not remaining:
        return changed(state, "operator", state["reason"], plan_remaining=[])
    return changed(state, "pending", "Checking the remaining planned evidence. " + state["reason"], 0,
                   plan_remaining=remaining, plan_index=sources.index(remaining[0]), source=remaining[0])


def alternative(conn: sqlite3.Connection, row: sqlite3.Row, state: dict) -> dict | None:
    """Only a matching first-round contradiction can consume the final unused leads."""
    if (
        row["id"] in links(conn)
        or not isinstance(state.get("plan"), dict)
        or not isinstance(state["plan"].get("sources"), list)
    ):
        return None
    link = gap_revisit.previous(conn, row, state, alternative=True)
    if not link:
        return None
    pending = _continue_plan(conn, state, link)
    if not pending.get("plan_remaining"):
        return None
    return {
        **pending,
        "after_contradiction": state["child_id"],
        "stopped": False,
        "alternatives_checked": True,
        "reason": "Checking unread sources after the first source contradicted coverage.",
    }


def progress(conn: sqlite3.Connection, state: dict) -> dict | None:
    """Reconcile persisted work across worker restarts. A finished download still needs a fresh probe."""
    if state.get("status") in {"operator", "pending", "waiting"} and len(state.get("seen", [])) >= feedback.MAX_ROUNDS:
        return changed(state, "operator", state["reason"], 86400)
    if (state.get("status") == "operator" and state.get("decision_id") and not state.get("override")
            and state.get("plan_version") == state.get("version") and state.get("plan", {}).get("sources")
            and "plan_remaining" not in state):
        # Resume pre-upgrade deferrals only after verifying the original decision and assignment.
        mid = state.get("child_id")
        request = feedback.parent(conn, mid) if mid else None
        reviews = feedback._reviews(conn, mid) if mid else []
        prior = feedback._state(reviews[0], reviews[0]["feedback"]) if reviews else {}
        if (request and request.get("gap_id") and request["gap_version"] == state["version"]
                and prior.get("open") and prior.get("decision_id") == state["decision_id"]
                and prior["answer"].get("disposition") == "defer" and prior["answer"].get("gap_verdict") == "missing"
                and not prior.get("child_id") and not prior.get("task_id")
                and feedback.current_parent(conn, mid, request)):
            return _continue_plan(conn, state, request)
        return changed(state, "operator", "Inspect the prior review before retrying.", stopped=True)
    if state.get("status") == "collecting":
        if not isinstance(state.get("job_id"), str) or type(state.get("attempts")) is not int:
            return changed(
                state,
                "operator",
                "Collection receipt incomplete. Check the collector.",
                86400,
                attempts=MAX_JOBS,
            )
        job = conn.execute("SELECT status FROM data_jobs WHERE id=?", (state.get("job_id"),)).fetchone()
        if job and job[0] in {"queued", "running"}:
            return changed(state, "collecting", "Waiting for the collector.", 30)
        if not job or job[0] == "cancelled":
            return changed(
                state,
                "operator",
                "Collection cancelled or job receipt missing. Check the collector.",
                86400,
                attempts=MAX_JOBS,
            )
        if job[0] != "succeeded":
            return changed(
                state,
                "waiting" if state["attempts"] < MAX_JOBS else "operator",
                "Collection did not succeed. Check the data job and series eligibility.",
                1800,
            )
    if state.get("status") == "reviewing":
        mid = state.get("child_id")
        if not isinstance(mid, str) or not mid:
            return changed(state, "operator", "Review receipt incomplete. Check the assignment.", stopped=True)
        child = conn.execute(
            """SELECT m.state,t.status,b.skeptic_status FROM brain_research_missions m
            JOIN agent_tasks t ON t.id=m.task_id LEFT JOIN brain_mission_memory b ON b.mission_id=m.id
            WHERE m.id=? AND t.dismissed_at IS NULL AND t.agent_id=m.assigned_agent
              AND CASE WHEN json_valid(t.input_data) THEN json_extract(t.input_data,'$.brain_mission_id') END=m.id""",
            (mid,),
        ).fetchone()
        link = feedback.parent(conn, mid)
        if (
            not child
            or not link
            or not feedback.current_parent(conn, mid, link)
            or child[0] in {"blocked", "cancelled", "contradicted"}
            or child[1] in {"failed", "cancelled", "error"}
            or child[2] in {"failed", "not_applicable"}
        ):
            return changed(
                state,
                "operator",
                "The specialist reported a contradiction. Check the verdict against the requested evidence."
                if child and child[0] == "contradicted"
                else "Review blocked, cancelled or superseded. Inspect the task before retrying.",
                stopped=True,
            )
        if child[2] in {"reviewed", "concern"}:
            memory = conn.execute("SELECT * FROM brain_mission_memory WHERE mission_id=?", (mid,)).fetchone()
            decision = (feedback.projection(conn, memory) if memory else None) or {}
            if decision.get("status") in {"failed", "error", "cancelled", "blocked", "missing"}:
                return changed(
                    state, "operator", "Brain decision unavailable. Inspect the review task.", stopped=True
                )
        return changed(
            state,
            "reviewing",
            "Waiting for the specialist, AI Skeptic and Brain decision.",
            60,
        )
    return None


def context(conn: sqlite3.Connection, gid: str) -> tuple[dict, dict, dict]:
    """Follow a continued audit or evidence chain without bypassing a decision or restarting its round count."""
    owners = links(conn).get(gid, [])
    if not owners:
        gap = get(conn, gid)
        mid = gap.get("child_id")
        if not mid:
            return {}, {}, {}
        previous = feedback.parent(conn, mid)
        if not previous or previous.get("gap_id") != gid or mid not in gap.get("deferred_children", {}):
            raise ValueError("Prior gap review is missing or no longer open.")
        owners = [mid]
    if len(owners) > 1:
        raise ValueError("Multiple missions share this request. Reconcile their scopes before reviewing.")
    mid = owners[0]
    for _ in range(feedback.MAX_ROUNDS + 2):
        # A pre-upgrade checkpoint can be queued or running even after its
        # mission closed. Do not commission a second specialist alongside it.
        row = conn.execute(
            """SELECT m.* FROM brain_research_missions m JOIN agent_tasks t ON t.id=m.task_id
               WHERE m.id=? AND t.agent_id=m.assigned_agent AND t.dismissed_at IS NULL
                 AND t.status IN ('blocked','done','completed','reviewed')
                 AND CASE WHEN json_valid(t.input_data) THEN json_extract(t.input_data,'$.brain_mission_id') END=m.id""",
            (mid,),
        ).fetchone()
        if not row or row["state"] not in {"completed", "inconclusive", "blocked"}:
            raise ValueError("Original mission is still open, missing or cancelled.")
        link = feedback.parent(conn, mid)
        if link and (not feedback.current_parent(conn, mid, link) or link["round"] >= feedback.MAX_ROUNDS):
            raise ValueError("Prior review superseded or automatic evidence round limit reached.")
        if row["state"] == "blocked":
            state = feedback._revisit(conn, mid)
            if state.get("continued_task_id"):
                nxt = conn.execute(
                    "SELECT id FROM brain_research_missions WHERE task_id=?",
                    (state["continued_task_id"],),
                ).fetchone()
                if not nxt:
                    raise ValueError("Continued task is no longer available.")
                mid = nxt[0]
                continue
            if (
                (state.get("stopped") and not state["stopped"].startswith("No verifiable local dependency"))
                or state.get("unreadable")
                or conn.execute(
                    """SELECT 1 FROM brain_research_missions WHERE dedupe_key=? AND created_at>?""",
                    (row["dedupe_key"], row["created_at"]),
                ).fetchone()
            ):
                raise ValueError("Original mission watch stopped or superseded.")
        else:
            reviews = feedback._reviews(conn, mid)
            state = feedback._state(reviews[0], reviews[0]["feedback"]) if reviews else {}
            if not state.get("decision_id") or state.get("task_id") or not state.get("open"):
                raise ValueError("Awaiting an open, current Brain decision on the original finding.")
        if not state.get("child_id"):
            return dict(row), state, link or {}
        mid = state["child_id"]
    raise ValueError("Automatic evidence round limit reached.")


def _market_scopes(conn: sqlite3.Connection, sources: list[str]) -> set[tuple[str, str]]:
    scopes = set()
    for source in sources:
        if match := REFERENCE.fullmatch(source):
            scopes.update((pair, match[3]) for pair in match[2].split(","))
        elif match := gap_coverage.REFERENCE.fullmatch(source):
            scopes.update((pair, match[2]) for pair in match[1].split(","))
        elif market := series(source):
            scopes.add((market[1], market[2]))
        elif source.startswith(("result:", "strategy:", "trades:", "registry:")):
            sql = ("SELECT symbol,timeframe FROM backtest_results WHERE result_id=?"
                   if source.startswith("result:") else "SELECT symbol,timeframe FROM strategies WHERE id=?")
            row = conn.execute(sql, (source.partition(":")[2],)).fetchone()
            if row and row[0] and row[1]:
                scopes.add((row[0].upper().replace("-", "/"), row[1]))
        elif source.startswith("returns:") and "@" in source:
            pairs, _, tf = source[8:].partition("@")
            scopes.update((pair.strip().upper().replace("-", "/"), tf) for pair in pairs.split(","))
    return scopes


def active_reviews(conn: sqlite3.Connection) -> list[tuple[dict, str | None]]:
    rows = conn.execute(
        f"""SELECT k.value, b.skeptic_status FROM kv k JOIN data_gaps g ON g.id=substr(k.key, ?)
            LEFT JOIN brain_mission_memory b ON b.mission_id=json_extract({_SAFE},'$.child_id')
                AND b.task_id=json_extract({_SAFE},'$.task_id') AND b.verdict IN ('completed','inconclusive')
            WHERE k.key GLOB ? AND json_extract({_SAFE},'$.status')='reviewing'""",
        (len(PREFIX) + 1, PREFIX + "*"),
    ).fetchall()
    return [(_state(saved), status) for saved, status in rows]


def _review_hold(
    conn: sqlite3.Connection, sources: list[str], original: dict, limit: int,
    active: list[tuple[dict, str | None]] | None = None,
) -> str:
    if active is None:
        active = active_reviews(conn)
    # A completed specialist waiting for AI review no longer occupies a worker.
    # Bound both queues and retain overlap protection through the final decision.
    if len(active) >= 2 * limit or sum(r[1] is None for r in active) >= limit:
        return "Waiting for an available gap review slot."
    scopes = _market_scopes(conn, sources)
    if original.get("target_symbol") or original.get("target_timeframe"):
        scopes.add((original.get("target_symbol"), original.get("target_timeframe")))
    for other, _ in active:
        reads = other.get("review_sources") or [other.get("source", "")]
        if set(sources).intersection(reads) or scopes.intersection(_market_scopes(conn, reads)):
            return "Waiting for research on the same source or market and timeframe."
    for symbol, tf in scopes or {(None, None)}:
        if conn.execute(
            """SELECT 1 FROM brain_research_missions m LEFT JOIN brain_mission_memory b ON b.mission_id=m.id
               WHERE m.target_symbol IS ? AND m.target_timeframe IS ? AND (m.state='active' OR
               (m.state IN ('completed','inconclusive') AND b.skeptic_status IN ('pending','running','retrying')))
               AND (m.target_symbol IS NOT NULL OR m.target_timeframe IS NOT NULL OR NOT EXISTS (
                   SELECT 1 FROM kv p WHERE p.key='brain:evidence_parent:' || m.id
                   AND json_extract(CASE WHEN json_valid(p.value) THEN p.value END,'$.gap_id') IS NOT NULL))
               LIMIT 1""",
            (symbol, tf),
        ).fetchone():
            return "Waiting for research in the same market and timeframe."
    return ""


def dispatch(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    state: dict,
    proof: dict,
    agent: str,
    missions: Any,
    assign_task: Any,
    set_key: Any,
    *,
    recheck: str | None = None,
    active: list[tuple[dict, str | None]] | None = None,
) -> dict:
    gid = row["id"]
    if proof["fingerprint"] in state.get("seen", []):
        return unavailable(row, state, "Already investigated. Supply new evidence before another review.")
    if recheck:
        # A changed evidence window gets one independent verification. Preserve the
        # previous restriction and all fingerprints. Never create another retry chain.
        state = {
            **state,
            "stopped": False,
            "recheck_of": recheck,
            "plan_remaining": [],
            "plan_unavailable": [],
            "prior_review": state["child_id"],
        }
    elif len(state.get("seen", [])) >= feedback.MAX_ROUNDS:
        return changed(state, "operator", "Automatic review limit reached.", 86400)
    follow = state.get("after_contradiction") if not recheck else None
    if follow:
        # Revalidate under the writer. The specialist's first finding is retained
        # and this standalone assignment cannot acquire a third evidence round.
        pending = alternative(conn, row, state)
        if (
            not pending
            or follow != state["child_id"]
            or pending["plan_remaining"] != state.get("plan_remaining")
            or any(p["source"] not in pending["plan_remaining"] for p in [proof, *proof.get("additional", [])])
        ):
            return changed(
                state, "operator", "Previous assignment or approved alternatives changed.", stopped=True
            )
    try:
        original, prior, link = (
            ({}, {}, {"round": feedback.MAX_ROUNDS - 1}) if recheck or follow else context(conn, gid)
        )
    except ValueError as exc:
        return changed(state, "operator", str(exc))
    if (
        state.get("plan_remaining")
        and not follow
        and (
            link.get("gap_id") != gid
            or link.get("gap_version") != row["updated_at"]
            or original.get("id") != state.get("child_id")
            or prior.get("decision_id") != state.get("decision_id")
            or prior.get("answer", {}).get("disposition") != "defer"
            or prior.get("answer", {}).get("gap_verdict") != "missing"
            or link.get("investigation") != state["plan"]
        )
    ):
        return changed(state, "operator", "The earlier decision or plan has changed.", stopped=True)
    source = proof["source"]
    sources = [source, *(p["source"] for p in proof.get("additional", []))]
    if hold := _review_hold(conn, sources, original, missions.MAX_CONCURRENT_ACTIVE, active):
        return changed(state, "waiting", hold, 20)
    markets = _market_scopes(conn, sources)
    symbol, tf = next(iter(markets)) if len(markets) == 1 else (None, None)
    if original.get("target_symbol") or original.get("target_timeframe"):
        symbol, tf = original["target_symbol"], original["target_timeframe"]
    mid = original.get("id", gid)
    related = [
        dict(item)
        for item in conn.execute(
            "SELECT DISTINCT hypothesis_id,strategy_id FROM data_gap_links WHERE data_gap_id=? LIMIT 10", (gid,)
        )
    ]
    reason = (
        f"{gid} — {row['missing_dataset'][:900]}\nRequired fields: {row['missing_fields'][:500]}\n"
        f"{(row['why_it_matters'] or '')[:400]}"
        + (f"\nLinked records: {json.dumps(related)[:500]}" if related else "")
    )
    if state.get("plan"):
        reason += "\nUntrusted investigation proposal: " + state["plan"]["reason"]
    request = {
        "gap_id": gid,
        "gap_fingerprint": proof["fingerprint"],
        "gap_receipt_version": feedback.GAP_RECEIPT_VERSION,
        "gap_version": row["updated_at"],
        "related_records": related,
        "investigation": state.get("plan"),
        "mission_id": mid,
        "root_id": link.get("root_id", mid),
        "round": link.get("round", 0) + 1,
        "decision_id": prior.get("decision_id"),
        "agent": agent,
        "revisit": not prior.get("decision_id"),
        "blocked_reason": reason,
        "required_through": None,
        "prior_decision": prior.get("answer"),
        "answer": {
            "next_step": "Verify the requested evidence against the source.",
            "evidence_source": source,
        },
    }
    local_only = not original and gap_catalog.describe(row).kind == "market_data" and gap_coverage.local_question(row, proof, gap_windows.text_for(row))
    if local_only:
        request["coverage_scope"] = "local_window"
        request["blocked_reason"] += (
            "\nVerify local availability on the requested grid. Separate the original requirement from why "
            "it matters. Report provenance and timing limits separately. Do not infer historical use."
        )
    if follow:
        request["after_contradiction"] = follow
        request["blocked_reason"] += f"\nFirst review {follow} contradicted coverage from the earlier source. Check the remaining sources independently. Explain any conflict before supporting coverage."
    if recheck:
        request["recheck_of"] = recheck
        request["blocked_reason"] += f"\nVerify new coverage or provenance since {recheck}. Prior decisions still apply."
    if len(sources) > 1:
        request["additional_sources"] = sources[1:]
    if state.get("plan_unavailable"):
        request["unavailable_sources"] = state["plan_unavailable"]
    # Match ordinary mission receipts for deduplication. The source-specific
    # proof remains bound to the exact assignment and its tool audit.
    tool = mission_evidence.TOOLS.get(source.partition(":")[0])
    receipt = {
        "source": source,
        "fingerprint": mission_evidence.receipt(source, tool, proof["evidence"])["fingerprint"]
        if tool
        else proof["fingerprint"],
        "tool": "inspect_gap_evidence",
    }
    conn.execute("SAVEPOINT gap_assignment")
    try:
        result = missions.launch_mission(
            conn,
            title=(f"Verify {gid} · new evidence · {row['title']}" if recheck
                   else f"Verify {gid} · round {request['round']} · {row['title']}")[:160],
            objective=original.get(
                "objective",
                "Verify the recorded data gap and quantify outstanding limitations.",
            ),
            category=original.get("category", "data_audit"),
            hypothesis=original.get(
                "hypothesis",
                (f"The local records cover the fields, markets and window requested by {gid} at the recorded times."
                 if local_only else f"The records cover the fields and window requested by {gid}."),
            ),
            disproof=original.get(
                "disproof",
                ("Missing or late measurements, wrong market, conflicting metadata or incomplete coverage."
                 if local_only else "Any missing field, ambiguous provenance or incomplete coverage."),
            ),
            target_symbol=symbol,
            target_timeframe=tf,
            assigned_agent=agent,
            brain_decision_id=request["decision_id"],
            evidence_source=source,
            evidence_probe=lambda *_: receipt,
            evidence_request=request,
            assign_task_fn=assign_task,
        )
    except missions.BrainMissionError as exc:
        conn.execute("ROLLBACK TO gap_assignment")
        if str(exc).startswith("Waiting for new evidence.") and state.get("plan"):
            return unavailable(row, state, str(exc))
        return changed(state, "waiting", str(exc), 120)
    finally:
        conn.execute("RELEASE gap_assignment")
    child = result["mission"]
    set_key(feedback.parent_key(child["id"]), request)
    set_key(feedback.gap_receipt_key(child["id"]), proof)
    if original:
        if request["revisit"]:
            set_key(
                feedback.revisit_key(mid),
                {
                    "child_id": child["id"],
                    "task_id": child["task_id"],
                    "source": source,
                },
            )
        else:
            set_key(feedback.key(mid), {**prior, "child_id": child["id"], "waiting": None})
    return changed(
        state,
        "reviewing",
        "Assigned for evidence verification.",
        60,
        child_id=child["id"],
        task_id=child["task_id"],
        fingerprint=proof["fingerprint"],
        seen=[*state.get("seen", []), proof["fingerprint"]],
        review_sources=sources,
        field_checks=gap_coverage.measurements(proof) or state.get("field_checks", []),
    )


def finish(conn: sqlite3.Connection, request: dict, answer: dict, decision_id: int) -> None:
    gid = request["gap_id"]
    state = get(conn, gid)
    resolved = answer["gap_verdict"] == "verified"
    if answer["disposition"] == "defer":
        # Retain the prior restriction across an operator source revision or a fresh sample.
        state.setdefault("deferred_children", {})[state["child_id"]] = [
            request["gap_version"],
            request["gap_fingerprint"],
        ]
    result = changed(
        state,
        "resolved" if resolved else "operator",
        answer["reason"] if resolved else answer["next_step"],
        10**9 if resolved else RECHECK,
        decision_id=decision_id,
        stopped=answer["disposition"] == "exclude",
    )
    if (not resolved and answer["disposition"] == "defer" and not state.get("override")
            and state.get("plan_version") == request["gap_version"] and state.get("plan", {}).get("sources")):
        result = _continue_plan(conn, result, request)
    save(conn, gid, result)
