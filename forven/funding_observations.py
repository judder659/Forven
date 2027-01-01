"""Shared paper funding observation records, independent of the scanner and review logic."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone


def fingerprint(data: object) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def observation(start: object, end: object, asset: str, source: str = "unknown") -> dict:
    return dict(version=1, asset=asset, venue=source, required_from=str(start), required_until=str(end),
                observed_at=datetime.now(timezone.utc).isoformat(), method="integrated_bars")
