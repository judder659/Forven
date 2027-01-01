"""Interpret autonomy settings without the runtime or profile writer."""

from __future__ import annotations

import json
import sqlite3

SYSTEM_STATE_KEY = "system_state"
MODE_MANUAL = "manual"
MODE_SEMI_AUTO = "semi_auto"
MODE_AUTO = "auto"
VALID_MODES = (MODE_MANUAL, MODE_SEMI_AUTO, MODE_AUTO)


def normalize_mode(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower().replace("-", "_")
    return normalized if normalized in VALID_MODES else None


def coerce_bool(value: object, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on", "y"}:
            return True
        if normalized in {"0", "false", "no", "off", "n"}:
            return False
    return bool(default)


def mode_from_generation(generation_paused: bool) -> str:
    """Legacy profiles without a mode used the generation flag for autonomy."""
    return MODE_SEMI_AUTO if generation_paused else MODE_AUTO


def mode_and_generation(state: object) -> tuple[str, bool]:
    """A saved mode wins. Fresh profiles begin in Manual with generation paused."""
    if not isinstance(state, dict):
        state = {}
    mode = normalize_mode(state.get("system_mode"))
    generation = coerce_bool(state.get("generation_paused"))
    if mode is not None:
        return mode, generation
    if "paused" not in state and "generation_paused" not in state:
        return MODE_MANUAL, True
    return mode_from_generation(generation), generation


def read_system_mode(conn: sqlite3.Connection) -> str:
    """Read mode on the caller's connection, including within a claim transaction."""
    try:
        row = conn.execute("SELECT value FROM kv WHERE key=?", (SYSTEM_STATE_KEY,)).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table: kv" not in str(exc).lower():
            raise
        row = None
    value = row[0] if row else None
    if isinstance(value, (str, bytes, bytearray)):
        value = json.loads(value)
    return mode_and_generation(value)[0]
