"""Shared helpers for the operator-managed system pause state."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from forven.db import _bump_kv_write_generation, _now, get_db_immediate, kv_get, kv_read_scope
from forven.system_mode_state import (
    MODE_AUTO, MODE_MANUAL, MODE_SEMI_AUTO, VALID_MODES, SYSTEM_STATE_KEY as _SYSTEM_STATE_KEY,
    coerce_bool as _coerce_bool, mode_and_generation, mode_from_generation, normalize_mode as _normalize_mode,
)

log = logging.getLogger(__name__)

_LEGACY_SYSTEM_PAUSED_KEY = "system_paused"


def _load_system_state() -> dict[str, Any]:
    raw = kv_get(_SYSTEM_STATE_KEY, {}) or {}
    return raw if isinstance(raw, dict) else {}


def get_system_pause_state() -> dict[str, Any]:
    """Return the canonical pause state while still honoring the legacy flag."""
    state = _load_system_state()
    if "paused" in state:
        paused = _coerce_bool(state.get("paused"), False)
    else:
        paused = _coerce_bool(kv_get(_LEGACY_SYSTEM_PAUSED_KEY, False), False)
    paused_at = state.get("paused_at")
    generation_paused_at = state.get("generation_paused_at")
    mode, generation_paused = mode_and_generation(state)
    return {
        "paused": paused,
        "paused_at": str(paused_at) if paused and paused_at else None,
        "generation_paused": generation_paused,
        "generation_paused_at": (
            str(generation_paused_at)
            if generation_paused and generation_paused_at
            else None
        ),
        "system_mode": mode,
        "system_mode_at": state.get("system_mode_at"),
    }


def is_system_paused() -> bool:
    return bool(get_system_pause_state().get("paused"))


def is_generation_paused() -> bool:
    return bool(get_system_pause_state().get("generation_paused"))


def get_system_mode() -> str:
    return str(get_system_pause_state()["system_mode"])


def is_autonomy_paused() -> bool:
    """True when the scheduler should skip autonomous jobs entirely (manual mode)."""
    return get_system_mode() == MODE_MANUAL


@contextmanager
def _edit_system_state(*, select_mode: bool = False) -> Iterator[dict[str, Any]]:
    """Serialize mode, halt and generation changes across all workers.

    Read only after acquiring SQLite's writer lock. A failed compatibility
    write or backlog transition must roll the entire change back.
    """
    from forven.system_mode_policy import sync_manual_mode_transition

    with get_db_immediate() as conn, kv_read_scope(connection=conn):
        state = _load_system_state()
        previous, _ = mode_and_generation(state)
        if "paused" not in state:
            state["paused"] = _coerce_bool(kv_get(_LEGACY_SYSTEM_PAUSED_KEY, False))
        state.setdefault("generation_paused", previous != MODE_AUTO)
        state["system_mode"] = previous
        yield state
        now = _now()
        conn.executemany(
            "INSERT OR REPLACE INTO kv (key, value, updated_at) VALUES (?, ?, ?)",
            [
                (_SYSTEM_STATE_KEY, json.dumps(state), now),
                (_LEGACY_SYSTEM_PAUSED_KEY, json.dumps(_coerce_bool(state["paused"])), now),
            ],
        )
        if select_mode or previous != state["system_mode"]:
            sync_manual_mode_transition(previous_mode=previous, current_mode=state["system_mode"], connection=conn)
    _bump_kv_write_generation()


def set_system_paused(
    paused: bool, *, paused_at: str | None = None,
    pool_emergency: dict[str, str | int] | None = None,
) -> dict[str, Any]:
    """Persist the canonical pause state and bridge the legacy key during rollout.

    The trading halt flag is orthogonal to the pipeline autonomy mode (see
    ``set_system_mode``). Toggling stop/start MUST NOT rewrite the mode: the
    legacy generation-flag derivation can only produce semi_auto/auto, so
    recomputing it here silently flipped a manually-frozen system out of
    manual and thawed the entire frozen backlog (B-28). The stored mode is
    preserved; flag-derivation only happens for legacy states that never
    persisted a mode.
    """
    normalized_paused = bool(paused)
    with _edit_system_state() as state:
        normalized_paused_at = None
        if normalized_paused:
            normalized_paused_at = str(paused_at or state.get("paused_at") or _now()).strip() or _now()
        # Resume does not erase this request. Only the signer can acknowledge
        # it, even if an operator resets the profile before the next read.
        if normalized_paused and pool_emergency:
            state["pool_emergency"] = pool_emergency
        state["paused"] = normalized_paused
        state["paused_at"] = normalized_paused_at
        state["system_mode_at"] = state.get("system_mode_at") or normalized_paused_at or _now()
    return {
        "paused": normalized_paused,
        "paused_at": normalized_paused_at,
    }


def set_generation_paused(
    paused: bool,
    *,
    paused_at: str | None = None,
) -> dict[str, Any]:
    """Persist the strategy-generation pause state.

    The generation toggle legitimately moves the mode between semi_auto
    (paused) and auto (resumed) — that pair IS the generation flag. It must
    never escalate OUT of manual, though: manual is an explicit operator
    freeze which cannot be inferred from the generation flag, so the old recompute
    silently flipped manual to FULL AUTO on resume-generation and thawed the
    frozen backlog (B-28). In manual mode the toggle is refused conservatively:
    mode stays manual and generation stays paused; the operator must change
    modes explicitly (``set_system_mode``) to re-enable autonomy.
    """
    normalized_paused = bool(paused)
    with _edit_system_state() as state:
        manual = state["system_mode"] == MODE_MANUAL
        if manual and not normalized_paused:
            log.warning("Generation remains paused in manual mode. Change system mode to enable autonomy.")
            normalized_paused = True
            paused_at = paused_at or state.get("generation_paused_at")
        normalized_paused_at = None
        if normalized_paused:
            normalized_paused_at = str(paused_at or state.get("generation_paused_at") or _now()).strip() or _now()
        state["generation_paused"] = normalized_paused
        state["generation_paused_at"] = normalized_paused_at
        if not manual:
            next_mode = mode_from_generation(normalized_paused)
            if next_mode != state["system_mode"]:
                state["system_mode_at"] = normalized_paused_at or _now()
            state["system_mode"] = next_mode
        state["system_mode_at"] = state.get("system_mode_at") or _now()
    return {
        "generation_paused": normalized_paused,
        "generation_paused_at": normalized_paused_at,
    }


class SystemModeChanged(RuntimeError):
    """Another operator changed the mode after this review opened."""


def set_system_mode(
    mode: str, *, changed_at: str | None = None, reviewed: tuple[str, str | None] | None = None,
) -> dict[str, Any]:
    """Persist the top-level pipeline autonomy mode.

    Pipeline mode (manual/semi_auto/auto) is orthogonal to the trading halt
    flag. Switching modes MUST NOT touch `paused` — that flag is operator-
    driven via stop_system/start_system/reset_trading_halt. Autonomous job
    scheduling is gated by mode directly (`is_autonomy_paused()`), not by
    the shared pause flag.
    """
    normalized = _normalize_mode(mode)
    if normalized is None:
        raise ValueError(
            f"invalid system mode: {mode!r} (expected one of {VALID_MODES})"
        )
    generation_paused = normalized != MODE_AUTO
    with _edit_system_state(select_mode=True) as state:
        # Compare under the same writer lock that freezes or thaws the queues.
        # A preflight GET alone can race a second operator's confirmation.
        if reviewed is not None and reviewed != (state["system_mode"], state.get("system_mode_at")):
            raise SystemModeChanged("Autonomy changed. Review the current mode before switching.")
        timestamp = str(changed_at or _now()).strip() or _now()
        system_paused = _coerce_bool(state.get("paused"), False)
        state["system_mode"] = normalized
        state["system_mode_at"] = timestamp
        state["generation_paused"] = generation_paused
        state["generation_paused_at"] = timestamp if generation_paused else None
    return {
        "system_mode": normalized,
        "system_mode_at": timestamp,
        "paused": system_paused,
        "paused_at": state.get("paused_at"),
        "generation_paused": generation_paused,
        "generation_paused_at": state["generation_paused_at"],
    }


__all__ = [
    "MODE_AUTO",
    "MODE_MANUAL",
    "MODE_SEMI_AUTO",
    "VALID_MODES",
    "get_system_mode",
    "get_system_pause_state",
    "is_autonomy_paused",
    "is_generation_paused",
    "is_system_paused",
    "set_generation_paused",
    "set_system_mode",
    "set_system_paused",
]
