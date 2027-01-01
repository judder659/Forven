"""Stable economic identities and separate, selection-only behavioral diagnostics."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any

PREFIX = "forven:experiment:v1:"


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str).encode()
    ).hexdigest()[:32]


def declare(
    conn: sqlite3.Connection,
    idea: dict,
    study: dict | None = None,
    design: dict | None = None,
) -> dict:
    from forven.strategies.idea_readiness import detected_inputs

    study, design = study or {}, design or {}
    parent = idea.get("derived_from_hypothesis_id")
    if parent:
        original = conn.execute(
            "SELECT id FROM hypotheses WHERE id=? OR display_id=?", (parent, parent)
        ).fetchone()
        if original:
            parent = original[0]
    mechanism = study.get("mechanism_id") or " ".join(
        re.findall(r"\w+", idea["mechanism"].casefold())
    )
    inputs, external = detected_inputs(idea["mechanism"] + " " + idea["market_thesis"])
    key = digest(["mechanism", mechanism])
    if parent:
        saved = conn.execute(
            "SELECT value FROM kv WHERE key=?", (PREFIX + parent,)
        ).fetchone()
        key = json.loads(saved[0])["lineage"] if saved else digest(["parent", parent])
    direction = (design.get("params") or {}).get("direction")
    declaration = design.get("declaration") or {}
    data = dict(
        lineage=key,
        mechanism=mechanism,
        inputs=sorted(set(inputs + external)),
        parent=parent,
        comparator=declaration.get("primary_outcome")
        or "Same entry opportunity without the added condition",
        horizon_bars=study.get("horizon", 6 if design else None),
        direction=direction or ("event_side" if design else "undeclared"),
        markets=idea["target_assets"],
        timeframes=idea["target_timeframes"],
        abandon=idea.get("disproof")
        or "Stop if incremental net return fails under doubled costs",
        screen_trials=study.get("trials", 0),
        task_id=study.get("task_id"),
        variants=declaration.get("variants", []),
    )
    conn.execute(
        "INSERT OR IGNORE INTO kv(key,value) VALUES (?,?)",
        (PREFIX + idea["id"], json.dumps(data)),
    )
    return data


def identities(conn: sqlite3.Connection) -> dict[str, str]:
    return {
        r[0]: r[1]
        for r in conn.execute(
            """
        SELECT s.id,json_extract(k.value,'$.lineage') FROM strategies s
        JOIN kv k ON k.key=? || s.hypothesis_id WHERE json_valid(k.value)
        """,
            (PREFIX,),
        )
        if r[1]
    }


def behavior(
    trades: list[dict], start: datetime, end: datetime
) -> dict[str, Any] | None:
    """Signed entries and occupied UTC hours. Censor intervals crossing selection boundaries."""
    from forven.transition_evidence import evidence_timestamp

    points, held = set(), set()
    for row in trades:
        a = evidence_timestamp(row.get("entry_time"))
        b = evidence_timestamp(row.get("exit_time"))
        side = row.get("direction", row.get("side"))
        if not a or not b or side not in ("long", "short") or not start <= a < b <= end:
            continue
        points.add((a.astimezone(timezone.utc).isoformat(), side))
        held.update(
            (t, side)
            for t in range(
                int(a.timestamp() // 3600), int((b.timestamp() - 0.001) // 3600) + 1
            )
        )
    if not points:
        return None
    return {
        "id": digest([sorted(points), sorted(held)]),
        "entries": sorted(points),
        "hours": sorted(held),
        "start": start.isoformat(),
        "end": end.isoformat(),
    }


def overlap(left: dict, right: dict) -> dict[str, float] | None:
    if any(left[k] != right[k] for k in ("start", "end")):
        return None
    result = {}
    for key in ("entries", "hours"):
        a, b = set(map(tuple, left[key])), set(map(tuple, right[key]))
        if not a or not b:
            return None
        result[key] = len(a & b) / len(a | b)
    return result
