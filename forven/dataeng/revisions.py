"""Append-only OHLCV revision log — the storage half of point-in-time reads (T1.6).

When a stored bar is RESTATED (a vendor re-publishes a candle with different OHLCV),
the PRIOR value is appended here with the wall-clock ``observed_at`` at which we
replaced it, plus a monotonic ``seq`` to break same-instant ties. ``DataHub.candles(
..., as_of=T)`` can then reconstruct "what we knew at time T": the main lake holds
the current value, and these revisions hold every superseded value with the time it
was superseded.

Bitemporal semantics (deliberate — and the only thing capturable at overwrite time):
a stored revision row ``(value, observed_at)`` means *this value was current until
``observed_at``*. So the value in force at time ``T`` for a bar is the revision with
the SMALLEST ``observed_at`` strictly greater than ``T`` (the next value to supersede
it after ``T``); if no revision was superseded after ``T``, the current main value was
already in force, so it is returned. This handles repeated restatements correctly.

The initial historical import and legacy files form the baseline. Later additions
carry their first observation in the candle file itself. This makes membership
atomic with the values, including on a tail append and after compaction. Public
reads expose only the usual candle columns. Revisions live under
``<data_root>/revisions/{fs_symbol}/{tf}.parquet`` in the same backup target.
"""

from __future__ import annotations

import logging
import os
import stat
import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path

import numpy as np
import pandas as pd
from filelock import FileLock

from forven.data import (
    AsOfReconstructionError, _assert_safe_dataset_component, _now_iso, _replace_with_retry,
    _staged_parquet, symbol_to_fs,
)

log = logging.getLogger(__name__)

_OHLCV = ["timestamp", "open", "high", "low", "close", "volume"]
_REVISION_COLUMNS = [*_OHLCV, "observed_at", "seq"]
_PRICE_COLUMNS = ["open", "high", "low", "close", "volume"]
FIRST_SEEN = "_forven_first_seen_ns"
_HISTORY_FLOOR = b"forven_history_floor_ns"

# Independent of the non-reentrant ingestion lock. A canonical save holds
# this lock through the prior read, log append, primary rename and tail cleanup.
_revision_locks_guard = threading.Lock()
_revision_locks: dict[Path, FileLock] = {}
_READ_ONLY_PINS = ContextVar("forven_read_only_pins", default=False)


@contextmanager
def read_only_pins() -> Iterator[None]:
    """Keep observational reads off the publisher lock without changing other workers."""
    token = _READ_ONLY_PINS.set(True)
    try:
        yield
    finally:
        _READ_ONLY_PINS.reset(token)


class _DamagedRevisionLog(AsOfReconstructionError):
    """Permanent format errors block pinned reads until the log is restored."""


def decode_membership(frame: pd.DataFrame, metadata: dict[bytes, bytes]) -> pd.DataFrame:
    """Validate the private candle column before a pinned read or a rewrite."""
    if _HISTORY_FLOOR not in metadata and FIRST_SEEN not in frame:
        return frame.assign(**{FIRST_SEEN: 0})  # legacy historical baseline
    try:
        floor = int(metadata[_HISTORY_FLOOR])
        seen = frame[FIRST_SEEN]
        if not 0 <= floor <= pd.Timestamp.max.value or seen.dtype != np.dtype("int64") or (seen < 0).any():
            raise ValueError("invalid history timestamps")
    except (KeyError, TypeError, ValueError) as exc:
        raise AsOfReconstructionError("Candle observation history is damaged. Restore it before replay.") from exc
    frame.attrs["history_floor_ns"] = floor
    return frame


def record_membership(
    frame: pd.DataFrame,
    prior: pd.DataFrame | None,
    observed_at: str,
    *,
    append: bool,
    record_revisions: bool,
) -> tuple[pd.DataFrame, dict[bytes, bytes]]:
    """Carry observation times by bar key. A new tail is an append, never a baseline."""
    observed = pd.Timestamp(observed_at).value
    floor = 0
    if prior is None:
        seen = np.full(len(frame), observed if append else 0, dtype="int64")
    else:
        floor = int(prior.attrs.get("history_floor_ns", 0))
        stored = prior.set_index("timestamp")[FIRST_SEEN]
        incoming = pd.DatetimeIndex(frame["timestamp"])
        seen = stored.reindex(incoming, fill_value=observed).to_numpy()
        # Destructive rebuilds can remove values with no reversible revision.
        # Venue-only series also do not keep a correction log. An earlier pin
        # must stop for review instead of accepting an incomplete reconstruction.
        if (not stored.index.isin(incoming).all()
                or (not record_revisions and not append and not _restated_prior_rows(prior, frame).empty)):
            floor = max(floor, observed)
    return frame.assign(**{FIRST_SEEN: seen}), {_HISTORY_FLOOR: str(floor).encode("ascii")}


def visible_at(frame: pd.DataFrame, pin: pd.Timestamp) -> pd.DataFrame:
    """Filter observation time independently of the candle opening timestamp."""
    floor = int(frame.attrs.get("history_floor_ns", 0))
    if floor and floor > pin.value:
        raise AsOfReconstructionError(
            "Candle history changed and cannot be recovered at this pin. Review the data and start a new run."
        )
    if FIRST_SEEN in frame:
        seen = frame[FIRST_SEEN]
        frame = frame.loc[seen.eq(0) | seen.le(pin.value)].drop(columns=[FIRST_SEEN])
        frame.attrs.pop("history_floor_ns", None)
    return frame.loc[frame["timestamp"] <= pin].reset_index(drop=True)


def _lock_path(key: Path) -> Path:
    return key.with_name(f".{key.name}.lock")


def _file_version(path: Path) -> tuple[int, ...] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise AsOfReconstructionError("The pinned history is not a regular file.")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def _read_only_history(symbol: str, timeframe: str) -> Iterator[None]:
    """Coordinate a private replay with publishers without creating or updating source files."""
    from forven.data import parquet_path, tail_path

    revisions = revision_path(symbol, timeframe)
    lock = _lock_path(revisions)
    paths = (lock, parquet_path(symbol, timeframe), tail_path(symbol, timeframe), revisions)
    before = tuple(map(_file_version, paths))
    # FileLock takes an exclusive flock on Unix or locks byte zero on Windows.
    # Take a compatible read lock on an existing marker, released on close.
    # Windows removes idle markers and legacy series may never have had one.
    # In either case check the complete set of files across the read.
    with ExitStack() as stack:
        if before[0] is not None:
            handle = stack.enter_context(lock.open("rb"))
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBRLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield
        if before != tuple(map(_file_version, paths)):
            raise AsOfReconstructionError("Candle history changed during the private replay. Retry with stable data.")


def read_pinned_candles(
    symbol: str, timeframe: str, as_of: object, *, start: object | None, end: object | None,
) -> pd.DataFrame | None:
    """Read cold, tail and corrections from one publication, with window pushdown."""
    from forven.data import parquet_path, read_lake_frame, tail_path

    try:
        # A missing alias carries no state. Avoid creating a revision
        # directory and lock file for every candidate symbol in a search.
        if not parquet_path(symbol, timeframe).exists() and not tail_path(symbol, timeframe).exists():
            return None
        read_only = _READ_ONLY_PINS.get() or os.environ.get("FORVEN_REPLAY_READ_ONLY") == "1"
        guard = _read_only_history if read_only else revision_write_lock
        with guard(symbol, timeframe):
            frame = read_lake_frame(symbol, timeframe, start=start, end=end, with_membership=True)
            return None if frame is None else reconstruct_as_of(frame, symbol, timeframe, as_of)
    except AsOfReconstructionError:
        raise
    except Exception as exc:
        raise AsOfReconstructionError(f"Cannot reconstruct {symbol} {timeframe} as of {as_of!r}: {exc}") from exc


def revision_write_lock(symbol: str, timeframe: str) -> FileLock:
    """Share one reentrant per-series lock across saves, appends and pruning."""
    key = revision_path(symbol, timeframe)
    with _revision_locks_guard:
        lock = _revision_locks.get(key)
        if lock is None:
            key.parent.mkdir(parents=True, exist_ok=True)
            lock = FileLock(_lock_path(key), timeout=30, mode=0o600)
            _revision_locks[key] = lock
        return lock


def revisions_root() -> Path:
    """Append-only revision lake, a sibling of the ohlcv lake under the same data
    root (``data/revisions`` next to ``data/ohlcv``). Derived from ``data.DATA_DIR``
    at call time so it follows the same override/redirect the lake honors."""
    from forven.data import DATA_DIR

    return DATA_DIR.parent / "revisions"


def revision_path(symbol: str, timeframe: str) -> Path:
    fs_symbol = _assert_safe_dataset_component("symbol", symbol_to_fs(symbol))
    tf = _assert_safe_dataset_component("timeframe", timeframe)
    root = revisions_root().resolve()
    path = (root / fs_symbol / f"{tf}.parquet").resolve()
    if not path.is_relative_to(root):
        raise ValueError("revision log path escapes the revisions directory")
    return path


def _read_parquet_frame(path: Path) -> pd.DataFrame | None:
    if not path.exists():
        return None
    # SECURITY (audit 2026-06-22, L7): never fall back to pd.read_pickle. A
    # planted/corrupted file in the revision lake would otherwise deserialize
    # arbitrary pickled code (RCE). pyarrow is a hard dependency, so a read
    # malformed file cannot be used as evidence or silently replaced.
    try:
        import pyarrow.parquet as pq

        return pq.read_table(path).to_pandas()
    except OSError as exc:
        # Transient access errors are not proof of permanent damage. The
        # existing valid log could be readable again on the next pinned read.
        raise AsOfReconstructionError(f"Cannot access revision log {path}. Retry after restoring access.") from exc
    except ValueError:
        return None


def _write_parquet_frame(path: Path, frame: pd.DataFrame) -> None:
    from forven.columnar import frame_to_arrow
    from forven.storage_archive.store import sync_directory

    with _staged_parquet(path, frame_to_arrow(frame)) as staged:
        _replace_with_retry(staged, path)
        sync_directory(path.parent)


def read_revisions(symbol: str, timeframe: str) -> pd.DataFrame | None:
    """The full append-only revision log for a series (or None if none captured)."""
    frame = _read_parquet_frame(revision_path(symbol, timeframe))
    if frame is None or frame.empty:
        return None
    if not set(_REVISION_COLUMNS).issubset(frame.columns):
        return None
    return frame[_REVISION_COLUMNS]


def _checked_revisions(symbol: str, timeframe: str, *, decode_times: bool) -> pd.DataFrame | None:
    """Only a missing file means there were no restatements.

    A damaged log must stay intact for recovery. A subsequent append cannot
    repair earlier evidence by silently starting a new log at sequence one.
    """
    frame = read_revisions(symbol, timeframe)
    if frame is None:
        path = revision_path(symbol, timeframe)
        if path.exists():
            raise _DamagedRevisionLog(f"revision log unreadable: {path}. Restore it from backup.")
        return None

    # ISO stamps written on a whole second omit the fractional part. Inferring
    # one format from the first row would silently discard the other precision.
    observed = pd.to_datetime(frame["observed_at"], utc=True, errors="coerce", format="ISO8601")
    bars = pd.to_datetime(frame["timestamp"], utc=True, errors="coerce", format="ISO8601")
    seq = pd.to_numeric(frame["seq"], errors="coerce")
    if (
        observed.isna().any() or bars.isna().any() or seq.isna().any()
        or (seq < 1).any() or (seq % 1 != 0).any() or seq.duplicated().any()
        or not np.isfinite(frame[_PRICE_COLUMNS].to_numpy(dtype="float64", na_value=np.nan)).all()
    ):
        raise _DamagedRevisionLog(
            f"Invalid revision log for {symbol} {timeframe}. Restore it from backup."
        )
    # Keep the original ISO text on disk when appending new rows.
    if decode_times:
        return frame.assign(timestamp=bars, observed_at=observed, seq=seq)
    return frame.assign(seq=seq)


def _restated_prior_rows(prior: pd.DataFrame | None, new: pd.DataFrame | None) -> pd.DataFrame:
    """PRIOR-value rows for bars whose OHLCV changed between ``prior`` and ``new``.

    Returns an empty frame when nothing was restated (a brand-new bar, or an
    unchanged overlap) — so the common append path appends nothing.
    """
    empty = pd.DataFrame(columns=_OHLCV)
    if prior is None or new is None or prior.empty or new.empty:
        return empty
    if not set(_OHLCV).issubset(prior.columns) or not set(_OHLCV).issubset(new.columns):
        return empty
    p = prior[_OHLCV].copy()
    n = new[_OHLCV].copy()
    p["timestamp"] = pd.to_datetime(p["timestamp"], utc=True, errors="coerce")
    n["timestamp"] = pd.to_datetime(n["timestamp"], utc=True, errors="coerce")
    p = p.dropna(subset=["timestamp"])
    n = n.dropna(subset=["timestamp"])
    merged = p.merge(n, on="timestamp", suffixes=("_p", "_n"), how="inner")
    if merged.empty:
        return empty

    changed = np.zeros(len(merged), dtype=bool)
    for col in _PRICE_COLUMNS:
        a = pd.to_numeric(merged[f"{col}_p"], errors="coerce").to_numpy(dtype="float64")
        b = pd.to_numeric(merged[f"{col}_n"], errors="coerce").to_numpy(dtype="float64")
        # Even a small published change matters at an order boundary.
        changed |= a != b
    if not changed.any():
        return empty

    out = merged.loc[changed, ["timestamp"]].copy()
    for col in _PRICE_COLUMNS:
        out[col] = merged.loc[changed, f"{col}_p"].to_numpy()
    return out[_OHLCV].reset_index(drop=True)


def append_revision(symbol: str, timeframe: str, prior_rows: pd.DataFrame, observed_at: str) -> int:
    """Append PRIOR-value rows to the series' revision log. Returns rows appended."""
    if prior_rows is None or prior_rows.empty:
        return 0
    path = revision_path(symbol, timeframe)
    with revision_write_lock(symbol, timeframe):
        existing = _checked_revisions(symbol, timeframe, decode_times=False)
        _append_rows(path, existing, prior_rows, observed_at)
    return len(prior_rows)


def _append_rows(path: Path, existing: pd.DataFrame | None, prior_rows: pd.DataFrame, observed_at: str) -> None:
    start_seq = int(existing["seq"].max()) if existing is not None else 0
    rows = prior_rows.copy()
    rows["timestamp"] = pd.to_datetime(rows["timestamp"], utc=True, errors="coerce")
    rows["observed_at"] = observed_at
    rows["seq"] = list(range(start_seq + 1, start_seq + 1 + len(rows)))
    rows = rows[_REVISION_COLUMNS]
    combined = pd.concat([existing, rows], ignore_index=True) if existing is not None else rows
    _write_parquet_frame(path, combined)


@contextmanager
def preserve_restatements(
    symbol: str, timeframe: str, new_frame: pd.DataFrame, *, prior: pd.DataFrame | None, staged: Path,
    observed_at: str | None = None,
) -> Iterator[None]:
    """Publish prior values before the staged candle file can replace them.

    The caller holds revision_write_lock. On a failed rename, undo only an
    append whose primary file is still staged. An uncertain publication must
    keep the prior values so a pinned reader can always reconstruct history.
    """
    from forven.storage_archive.store import sync_directory

    restated = _restated_prior_rows(prior, new_frame)
    if restated.empty:
        yield
        return
    path = revision_path(symbol, timeframe)
    try:
        existing = _checked_revisions(symbol, timeframe, decode_times=False)
    except _DamagedRevisionLog:
        # Keep the damaged file intact. All pinned reads already refuse it.
        log.warning("Keeping damaged revision log for %s %s. Pinned reads require recovery.", symbol, timeframe)
        yield
        return

    _append_rows(path, existing, restated, observed_at or _now_iso())
    try:
        yield
    except OSError:
        if staged.exists():
            if existing is None:
                path.unlink()
                sync_directory(path.parent)
            else:
                _write_parquet_frame(path, existing)
        raise


def capture_restatements(
    symbol: str, timeframe: str, new_frame: pd.DataFrame, *,
    observed_at: str | None = None, prior: pd.DataFrame | None = None,
) -> int:
    """Append the prior values of any bars restated by ``new_frame``.

    Call before the new frame replaces the lake file. The prior state is the full
    cold+tail read — a bar being restated may currently live in the TAIL sidecar
    (recent appends), and diffing against the cold file alone would silently lose
    that revision. A write failure must prevent publication of changed candles.
    """
    if prior is None:
        from forven.data import read_lake_frame

        prior = read_lake_frame(symbol, timeframe)
    restated = _restated_prior_rows(prior, new_frame)
    if restated.empty:
        return 0
    return append_revision(symbol, timeframe, restated, observed_at or _now_iso())


def revision_prune_mask(
    timestamps: pd.Series,
    observed_at: pd.Series,
    *,
    cutoff: pd.Timestamp,
    protected: "list[tuple[int, int]] | tuple[tuple[int, int], ...]" = (),
) -> np.ndarray:
    """True for revision rows a prune may drop: superseded before ``cutoff``
    AND whose bar lies outside every protected ``[start_ms, end_ms]`` window.

    Rows with an unparseable ``observed_at`` or bar timestamp are always kept.
    A protected window is a persisted verdict's scoring window: an ``as_of``
    re-run of that verdict (and any drift explanation for it) needs the values
    superseded inside it, whether the restatement happened before or after the
    verdict was scored — so the window protects rows regardless of order.
    """
    observed = pd.to_datetime(observed_at, utc=True, errors="coerce", format="ISO8601")
    # NaT compares False (kept); copy: pandas may hand back a read-only view.
    prunable = np.array(observed < cutoff, dtype=bool)
    if not prunable.any():
        return prunable
    bars = pd.to_datetime(timestamps, utc=True, errors="coerce").to_numpy(dtype="datetime64[ms]")
    prunable &= ~np.isnat(bars)
    if protected:
        bar_ms = bars.astype("int64")
        for start_ms, end_ms in protected:
            prunable &= ~((bar_ms >= int(start_ms)) & (bar_ms <= int(end_ms)))
    return prunable


def prune_revisions(
    symbol: str,
    timeframe: str,
    *,
    cutoff: pd.Timestamp,
    protected: "list[tuple[int, int]] | tuple[tuple[int, int], ...]" = (),
    dry_run: bool = False,
) -> dict[str, int | bool]:
    """Drop a series' superseded values older than ``cutoff`` that no protected
    window covers (see :func:`revision_prune_mask`). Permanent — the pruned
    rows are not kept anywhere. ``dry_run`` reads only the two columns the
    decision needs and changes nothing.

    Returns ``{"rows", "pruned", "bytes_before", "bytes_after", "removed"}``;
    ``bytes_after`` is estimated (proportional) on a dry run.
    """
    path = revision_path(symbol, timeframe)
    empty = {"rows": 0, "pruned": 0, "bytes_before": 0, "bytes_after": 0, "removed": False}
    if not path.exists():
        return empty
    bytes_before = int(path.stat().st_size)
    if dry_run:
        import pyarrow.parquet as pq

        frame = pq.read_table(path, columns=["timestamp", "observed_at"]).to_pandas()
        mask = revision_prune_mask(frame["timestamp"], frame["observed_at"], cutoff=cutoff, protected=protected)
        rows, pruned = int(len(frame)), int(mask.sum())
        kept_bytes = bytes_before - (bytes_before * pruned // rows if rows else 0)
        return {"rows": rows, "pruned": pruned, "bytes_before": bytes_before, "bytes_after": kept_bytes, "removed": rows > 0 and pruned == rows}
    with revision_write_lock(symbol, timeframe):
        frame = _read_parquet_frame(path)
        if frame is None or not {"timestamp", "observed_at"}.issubset(frame.columns):
            raise ValueError(f"revision log {path} is unreadable; not pruning it")
        mask = revision_prune_mask(frame["timestamp"], frame["observed_at"], cutoff=cutoff, protected=protected)
        rows, pruned = int(len(frame)), int(mask.sum())
        if pruned == 0:
            return {"rows": rows, "pruned": 0, "bytes_before": bytes_before, "bytes_after": bytes_before, "removed": False}
        kept = frame.loc[~mask].reset_index(drop=True)
        if kept.empty:
            path.unlink()
            return {"rows": rows, "pruned": pruned, "bytes_before": bytes_before, "bytes_after": 0, "removed": True}
        _write_parquet_frame(path, kept)
    return {"rows": rows, "pruned": pruned, "bytes_before": bytes_before, "bytes_after": int(path.stat().st_size), "removed": False}


def revision_events(path: Path | None, *, limit: int = 200) -> list[dict]:
    """Restatement events in a revision log, newest first: one per
    ``observed_at`` with the number of bars it restated and their span.
    Empty when the series keeps no log."""
    if path is None or not Path(path).exists():
        return []
    from forven.dataeng.catalog_index import iso_ms
    from forven.dataeng.quality import connect

    with connect() as con:
        records = con.execute(
            "SELECT observed_at, count(*), epoch_ms(min(timestamp)), epoch_ms(max(timestamp)) "
            "FROM read_parquet(?) GROUP BY observed_at ORDER BY observed_at DESC LIMIT ?",
            [str(path), max(1, int(limit))],
        ).fetchall()
    return [
        {"observed_at": _iso_text(observed), "rows": int(count), "first_ts": iso_ms(first), "last_ts": iso_ms(last)}
        for observed, count, first, last in records
    ]


def latest_restatements(
    root: Path,
    *,
    symbol: str | None = None,
    timeframe: str | None = None,
    limit: int = 50,
) -> list[dict]:
    """Newest restatement events across every revision log under ``root``
    (optionally one symbol / timeframe), in one DuckDB scan that reads only
    the ``observed_at`` and ``timestamp`` columns."""
    base = Path(root)
    files = sorted(
        path
        for path in base.glob("*/*.parquet")
        if (symbol is None or path.parent.name == symbol) and (timeframe is None or path.stem == timeframe)
    )
    if not files:
        return []
    from forven.dataeng.catalog_index import iso_ms
    from forven.dataeng.quality import connect

    with connect() as con:
        records = con.execute(
            "SELECT filename, observed_at, count(*), epoch_ms(min(timestamp)), epoch_ms(max(timestamp)) "
            "FROM read_parquet(?, filename=true, union_by_name=true) "
            "GROUP BY filename, observed_at ORDER BY observed_at DESC LIMIT ?",
            [[str(path) for path in files], max(1, int(limit))],
        ).fetchall()
    events = []
    for filename, observed, count, first, last in records:
        path = Path(filename)
        events.append(
            {
                "symbol": path.parent.name,
                "timeframe": path.stem,
                "observed_at": _iso_text(observed),
                "rows": int(count),
                "first_ts": iso_ms(first),
                "last_ts": iso_ms(last),
            }
        )
    return events


_restated_cache: dict[str, tuple[tuple[int, int], dict[str, int]]] = {}


def restated_by_month(path: Path | None) -> dict[str, int]:
    """Distinct restated bars per UTC month ("YYYY-MM") in a revision log,
    memoized per file (size, mtime): logs only change on a restatement."""
    if path is None:
        return {}
    try:
        st = Path(path).stat()
    except OSError:
        return {}
    key = (int(st.st_size), int(st.st_mtime_ns))
    hit = _restated_cache.get(str(path))
    if hit is not None and hit[0] == key:
        return dict(hit[1])
    from forven.dataeng.quality import connect

    with connect() as con:
        counts = {
            pd.Timestamp(int(month_ms), unit="ms", tz="UTC").strftime("%Y-%m"): int(count)
            for month_ms, count in con.execute(
                "SELECT epoch_ms(date_trunc('month', CAST(timestamp AS TIMESTAMP))), count(DISTINCT timestamp) "
                "FROM read_parquet(?) GROUP BY 1",
                [str(path)],
            ).fetchall()
        }
    _restated_cache[str(path)] = (key, counts)
    return dict(counts)


def _iso_text(value: object) -> str | None:
    if value is None:
        return None
    try:
        ts = pd.Timestamp(value)
    except (TypeError, ValueError):
        return str(value)
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
    return ts.isoformat().replace("+00:00", "Z")


def reconstruct_as_of(main_frame: pd.DataFrame, symbol: str, timeframe: str, as_of: object) -> pd.DataFrame:
    """Overlay the revision log onto ``main_frame`` to reconstruct values as-of ``as_of``.

    For each bar, if a superseded value was still in force at ``as_of`` (i.e. a
    revision with ``observed_at`` strictly greater than ``as_of`` exists), the
    earliest such prior value is substituted for the current main value.

    Scope/conventions:
    - The storage reader supplies first-observation times. Restatements cannot
      resurrect an ineligible row. An irreversible replacement sets a lower
      bound on the pins that can still be replayed.
    - ``as_of`` timezone: naive timestamps are interpreted as UTC; aware timestamps
      are converted to UTC.
    - Boundary: ``observed_at == as_of`` is treated as already-superseded (strict
      ``>``), so ``as_of(T)`` returns the value in force during ``[start, T)``.

    Raises ``AsOfReconstructionError`` when the values cannot be reconstructed
    (an unparseable ``as_of``, a revision log that exists but cannot be read):
    returning the latest values instead would silently break the pin (plan F4).
    """
    try:
        return _reconstruct_as_of(main_frame, symbol, timeframe, as_of)
    except AsOfReconstructionError:
        raise
    except Exception as exc:
        raise AsOfReconstructionError(f"cannot reconstruct {symbol} {timeframe} as of {as_of!r}: {exc}") from exc


def _reconstruct_as_of(main_frame: pd.DataFrame, symbol: str, timeframe: str, as_of: object) -> pd.DataFrame:
    as_of_ts = pd.Timestamp(as_of)
    if pd.isna(as_of_ts):
        raise AsOfReconstructionError(f"as_of is not a timestamp: {as_of!r}")
    as_of_ts = as_of_ts.tz_localize("UTC") if as_of_ts.tzinfo is None else as_of_ts.tz_convert("UTC")

    if main_frame is None:
        return main_frame

    # Candle-close eligibility belongs to the scoring engine. The raw lake
    # preserves its inclusive opening-time boundary.
    result = main_frame.copy()
    result["timestamp"] = pd.to_datetime(result["timestamp"], utc=True, errors="coerce")
    result = visible_at(result, as_of_ts)
    if result.empty:
        return result

    revs = _checked_revisions(symbol, timeframe, decode_times=True)
    if revs is None:
        return result
    qualifying = revs[revs["observed_at"] > as_of_ts]
    if qualifying.empty:
        return result

    # Per timestamp: the value in force at as_of is the one superseded EARLIEST after
    # as_of — the smallest observed_at strictly greater than as_of. If a bar was
    # restated several times at the SAME instant (a zero-duration chain A->B->C all
    # stamped observed_at=oa), the value in force just BEFORE oa is the OLDEST link
    # (A) = the smallest seq, so ascending sort + .first() is correct. Do NOT switch
    # to .last(): that would wrongly pick the last-superseded link (B), which was
    # never in force for any positive duration.
    picked = (
        qualifying.sort_values(["timestamp", "observed_at", "seq"])
        .groupby("timestamp", as_index=False)
        .first()
    )

    overlay = picked.set_index("timestamp")
    # Align once rather than scanning the entire lake once per revised bar.
    # Positional assignment preserves the lake's order, index and duplicates.
    mask = result["timestamp"].isin(overlay.index)
    columns = list(_PRICE_COLUMNS)
    if mask.any():
        result.loc[mask, columns] = overlay.reindex(result.loc[mask, "timestamp"])[columns].to_numpy()
    return result
