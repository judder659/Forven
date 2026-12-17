"""Count successful local previews of internally assigned strategy ideas.

Each request contributes its observed search breadth once per task. This is
an estimate of how many choices the developer saw, without assuming those
choices were independent. Persist only digests and counts, never tool inputs.
"""

from __future__ import annotations

import hashlib
import json


def preview_fingerprint(kind: str, request: dict) -> str | None:
    """Include the tool identity and canonical JSON, independently of key order."""
    if not isinstance(kind, str) or not kind.strip() or not isinstance(request, dict):
        return None
    try:
        canonical = json.dumps([kind, request], sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return None
    return hashlib.sha256(canonical.encode()).hexdigest()


def discovery_counts(rows: list[tuple[dict | None, dict | None]]) -> tuple[int, int]:
    """Read the largest frozen totals for this candidate's one originating task.

    Each optimizer run includes every preview already seen by that task.
    Summing snapshots would count the same earlier previews repeatedly.
    """
    comparisons = previews = 0
    for _, config in rows:
        study = (config or {}).get("discovery")
        if not isinstance(study, dict):
            continue
        if type(study.get("trials")) is int:
            comparisons = max(comparisons, study["trials"])
        if type(study.get("preview_trials")) is int:
            previews = max(previews, study["preview_trials"])
    return comparisons, previews
