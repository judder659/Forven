"""Keep operator-reviewed live position limits exact at the storage boundary."""

import json
import math
import sqlite3
from datetime import datetime, timezone
from typing import Annotated

from pydantic import AfterValidator, Field

KEY = "forven:live:asset_ceilings"
UNAVAILABLE = (
    "Live position ceilings could not be verified. New live entries are blocked. "
    "Check database access and the saved caps in Risk before resuming."
)


class PositionCapsUnavailable(ValueError):
    """The ledger could not be verified. This is different from an absent cap."""

    def __init__(self) -> None:
        super().__init__(UNAVAILABLE)


def _whole_cents(value: float) -> float:
    # The risk ledger stores dollars rounded to two places. Reject fractional
    # cents before approval so rounding cannot remove or raise the limit.
    if round(value, 2) != value:
        raise ValueError("Use dollars and whole cents for a live position cap.")
    return value


LivePositionCap = Annotated[
    float,
    Field(ge=0.01, strict=True, allow_inf_nan=False),
    AfterValidator(_whole_cents),
]


def valid_amount(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value) and value >= 0.01 and round(value, 2) == value
    except OverflowError:
        return False


def _load(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (KEY,)).fetchone()
    if row is None:
        return {}
    try:
        caps = json.loads(row["value"])
    except (TypeError, ValueError, RecursionError) as exc:
        raise PositionCapsUnavailable() from exc
    if not isinstance(caps, dict):
        raise PositionCapsUnavailable()
    return caps


def _verify(caps: dict) -> None:
    for sid, entry in caps.items():
        if not sid.strip() or not isinstance(entry, dict) or not valid_amount(entry.get("ceiling_usd")):
            raise PositionCapsUnavailable()


def read_caps(conn: sqlite3.Connection) -> dict:
    caps = _load(conn)
    _verify(caps)
    return caps


def _save(conn: sqlite3.Connection, caps: dict) -> None:
    _verify(caps)
    try:
        payload = json.dumps(caps, allow_nan=False)
    except (ValueError, RecursionError) as exc:
        raise PositionCapsUnavailable() from exc
    conn.execute(
        "INSERT OR REPLACE INTO kv (key, value, updated_at) VALUES (?, ?, ?)",
        (KEY, payload, datetime.now(timezone.utc).isoformat()),
    )


def save_cap(
    conn: sqlite3.Connection, sid: str, amount: float | None, *, asset: str | None, actor: str | None, changed_at: str,
) -> dict:
    """Replace one cap inside the caller's writer transaction."""
    if not sid:
        raise ValueError("strategy_id is required")
    if amount is not None and not valid_amount(amount):
        raise ValueError("ceiling_usd must be a positive dollar amount in whole cents")
    caps = _load(conn)
    if amount is None:
        caps.pop(sid, None)
    else:
        caps[sid] = {
            "ceiling_usd": float(amount),
            "asset": str(asset or "").strip().upper() or None,
            "set_by": str(actor or "operator"),
            "set_at": changed_at,
        }
    # Validate after replacing the target so a bad legacy cap can be repaired.
    _save(conn, caps)
    return caps.get(sid, {})


def revoke_terminal_caps(conn: sqlite3.Connection, terminal: set[str]) -> list[str]:
    """Check and remove only terminal or deleted strategies in a single snapshot."""
    caps = read_caps(conn)
    ids = [sid for sid in caps if not sid.startswith(("bot:", "basket:"))]
    dead = []
    # Stay below SQLite's host parameter limit without a query per strategy.
    for offset in range(0, len(ids), 500):
        batch = ids[offset:offset + 500]
        rows = conn.execute(
            "SELECT id, LOWER(COALESCE(stage, status, '')) FROM strategies "
            f"WHERE id IN ({','.join('?' for _ in batch)})", batch,
        )
        keep = {row[0] for row in rows if row[1] not in terminal}
        dead.extend(sid for sid in batch if sid not in keep)
    if dead:
        for sid in dead:
            del caps[sid]
        _save(conn, caps)
    return dead
