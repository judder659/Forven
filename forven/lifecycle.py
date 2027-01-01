"""Process lifecycle hooks: graceful shutdown.

Forven runs as a Tauri sidecar. When the user closes the desktop window,
Tauri sends SIGTERM to the Python process (or SIGBREAK on Windows). uvicorn
catches the signal and runs the FastAPI ``lifespan`` teardown — that's the
single moment we have to flush state cleanly before exit.

What "graceful" means here:
- ``status='running'`` agent tasks become ``status='interrupted'`` so the
  next app open can offer to resume them (T08). Marking them ``failed``
  would discard recoverable progress; leaving them ``running`` would make
  ``recover_stale_running_tasks`` retry them blindly.
- Provider HTTP clients are torn down by their own owners (httpx contexts).
- DB connections close via ``get_db()``'s ``with`` blocks — nothing to do.

This module exposes a single function intended to be called from the
FastAPI lifespan teardown. It is idempotent: calling it twice on a
process that has already shut down is a no-op (no rows to update).
"""

from __future__ import annotations

import logging

from forven.db import is_auto_resumable, resume_interrupted_tasks_on_startup
from forven.task_progress import mark_interrupted

log = logging.getLogger("forven.lifecycle")


def mark_in_flight_tasks_interrupted() -> int:
    """Flip every ``status='running'`` agent task to ``'interrupted'``.

    Called from the FastAPI lifespan teardown right after the runtime
    workers stop. Returns the row count for telemetry / logging.

    Errors are swallowed (logged) so a failure here cannot block process
    exit — the alternative is the OS sending SIGKILL after a timeout.
    """
    try:
        count = mark_interrupted()
        if count:
            log.info(
                "Graceful shutdown: marked %d in-flight task(s) as interrupted "
                "(resumable on next app open)",
                count,
            )
        return count
    except Exception as exc:
        log.warning("mark_in_flight_tasks_interrupted failed: %s", exc)
        return 0


__all__ = [
    "is_auto_resumable",
    "mark_in_flight_tasks_interrupted",
    "resume_interrupted_tasks_on_startup",
]
