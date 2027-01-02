"""Classify related reports separately from the much stricter write identity.

The catalog is a projection of the durable reports. It never transfers a verdict,
changes an evidence receipt or merges two historical rows.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from functools import lru_cache
from typing import NamedTuple

KINDS = ("market_data", "validation", "telemetry", "software", "research", "other")
_PAIR = re.compile(r"\b([a-z0-9]{1,18})[/_-]usdt\b")
_TF = re.compile(r"\b[1-9]\d{0,3}[mhdw]\b")
_ALIASES = {
    "funding rate": "funding_rate",
    "funding rates": "funding_rate",
    "funding_rates": "funding_rate",
    "open interest": "open_interest",
    "long short ratio": "ls_ratio",
    "long_short_ratio": "ls_ratio",
    "taker buy sell ratio": "taker_buy_sell_ratio",
    "long liquidations": "long_liq_usd",
    "short liquidations": "short_liq_usd",
}
_FEEDS = {
    "funding_rate",
    "open_interest",
    "ls_ratio",
    "taker_buy_sell_ratio",
    "long_liq_usd",
    "short_liq_usd",
    "liq_imbalance",
    "basis",
    "iv_btc",
    "iv_eth",
    "btc_close",
    "ohlcv",
}
_ALIAS = re.compile(r"\b(?:" + "|".join(map(re.escape, _ALIASES)) + r")\b")
_WORDS = re.compile(
    r"\b(?:missing|unavailable|absent|incomplete|needed|requires?|no|local|coverage|data|dataset|history|historical|feed|series|column|enrichment|for|on|at|over|from|the|is|and|of|to|through|utc|window|in)\b"
)
_DATES = re.compile(r"\b\d{4}-\d{2}(?:-\d{2})?\b")
_SCOPE = re.compile(
    r"\b(?:s\d{4,}|e\d{3,}|hyp-[\w-]+|bt_[\w-]+|gw_[\w-]+|dataset-\d+|binance\w*|hyperliquid|okx|bybit|spot|perp(?:etual)?|coinbase|live|paper|backtest|holdout|validation|routing|provenance|as.of|latest|current|today|last|past|yesterday)\b"
)
_CATEGORY = re.compile(
    r"(?:missing|historical|insufficient|unavailable|incomplete|market|input|local|coverage|derivatives?|feature|signal|data|dataset|enrichment|feed|history|columns?|fields?|gap|funding|stream|_| )+"
)
_THEMES = (
    (
        "software",
        "defect",
        r"\b(?:bug|software defect|code defect|implementation error|tool error|api error|serialization|schema mismatch|infrastructure|traceback|broken tool|tool failure|software)\b",
    ),
    (
        "telemetry",
        "protection",
        r"\b(?:stop orders?|protective stops?|stop loss|trigger orders?|exchange native stops?)\b",
    ),
    (
        "telemetry",
        "account",
        r"\b(?:telemetry|ledger|unrealized|mark to market|open positions?|live pnl|live performance|account equity|live orders?|position size|wallet balance|reconciliation)\b",
    ),
    (
        "research",
        "specification",
        r"\b(?:extrapolation|source specification|strategy specification|unspecified|source rules?|entry rules?|exit rules?|source code unavailable|source video)\b",
    ),
    (
        "research",
        "sample",
        r"\b(?:signal frequency|too few (?:trades|signals|samples|(?:liquidation )?events)|insufficient (?:trades|events|sample)|small sample|sample size|statistical power|research limitation|research constraint|insufficient signals)\b",
    ),
    ("research", "sample", r"\b(?:signal generation failure|no signals|zero trades)\b"),
    ("validation", "walk_forward", r"\b(?:walk forward|wfa)\b"),
    (
        "validation",
        "run",
        r"\b(?:gauntlet|parameter jitter|metric integrity|validation evidence|backtest (?:receipt|result|artifact)|lifecycle evidence|strategy provenance|gate receipt|run matched|scored window|validation artifact|run receipt|saved result|engine trace)\b",
    ),
    (
        "market_data",
        "feed",
        r"\b(?:enrichment|funding|open interest|ohlcv|taker|liquidations?|ls ratio|basis|iv btc|iv eth|candles?|order book|market data|price history|on chain|options data|derivatives|candle history)\b",
    ),
    (
        "validation",
        "run",
        r"\b(?:validation|backtest|provenance|audit trail|missing evidence)\b",
    ),
    (
        "research",
        "research",
        r"\b(?:research|hypothesis|study design|methodology|statistical|benchmark specification)\b",
    ),
)
_RULES = [(kind, theme, re.compile(pattern)) for kind, theme, pattern in _THEMES]


class Facet(NamedTuple):
    kind: str
    group: str
    label: str


def _digest(parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def _words(value: str) -> str:
    return " ".join(value.casefold().split())


def _fields(raw: str) -> tuple[str, ...]:
    try:
        values = json.loads(raw)
    except (TypeError, ValueError):
        return ()
    if not isinstance(values, list):
        return ()
    return tuple(
        sorted(
            {_ALIASES.get(_words(f), _words(f)) for f in values if isinstance(f, str)}
        )
    )


def _normalized(text: str) -> str:
    return _ALIAS.sub(lambda m: _ALIASES[m[0]], _PAIR.sub(r"\1/usdt", _words(text)))


@lru_cache(maxsize=16384)
def facet(category: str, dataset: str, fields: str, title: str) -> Facet:
    body = _normalized(dataset + " " + title)
    names = _fields(fields)
    text = re.sub(r"[_-]+", " ", _words(category) + " " + body + " " + " ".join(names))
    kind, theme = next(((k, t) for k, t, p in _RULES if p.search(text)), ("other", ""))
    if kind == "other" and set(names) & _FEEDS:
        kind, theme = "market_data", "feed"
    pairs = sorted({s.upper() + "/USDT" for s in _PAIR.findall(body)})
    tfs = sorted(set(_TF.findall(body)))
    # Group shared symptoms, including requests for different periods. Each
    # member retains its original dates, owner, evidence, status and actions.
    if kind == "market_data":
        feeds = sorted(
            set(names) & _FEEDS or set(re.findall(r"\b[a-z_]+\b", body)) & _FEEDS
        )
        if not feeds:
            feeds = [
                name
                for name in ("funding", "liquidation", "taker", "ohlcv")
                if name in body
            ]
        if feeds:
            return Facet(
                kind,
                _digest((kind, pairs, tfs, feeds)),
                " · ".join(pairs + tfs + feeds),
            )
    if kind in {"telemetry", "validation", "research"} and names:
        return Facet(
            kind,
            _digest((kind, theme, pairs, tfs, names)),
            " · ".join(pairs + tfs + list(names))[:150],
        )
    return Facet(kind, _digest((kind, _normalized(dataset), names)), dataset[:145])


def describe(row: sqlite3.Row) -> Facet:
    return facet(
        row["category"],
        row["missing_dataset"],
        row["missing_fields"],
        row["title"] if "title" in row.keys() else "",
    )


def needs_owner(title: str, dataset: str, why: str | None) -> bool:
    return bool(
        re.search(
            r"\b(?:backtests?|validation|receipt|execution|trade|order|live|paper|routing|provenance|strategy|scored|result)\b",
            _words(" ".join((title, dataset, why or ""))),
        )
    )


def identity(
    category: str, dataset: str, fields: str, title: str, why: str | None
) -> str:
    """Only collapse phrasing variants for a fully understood coverage request."""
    info = facet(category, dataset, fields, title)
    names = _fields(fields)
    body = _normalized(dataset)
    context = _normalized(title + " " + (why or ""))
    combined = body + " " + context
    request = body + " " + _normalized(title)
    dates = _DATES.findall(request)
    # Retain case in references, paths and provider IDs.
    if re.search(
        r"(?:source:|required through:|workspace:|result:|series:|aligned:|https?://)",
        combined,
    ):
        return _digest((info.kind, category.casefold(), dataset, names, title, why))
    if (
        info.kind == "market_data"
        and _CATEGORY.fullmatch(_words(category))
        and names
        and set(names) <= _FEEDS
        and len(set(_PAIR.findall(body))) == len(set(_PAIR.findall(request))) == 1
        and len(set(_TF.findall(body))) == len(set(_TF.findall(request))) == 1
        and not _SCOPE.search(request)
        and not re.search(r"\buntil\b", request)
    ):
        rest = _DATES.sub(" ", _TF.sub(" ", _PAIR.sub(" ", request)))
        rest = _WORDS.sub(" ", rest)
        for name in names:
            rest = re.sub(r"\b" + re.escape(name) + r"\b", " ", rest)
        if "funding_rate" in names:
            rest = re.sub(r"\bfunding\b", " ", rest)
        if not re.search(r"[\w<>%]", rest.replace("->", "").replace("=>", "")) and len(
            set(dates)
        ) in {0, 2}:
            return _digest(
                (
                    "coverage",
                    info.group,
                    list(dict.fromkeys(dates)),
                    _normalized(why or ""),
                )
            )
    # Retain unfamiliar qualifications. Dates, venue, run, order, and source
    # restrictions can occur in the title or rationale, not just the dataset.
    heading = _normalized(title)
    # A ledger request can be re-titled without changing the requested
    # measurements. Keep any new qualifier that is absent from its description.
    repeated_ledger = info.kind == "telemetry" and set(re.findall(r"\w+", heading)) <= (
        set(re.findall(r"\w+", body))
        | {"missing", "same", "requested", "again", "unavailable"}
    )
    scoped = (
        (info.kind != "market_data" and not repeated_ledger)
        or _SCOPE.search(heading)
        or _PAIR.search(heading)
        or re.search(r"[\d:/@]|\b(?:source|exchange|venue)\b", heading)
        or (set(re.findall(r"\b[a-z_]+\b", heading)) & _FEEDS) - set(names)
    )
    return _digest(
        (
            info.kind,
            _words(category),
            body,
            names,
            context if scoped else _words(why or ""),
        )
    )


def has_owner_link(
    conn: sqlite3.Connection, gap_id: str, hypothesis_id: str | None, strategy_id: str | None,
) -> bool:
    return bool(
        (hypothesis_id or strategy_id)
        and conn.execute(
            """SELECT 1 FROM data_gap_links WHERE data_gap_id=?
               AND hypothesis_id IS ? AND strategy_id IS ? LIMIT 1""",
            (gap_id, hypothesis_id, strategy_id),
        ).fetchone()
    )


def find_report(
    conn: sqlite3.Connection,
    *,
    title: str,
    category: str,
    dataset: str,
    fields: list[str],
    why: str | None,
    owner: str,
    mission_links: dict | None = None,
    hypothesis_id: str | None = None,
    strategy_id: str | None = None,
) -> tuple[str, sqlite3.Row | None]:
    """Indexed fast path for new reports. Check original keys without rewriting the backlog."""
    raw = json.dumps(fields)
    fingerprint = identity(category, dataset, raw, title, why)
    key = "scope2:" + _digest((fingerprint, owner))
    row = conn.execute("SELECT * FROM data_gaps WHERE dedupe_key=?", (key,)).fetchone()
    if (
        not row
        and why
        and not _SCOPE.search(_words(why))
        and not re.search(
            r"[\d:/@]|\b(?:venue|source|exchange|provider|only|window|before|after|since)\b",
            why,
            re.I,
        )
    ):
        # Adding the first rationale revises an existing report if its original
        # assignment and base description match. Never replace an existing rationale.
        bare = identity(category, dataset, raw, title, None)
        row = conn.execute(
            "SELECT * FROM data_gaps WHERE dedupe_key=? AND why_it_matters IS NULL",
            ("scope2:" + _digest((bare, owner)),),
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE data_gaps SET dedupe_key=? WHERE id=?", (key, row["id"])
            )
    if row:
        return key, row
    if mission_links is not None:
        # A previously linked report may still have its original JSON key.
        for gap_id in mission_links:
            candidate = conn.execute(
                "SELECT * FROM data_gaps WHERE id=? AND dedupe_key LIKE '{%'", (gap_id,)
            ).fetchone()
            if (
                candidate
                and identity(
                    candidate["category"],
                    candidate["missing_dataset"],
                    candidate["missing_fields"],
                    candidate["title"],
                    candidate["why_it_matters"],
                )
                == fingerprint
            ):
                return candidate["dedupe_key"], candidate
        return key, None
    # Previous versions keyed reports on free-form category and description.
    # Match one field as a cheap prefilter, including aliases and reordered lists.
    names = _fields(raw)
    variants = (
        ([names[0]] + [k for k, v in _ALIASES.items() if v == names[0]])
        if names
        else []
    )
    predicates = (
        " OR ".join("instr(lower(missing_fields),?)>0" for _ in variants)
        or "missing_fields='[]'"
    )
    for candidate in conn.execute(
        f"""
        SELECT * FROM data_gaps WHERE dedupe_key LIKE '{{%'
          AND (lower(trim(missing_dataset))=? OR {predicates})
        ORDER BY created_at,id
    """,
        (dataset.lower(), *variants),
    ):
        if (
            identity(
                candidate["category"],
                candidate["missing_dataset"],
                candidate["missing_fields"],
                candidate["title"],
                candidate["why_it_matters"],
            )
            != fingerprint
        ):
            continue
        if (
            owner
            and not conn.execute(
                """SELECT 1 FROM data_gap_links WHERE data_gap_id=?
            AND coalesce(strategy_id,hypothesis_id)=?""",
                (candidate["id"], owner),
            ).fetchone()
        ):
            continue
        # A prior mission link prevents assigning this legacy report to a new
        # owner. An already-linked owner can still repeat the same report.
        if conn.execute(
            """SELECT 1 FROM kv WHERE key GLOB 'brain:mission_gaps:*'
            AND instr(value,?)>0""",
            (candidate["id"],),
        ).fetchone() and not has_owner_link(conn, candidate["id"], hypothesis_id, strategy_id):
            continue
        return candidate["dedupe_key"], candidate
    return key, None


def brief(
    conn: sqlite3.Connection,
    agent: str,
    *,
    symbol: str | None = None,
    timeframe: str | None = None,
    strategy: str | None = None,
    include_all: bool = False,
) -> str:
    """A bounded reminder from persistent, still-open reports. Never inject agent prose."""
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='data_gap_links'"
    ).fetchone():
        return ""
    symbol = str(symbol or "").upper()
    strategy = str(strategy or "")
    rows = conn.execute(
        """
        SELECT g.*,l.strategy_id FROM data_gaps g LEFT JOIN data_gap_links l ON g.id=l.data_gap_id
        LEFT JOIN kv k ON k.key='brain:gap_resolution:'||g.id
        WHERE (? OR l.requested_by_agent_id=? OR l.strategy_id=? OR (?<>'' AND instr(upper(g.missing_dataset||' '||g.title),?)>0))
          AND (k.key IS NULL OR CASE WHEN json_valid(k.value) THEN
            json_extract(k.value,'$.status') IS NOT 'resolved' OR json_extract(k.value,'$.version') IS NOT g.updated_at END)
        ORDER BY (l.strategy_id IS ?) DESC, instr(upper(g.missing_dataset||' '||g.title),?)>0 DESC, g.created_at DESC LIMIT 128
    """,
        (include_all, agent, strategy, symbol, symbol, strategy, symbol),
    ).fetchall()
    selected = {}
    for row in rows:
        info = describe(row)
        if info.group in selected or not re.fullmatch(r"GAP-[a-f0-9]{12}", row["id"]):
            continue
        text = _normalized(row["missing_dataset"] + " " + row["title"])
        pairs = sorted({s.upper() + "/USDT" for s in _PAIR.findall(text)})
        intervals = sorted(set(_TF.findall(text)))
        if symbol and (
            symbol not in pairs
            or timeframe
            and intervals
            and timeframe not in intervals
        ):
            continue
        owner = row["strategy_id"] or ""
        if not re.fullmatch("S[0-9]+", owner):
            owner = ""
        fields = sorted(set(_fields(row["missing_fields"])) & _FEEDS)
        selected[info.group] = " ".join(
            [
                row["id"],
                info.kind,
                owner,
                *pairs[:3],
                *intervals[:2],
                *fields[:5],
                *_DATES.findall(text)[:2],
            ]
        ).strip()
        if len(selected) >= 6:
            break
    if not selected:
        return ""
    return (
        "\n\n# Related open evidence requests\n"
        "Check current evidence before relying on these reports. Cite the existing gap ID for the same "
        "unchanged blocker. Record a new requirement or a new affected owner once, with exact fields, "
        "source and dates. Never infer that a different run, market or window is covered.\n"
        + "\n".join(selected.values())
    )
