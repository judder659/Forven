"""Read full-resolution scored ledgers. A chart is never a source of daily observations."""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

from forven.result_artifacts import open_result_file

DAY = 86400
METHOD = "utc_close_to_close_v1"
Interval = tuple[float, float, int]
log = logging.getLogger(__name__)


def finite(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def timestamp(value: object) -> float | None:
    if isinstance(value, (int, float)):
        stamp = finite(value)
        if stamp is None or stamp <= 0:
            return None
        return stamp / 1000 if stamp > 1e11 else stamp
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


@dataclass(frozen=True)
class Window:
    """All inputs to a single-series projection, independent of portfolio membership."""

    profile: str
    revision: str
    start: float
    end: float
    step: int
    initial: float
    trades: int
    method: str = METHOD


@dataclass(frozen=True)
class FileRevision:
    path: str
    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int
    links: int
    sha256: str | None = None

    @classmethod
    def _metadata(cls, path: str, sha256: str | None) -> FileRevision:
        info = os.lstat(path)
        return cls(path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink,
                   sha256)

    @classmethod
    def inspect(cls, path: str, sha256: str | None = None) -> FileRevision:
        """Verify bytes before any cache hit, including on coarse timestamp filesystems."""
        source = cls._metadata(path, sha256)
        if sha256 is not None:
            with open(path, "rb", opener=open_result_file) as fh:
                if hashlib.file_digest(fh, "sha256").hexdigest() != sha256:
                    raise ValueError("artifact_content_mismatch")
            source.check_unchanged()
        return source

    def check_unchanged(self) -> None:
        if self != self._metadata(self.path, self.sha256):
            raise ValueError("changed_during_read")

    def load(self) -> list[dict[str, Any]]:
        with open(self.path, "rb", opener=open_result_file) as fh:
            payload = fh.read()
        # Parse exactly the verified bytes, even if the path was swapped
        # between the cache lookup and this cold projection.
        if self.sha256 is not None and hashlib.sha256(payload).hexdigest() != self.sha256:
            raise ValueError("artifact_content_mismatch")
        rows = json.loads(payload)
        if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
            raise ValueError("invalid_rows")
        self.check_unchanged()
        return rows


def _project_equity(source: FileRevision, window: Window | None) -> dict[int, float]:
    """Bar timestamps label the OPEN. Only complete UTC close-to-close intervals count.

    Never bridge a missing bar. Two equal marks yield an observed zero return.
    A gap requires a new close before a subsequent day can be measured.
    """
    started = time.monotonic()
    rows = source.load()
    step = window.step if window else DAY
    if step <= 0 or DAY % step:
        raise ValueError("unsupported_cadence")
    previous_time = previous_close = None
    daily: dict[int, float] = {}
    for row in rows:
        stamp = timestamp(row.get("timestamp"))
        equity = finite(row.get("equity"))
        if stamp is None or stamp % step or equity is None or equity <= 0:
            raise ValueError("invalid_equity_point")
        if window and finite(row.get("initial_equity")) != window.initial:
            raise ValueError("initial_equity_mismatch")
        if previous_time is None:
            if window and stamp != window.start:
                raise ValueError("wrong_window")
        elif stamp <= previous_time:
            raise ValueError("non_increasing_time")
        elif stamp != previous_time + step:
            previous_close = None
        if (stamp + step) % DAY == 0:
            if previous_close is not None:
                ret = (equity - previous_close) / previous_close
                if not math.isfinite(ret):
                    raise ValueError("invalid_return")
                daily[int(stamp // DAY)] = ret
            previous_close = equity
        previous_time = stamp
    if window and previous_time != window.end:
        raise ValueError("wrong_window")
    log.debug("Projected %d bars into %d daily returns in %.3fs", len(rows), len(daily), time.monotonic() - started)
    return daily


def _project_trades(source: FileRevision, window: Window) -> tuple[Interval, ...]:
    rows = source.load()
    if len(rows) != window.trades:
        raise ValueError("trade_count_mismatch")
    intervals: list[Interval] = []
    for row in rows:
        start = timestamp(row.get("entry_time"))
        end = timestamp(row.get("exit_time"))
        side = row.get("direction")
        if (start is None or end is None or not window.start <= start <= end <= window.end
                or side not in ("long", "short")):
            raise ValueError("invalid_trade_interval")
        intervals.append((start, end, 1 if side == "long" else -1))
    return tuple(intervals)


# Never cache a roster, missing file, failed parse or DB eligibility. Store only
# compact projections, and do not expose mutable cache entries to callers.
# Keep a full active cohort hot. The file digests are still verified on every use.
_cached_equity = lru_cache(maxsize=256)(_project_equity)
_cached_trades = lru_cache(maxsize=256)(_project_trades)


def daily_returns(path: str | FileRevision, window: Window | None = None, *, refresh: bool = False) -> dict[int, float]:
    projector = _project_equity if refresh else _cached_equity
    return projector(path if isinstance(path, FileRevision) else FileRevision.inspect(path), window).copy()


def trade_intervals(path: str | FileRevision, window: Window, *, refresh: bool = False) -> tuple[Interval, ...]:
    projector = _project_trades if refresh else _cached_trades
    return projector(path if isinstance(path, FileRevision) else FileRevision.inspect(path), window)
