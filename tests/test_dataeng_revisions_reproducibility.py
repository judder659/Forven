"""T1.6 point-in-time / as_of reproducibility (the first real moat slice).

Proves the revision-capture write gate (data.save_parquet) + the
DataHub.candles(as_of=) read path: restating a bar leaves default reads on the new
value but lets as_of() recover what was in force earlier; a first write or a plain
append of a brand-new bar captures nothing.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event, get_ident
from typing import Any

import pandas as pd
import pytest
from filelock import FileLock

import forven.data as d
from forven.dataeng.hub import DataHub
from forven.dataeng.revisions import append_revision, read_revisions, reconstruct_as_of

SYMBOL = "BTC/USDT"
TF = "1h"
TS = pd.Timestamp("2026-01-01T12:00:00Z")


def _bar(ts, o, h, l, c, v):
    t = pd.Timestamp(ts)
    t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
    return {"timestamp": t, "open": o, "high": h, "low": l, "close": c, "volume": v}


def _frame(rows):
    return pd.DataFrame(rows)


def _close_at(frame, ts=TS):
    sel = frame[frame["timestamp"] == ts]
    return float(sel["close"].iloc[0])


@pytest.fixture
def lake(monkeypatch, tmp_path):
    """Redirect the ohlcv lake to a temp dir; revisions follow as a sibling."""
    monkeypatch.setattr(d, "DATA_DIR", tmp_path / "ohlcv")
    return tmp_path


# --------------------------- capture write gate ---------------------------

def test_first_write_captures_no_revisions(lake):
    d.save_parquet(_frame([_bar(TS, 50000, 51000, 49000, 50500, 10)]), SYMBOL, TF)
    assert read_revisions(SYMBOL, TF) is None


def test_appending_new_bar_captures_no_revisions(lake):
    d.save_parquet(_frame([_bar(TS, 50000, 51000, 49000, 50500, 10)]), SYMBOL, TF)
    # Append a later, brand-new bar; the earlier bar is unchanged -> no restatement.
    d.save_parquet(
        _frame([
            _bar(TS, 50000, 51000, 49000, 50500, 10),
            _bar("2026-01-01T13:00:00Z", 50500, 51500, 50000, 51000, 12),
        ]),
        SYMBOL,
        TF,
    )
    assert read_revisions(SYMBOL, TF) is None


def test_restatement_captures_prior_value(lake):
    d.save_parquet(_frame([_bar(TS, 50000, 51000, 49000, 50500, 10)]), SYMBOL, TF)
    d.save_parquet(_frame([_bar(TS, 50000, 50900, 49100, 50300, 12)]), SYMBOL, TF)  # restate
    revs = read_revisions(SYMBOL, TF)
    assert revs is not None and len(revs) == 1
    assert float(revs.iloc[0]["close"]) == 50500.0  # the PRIOR value was logged
    assert float(revs.iloc[0]["high"]) == 51000.0


def test_missing_volume_cannot_be_saved_or_appended_as_a_measured_zero(lake: Path) -> None:
    original = _frame([_bar(TS, 1., 9., .5, 1., 0.)])
    missing = original.drop(columns="volume")
    with pytest.raises(ValueError, match="volume"):
        d.save_parquet(missing, SYMBOL, TF)
    assert not d.parquet_path(SYMBOL, TF).exists()
    d.save_parquet(original, SYMBOL, TF)
    with pytest.raises(ValueError, match="volume"):
        d.save_parquet(missing.assign(close=4.), SYMBOL, TF)
    later = original.assign(timestamp=TS + pd.Timedelta(hours=1))
    with pytest.raises(ValueError, match="volume"):
        d.append_bars(SYMBOL, TF, later.drop(columns="volume"))
    assert d.append_bars(SYMBOL, TF, later) == 1
    saved = d.load_parquet(SYMBOL, TF)
    assert saved.close.tolist() == [1., 1.] and saved.volume.tolist() == [0., 0.]
    assert read_revisions(SYMBOL, TF) is None


@pytest.mark.parametrize("existing_log", [False, True])
@pytest.mark.parametrize("fault", ["revision_replace", "primary_replace", "primary_flush", "revision_flush"])
def test_publication_failure_keeps_cold_tail_and_pinned_history_retryable(
    lake: Path, monkeypatch: pytest.MonkeyPatch, existing_log: bool, fault: str,
) -> None:
    from forven.dataeng import revisions

    original = _frame([_bar(TS, 1., 9., .5, 1., 10.)])
    d.save_parquet(original, SYMBOL, TF)
    if existing_log:
        d.save_parquet(original.assign(close=1.5), SYMBOL, TF)
    assert d.append_bars(SYMBOL, TF, _frame([_bar(TS + pd.Timedelta(hours=1), 2., 9., .5, 2., 10.)])) == 1
    current = d.load_parquet(SYMBOL, TF)
    replacement = current.assign(close=[3., 4.])
    pin = TS + pd.Timedelta(hours=2)
    historical = d.load_parquet(SYMBOL, TF, as_of=pin)
    revisions_before = read_revisions(SYMBOL, TF)
    stored = {path: path.read_bytes() for path in (d.parquet_path(SYMBOL, TF), d.tail_path(SYMBOL, TF))}
    unrelated = Path(str(d.parquet_path(SYMBOL, TF)) + ".tmp")
    unrelated.write_bytes(b"another writer")

    def fail_replace(staged: Path, destination: Path) -> None:
        assert staged.is_file()
        if fault == "primary_replace":
            # A reader between the two publications must see the old values.
            assert read_revisions(SYMBOL, TF)["close"].tolist()[-2:] == current.close.tolist()
            pd.testing.assert_frame_equal(d.load_parquet(SYMBOL, TF, as_of=pin), historical)
        raise OSError("injected replacement failure")

    flushes = 0
    fsync = d.os.fsync

    def fail_flush(fd: int) -> None:
        nonlocal flushes
        flushes += 1
        if flushes == (1 if fault == "primary_flush" else 2):
            raise OSError("injected flush failure")
        fsync(fd)

    with monkeypatch.context() as patch:
        if fault.endswith("_flush"):
            patch.setattr(d.os, "fsync", fail_flush)
        else:
            patch.setattr(revisions if fault == "revision_replace" else d, "_replace_with_retry", fail_replace)
        with pytest.raises(OSError, match="injected"):
            d.save_parquet(replacement, SYMBOL, TF)

    assert {path: path.read_bytes() for path in stored} == stored
    assert list(lake.rglob("*.tmp")) == [unrelated] and unrelated.read_bytes() == b"another writer"
    if existing_log:
        pd.testing.assert_frame_equal(read_revisions(SYMBOL, TF), revisions_before)
    else:
        assert not revisions.revision_path(SYMBOL, TF).exists()
    pd.testing.assert_frame_equal(d.load_parquet(SYMBOL, TF), current)
    pd.testing.assert_frame_equal(d.load_parquet(SYMBOL, TF, as_of=pin), historical)
    d.save_parquet(replacement, SYMBOL, TF)
    assert d.load_parquet(SYMBOL, TF).close.tolist() == [3., 4.]
    assert len(read_revisions(SYMBOL, TF)) == 2 + int(existing_log)
    pd.testing.assert_frame_equal(d.load_parquet(SYMBOL, TF, as_of=pin), historical)


def test_post_rename_error_never_discards_the_original_revision(
    lake: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = _frame([_bar(TS, 1., 9., .5, 1., 10.)])
    d.save_parquet(original, SYMBOL, TF)
    publish = d._replace_with_retry

    def lost_response(staged: Path, destination: Path) -> None:
        publish(staged, destination)
        raise OSError("lost acknowledgement")

    monkeypatch.setattr(d, "_replace_with_retry", lost_response)
    with pytest.raises(OSError, match="lost acknowledgement"):
        d.save_parquet(original.assign(close=2.), SYMBOL, TF)
    assert _close_at(d.load_parquet(SYMBOL, TF)) == 2.
    assert _close_at(d.load_parquet(SYMBOL, TF, as_of=TS)) == 1.
    assert not list(lake.rglob("*.tmp"))


def test_direct_replacements_capture_the_latest_committed_value_under_contention(lake: Path) -> None:
    original = _frame([_bar(TS, 1., 9., .5, 1., 10.)])
    d.save_parquet(original, SYMBOL, TF)
    ready = Barrier(2)

    def publish(close: float) -> None:
        ready.wait(timeout=10)
        d.save_parquet(original.assign(close=close), SYMBOL, TF)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(publish, (2., 3.)))
    history = read_revisions(SYMBOL, TF)
    assert history.seq.tolist() == [1, 2]
    assert sorted([*history.close.tolist(), _close_at(d.load_parquet(SYMBOL, TF))]) == [1., 2., 3.]
    assert _close_at(d.load_parquet(SYMBOL, TF, as_of=TS)) == 1.


def test_tail_append_cannot_land_between_full_publication_and_tail_cleanup(
    lake: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.dataeng import revisions

    original = _frame([_bar(TS, 1., 9., .5, 1., 10.)])
    d.save_parquet(original, SYMBOL, TF)
    later = original.assign(timestamp=TS + pd.Timedelta(hours=1))
    publish, lock = d._replace_with_retry, revisions.revision_write_lock
    owner = get_ident()
    attempting = Event()
    append = None

    def observe_lock(symbol: str, timeframe: str) -> FileLock:
        if get_ident() != owner:
            attempting.set()
        return lock(symbol, timeframe)

    def overlap(staged: Path, destination: Path) -> None:
        nonlocal append
        if destination == d.parquet_path(SYMBOL, TF):
            append = pool.submit(d.append_bars, SYMBOL, TF, later)
            assert attempting.wait(timeout=10)
            assert not append.done()
        publish(staged, destination)

    monkeypatch.setattr(revisions, "revision_write_lock", observe_lock)
    monkeypatch.setattr(d, "_replace_with_retry", overlap)
    with ThreadPoolExecutor(max_workers=1) as pool:
        d.save_parquet(original.assign(close=3.), SYMBOL, TF)
        assert append is not None and append.result(timeout=10) == 1
    assert d.load_parquet(SYMBOL, TF).close.tolist() == [3., 1.]
    assert _close_at(d.load_parquet(SYMBOL, TF, as_of=TS)) == 1.


def test_transient_log_access_failure_does_not_lose_the_next_restatement(
    lake: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pyarrow.parquet as pq

    from forven.dataeng.revisions import revision_path

    original = _frame([_bar(TS, 1., 9., .5, 1., 10.)])
    d.save_parquet(original, SYMBOL, TF)
    d.save_parquet(original.assign(close=2.), SYMBOL, TF)
    path = revision_path(SYMBOL, TF)
    reader = pq.read_table

    def busy(source: Any, *args: Any, **kwargs: Any) -> Any:
        if source == path:
            raise PermissionError("log temporarily unavailable")
        return reader(source, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(pq, "read_table", busy)
        with pytest.raises(d.AsOfReconstructionError, match="revision log"):
            d.save_parquet(original.assign(close=3.), SYMBOL, TF)
    assert _close_at(d.load_parquet(SYMBOL, TF)) == 2.
    assert _close_at(d.load_parquet(SYMBOL, TF, as_of=TS)) == 1.
    assert read_revisions(SYMBOL, TF).close.tolist() == [1.]


# --------------------------- end-to-end as_of read ---------------------------

@pytest.mark.parametrize("hub", [False, True])
def test_insertion_time_survives_tail_compaction_backfill_and_later_corrections(
    lake: Path, monkeypatch: pytest.MonkeyPatch, hub: bool,
) -> None:
    monkeypatch.setattr(d, "_data_engine_read_enabled", lambda: hub)
    hours = pd.date_range("2024-01-01", periods=7, freq="h", tz="UTC").as_unit("ns")
    history = _frame([_bar(t, 2., 8., .5, 2., 10.) for t in hours])
    # Start from a legacy file with no observation column.
    path = d.parquet_path(SYMBOL, TF)
    path.parent.mkdir(parents=True, exist_ok=True)
    history.iloc[[1, 3]].to_parquet(path, index=False)

    def read(hour: int) -> pd.DataFrame:
        return d.load_parquet(SYMBOL, TF, as_of=TS + pd.Timedelta(hours=hour), columns=["close"])

    def clock(hour: int) -> None:
        monkeypatch.setattr(d, "_now_iso", lambda: (TS + pd.Timedelta(hours=hour)).isoformat())

    initial = read(0)
    assert initial.timestamp.tolist() == [hours[1], hours[3]]
    clock(1)
    assert d.append_bars(SYMBOL, TF, history.iloc[4:5]) == 1
    clock(2)
    assert d.append_bars(SYMBOL, TF, history.iloc[5:6]) == 1
    first_tail = read(1)
    assert first_tail.timestamp.tolist() == [hours[1], hours[3], hours[4]]
    assert read(2).timestamp.tolist() == [hours[1], hours[3], hours[4], hours[5]]
    clock(3)
    assert d.compact_series(SYMBOL, TF)
    clock(4)
    d.save_parquet(history, SYMBOL, TF)
    assert read_revisions(SYMBOL, TF) is None
    clock(5)
    d.save_parquet(history.assign(close=3.), SYMBOL, TF)

    pd.testing.assert_frame_equal(read(0), initial)
    pd.testing.assert_frame_equal(read(1), first_tail)
    assert read(3).timestamp.tolist() == [hours[1], hours[3], hours[4], hours[5]]
    pd.testing.assert_frame_equal(read(4), history[["timestamp", "close"]])
    assert read(5).close.tolist() == [3.] * 7
    assert list(d.load_parquet(SYMBOL, TF)) == list(history)
    projected = d.load_parquet(SYMBOL, TF, start=hours[2], end=hours[4], columns=["close"], as_of=TS)
    pd.testing.assert_frame_equal(projected, initial.tail(1).reset_index(drop=True))


def test_replacement_and_venue_change_refuse_unrecoverable_pins(
    lake: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = _frame([_bar(TS - pd.Timedelta(hours=i), 2., 8., .5, 2., 10.) for i in (3, 2, 1)])
    venue = ("okx", "spot", SYMBOL, TF)
    d.save_venue_frame(history.drop(index=1), *venue)
    d.save_parquet(history, SYMBOL, TF)
    monkeypatch.setattr(d, "_now_iso", lambda: (TS + pd.Timedelta(hours=1)).isoformat())
    d.save_venue_frame(history, *venue)
    assert d.load_venue_frame(*venue, as_of=TS).timestamp.tolist() == history.drop(index=1).timestamp.tolist()
    d.save_venue_frame(history.assign(close=3.), *venue)
    d.save_parquet(history.drop(index=1), SYMBOL, TF, allow_shrink=True)
    d.save_parquet(history, SYMBOL, TF)
    for reader, args in [(d.load_parquet, (SYMBOL, TF)), (d.load_venue_frame, venue)]:
        with pytest.raises(d.AsOfReconstructionError, match="start a new run"):
            reader(*args, as_of=TS)
        pd.testing.assert_frame_equal(reader(*args, as_of=TS + pd.Timedelta(hours=1)), reader(*args))


def test_missing_observation_column_stops_pinned_reads_and_replacement(lake: Path) -> None:
    import pyarrow.parquet as pq

    from forven.dataeng.revisions import FIRST_SEEN

    bars = _frame([_bar(TS, 2., 8., .5, 2., 10.)])
    d.save_parquet(bars, SYMBOL, TF)
    path = d.parquet_path(SYMBOL, TF)
    pq.write_table(pq.read_table(path).drop_columns([FIRST_SEEN]), path)
    damaged = path.read_bytes()
    with pytest.raises(d.AsOfReconstructionError, match="history is damaged"):
        d.load_parquet(SYMBOL, TF, as_of=TS)
    with pytest.raises(d.AsOfReconstructionError, match="history is damaged"):
        d.save_parquet(bars, SYMBOL, TF)
    assert path.read_bytes() == damaged
    assert d.load_parquet(SYMBOL, TF).close.tolist() == [2.]


def test_as_of_reproduces_original_after_restatement(lake):
    d.save_parquet(_frame([_bar(TS, 50000, 51000, 49000, 50500, 10)]), SYMBOL, TF)
    d.save_parquet(_frame([_bar(TS, 50000, 50900, 49100, 50300, 12)]), SYMBOL, TF)  # restate

    revs = read_revisions(SYMBOL, TF)
    observed_at = pd.Timestamp(revs.iloc[0]["observed_at"])
    hub = DataHub()

    # default read -> latest (restated) value
    assert _close_at(hub.candles(SYMBOL, TF)) == 50300.0
    # as_of BEFORE the restatement -> original value (reproducible backtest)
    before = (observed_at - pd.Timedelta(seconds=1)).isoformat()
    assert _close_at(hub.candles(SYMBOL, TF, as_of=before)) == 50500.0
    # as_of AFTER the restatement -> restated value
    after = (observed_at + pd.Timedelta(seconds=1)).isoformat()
    assert _close_at(hub.candles(SYMBOL, TF, as_of=after)) == 50300.0


# --------------------------- bitemporal reconstruction ---------------------------

def test_reconstruct_as_of_handles_multiple_restatements(lake):
    # close encodes the version: V1=1.0 (oldest), V2=2.0, V3=3.0 (current/main)
    main = _frame([_bar(TS, 1.0, 9.0, 0.5, 3.0, 10)])
    append_revision(SYMBOL, TF, _frame([_bar(TS, 1.0, 9.0, 0.5, 1.0, 10)]), "2026-01-01T13:00:00Z")  # V1 superseded 13:00
    append_revision(SYMBOL, TF, _frame([_bar(TS, 1.0, 9.0, 0.5, 2.0, 10)]), "2026-01-01T14:00:00Z")  # V2 superseded 14:00

    assert _close_at(reconstruct_as_of(main, SYMBOL, TF, "2026-01-01T12:30:00Z")) == 1.0  # before 13:00
    assert _close_at(reconstruct_as_of(main, SYMBOL, TF, "2026-01-01T13:30:00Z")) == 2.0  # 13:00–14:00
    assert _close_at(reconstruct_as_of(main, SYMBOL, TF, "2026-01-01T15:00:00Z")) == 3.0  # after 14:00 -> main


def test_reconstruct_as_of_no_revisions_is_identity(lake):
    main = _frame([_bar(TS, 1.0, 9.0, 0.5, 3.0, 10)])
    out = reconstruct_as_of(main, SYMBOL, TF, "2026-01-01T12:30:00Z")
    assert _close_at(out) == 3.0


def test_reconstruct_as_of_excludes_future_appended_bars_without_revisions(lake):
    main = _frame(
        [
            _bar(pd.Timestamp("2026-01-01T12:00:00Z"), 1.0, 1.0, 1.0, 1.0, 10),
            _bar(pd.Timestamp("2026-01-01T13:00:00Z"), 2.0, 2.0, 2.0, 2.0, 10),
        ]
    )

    out = reconstruct_as_of(main, SYMBOL, TF, "2026-01-01T12:30:00Z")

    assert list(out["close"]) == [1.0]


# --------------------------- as_of consumer wiring ---------------------------

def test_load_parquet_as_of_reconstructs(lake):
    """The legacy load_parquet read path honors as_of (opt-in per call)."""
    d.save_parquet(_frame([_bar(TS, 50000, 51000, 49000, 50500, 10)]), SYMBOL, TF)
    d.save_parquet(_frame([_bar(TS, 50000, 50900, 49100, 50300, 12)]), SYMBOL, TF)  # restate
    observed_at = pd.Timestamp(read_revisions(SYMBOL, TF).iloc[0]["observed_at"])
    before = (observed_at - pd.Timedelta(seconds=1)).isoformat()

    assert _close_at(d.load_parquet(SYMBOL, TF)) == 50300.0  # default = latest
    assert _close_at(d.load_parquet(SYMBOL, TF, as_of=before)) == 50500.0  # reconstructed


def test_resolve_point_in_time_pin_reads_setting(monkeypatch):
    from types import SimpleNamespace
    import forven.dataeng.settings as de
    from forven.strategies.backtest import _resolve_point_in_time_as_of

    monkeypatch.setattr(
        de, "load_data_engine_settings",
        lambda: SimpleNamespace(point_in_time_mode="as_of_pin", point_in_time_as_of="2026-01-01T13:30:00Z"),
    )
    assert _resolve_point_in_time_as_of() == "2026-01-01T13:30:00Z"


def test_resolve_point_in_time_latest_is_none(monkeypatch):
    from types import SimpleNamespace
    import forven.dataeng.settings as de
    from forven.strategies.backtest import _resolve_point_in_time_as_of

    # Mode 'latest' (default) -> no pin even if a timestamp is configured.
    monkeypatch.setattr(
        de, "load_data_engine_settings",
        lambda: SimpleNamespace(point_in_time_mode="latest", point_in_time_as_of="2026-01-01T13:30:00Z"),
    )
    assert _resolve_point_in_time_as_of() is None


def test_as_of_equals_observed_at_is_already_superseded(lake):
    """Boundary: at exactly observed_at the value is already replaced (strict >)."""
    main = _frame([_bar(TS, 1.0, 9.0, 0.5, 2.0, 10)])  # V2 current
    append_revision(SYMBOL, TF, _frame([_bar(TS, 1.0, 9.0, 0.5, 1.0, 10)]), "2026-01-01T13:00:00Z")  # V1 superseded 13:00
    # as_of strictly before 13:00 -> V1; as_of exactly 13:00 -> already V2.
    assert _close_at(reconstruct_as_of(main, SYMBOL, TF, "2026-01-01T12:59:59Z")) == 1.0
    assert _close_at(reconstruct_as_of(main, SYMBOL, TF, "2026-01-01T13:00:00Z")) == 2.0


def test_reconstruct_as_of_same_instant_tie_picks_oldest_link(lake):
    """Two restatements at the SAME observed_at form a zero-duration chain
    A->B->C; before that instant the OLDEST link (A, smallest seq) was in force.
    Locks the .first() tiebreak so it is never 'fixed' to .last()."""
    main = _frame([_bar(TS, 1.0, 9.0, 0.5, 3.0, 10)])  # C current
    oa = "2026-01-01T13:00:00Z"
    append_revision(SYMBOL, TF, _frame([_bar(TS, 1.0, 9.0, 0.5, 1.0, 10)]), oa)  # A (seq 1)
    append_revision(SYMBOL, TF, _frame([_bar(TS, 1.0, 9.0, 0.5, 2.0, 10)]), oa)  # B (seq 2)
    # Before the shared instant, the original A (close=1.0) was in force, not B.
    assert _close_at(reconstruct_as_of(main, SYMBOL, TF, "2026-01-01T12:30:00Z")) == 1.0
    # At/after the instant, the chain has collapsed to the current main value C.
    assert _close_at(reconstruct_as_of(main, SYMBOL, TF, "2026-01-01T13:00:00Z")) == 3.0


@pytest.mark.parametrize("configured", [True, False])
@pytest.mark.parametrize("unreadable", [True, False])
def test_pinned_backtest_cannot_substitute_scanner_candles(
    monkeypatch: pytest.MonkeyPatch, configured: bool, unreadable: bool
) -> None:
    from forven.strategies import backtest as bt

    pin = TS.isoformat()

    def stored(*args: object, **kwargs: object) -> pd.DataFrame:
        assert kwargs["as_of"] == pin
        if unreadable:
            raise OSError("lake unavailable")
        return pd.DataFrame()

    def scanner(*args: object, **kwargs: object) -> None:
        pytest.fail("a pinned backtest reached the live scanner")

    monkeypatch.setattr(bt, "_resolve_point_in_time_as_of", lambda: pin if configured else None)
    monkeypatch.setattr(bt, "_load_dataset_frame", stored)
    monkeypatch.setattr(bt, "fetch_candles", scanner)
    with pytest.raises(d.AsOfReconstructionError, match="BTC 1h.*2026-01-01"):
        bt.load_backtest_candles("BTC", timeframe=TF, as_of=None if configured else pin, enrich_market_data=False)


def test_mixed_fractional_precision_retains_the_correct_revision(lake: object) -> None:
    main = _frame([_bar(TS, 1.0, 9.0, 0.5, 3.0, 10)])
    append_revision(SYMBOL, TF, main.assign(close=1.0), "2026-01-01T13:00:00Z")
    append_revision(SYMBOL, TF, main.assign(close=2.0), "2026-01-01T14:00:00.123456Z")
    assert _close_at(reconstruct_as_of(main, SYMBOL, TF, "2026-01-01T13:10:00Z")) == 2.0


@pytest.mark.parametrize("damaged", ["unreadable", "missing_column", "invalid_clock", "invalid_sequence"])
def test_restatements_preserve_damaged_revision_log_and_fail_pinned_reads(lake: object, damaged: str) -> None:
    from forven.dataeng.revisions import _write_parquet_frame, revision_path

    prior = _frame([_bar(TS, 1.0, 9.0, 0.5, 1.0, 10)])
    main = prior.assign(close=2.0)
    d.save_parquet(main, SYMBOL, TF)
    path = revision_path(SYMBOL, TF)
    path.parent.mkdir(parents=True, exist_ok=True)
    if damaged == "unreadable":
        path.write_bytes(b"damaged")
    else:
        revision = prior.assign(observed_at="2026-01-01T13:00:00Z", seq=1)
        if damaged == "missing_column":
            revision = revision.drop(columns="open")
        elif damaged == "invalid_clock":
            revision["observed_at"] = "unavailable"
        else:
            revision["seq"] = None
        _write_parquet_frame(path, revision)
    original = path.read_bytes()

    with pytest.raises(d.AsOfReconstructionError, match="revision log"):
        reconstruct_as_of(main, SYMBOL, TF, TS)
    # An ordinary latest save is still allowed, but it must not replace the
    # only record of earlier evidence with just the most recent restatement.
    d.save_parquet(main.assign(close=3.0), SYMBOL, TF)
    assert path.read_bytes() == original
    assert _close_at(d.load_parquet(SYMBOL, TF)) == 3.0
    with pytest.raises(d.AsOfReconstructionError, match="revision log"):
        d.load_parquet(SYMBOL, TF, as_of=TS)


def test_revision_log_uses_the_same_dataset_path_rules(lake: object) -> None:
    from forven.dataeng.revisions import revision_path, revisions_root

    assert revision_path(SYMBOL, TF) == revisions_root() / "BTC-USDT" / "1h.parquet"
    assert revision_path("BRK.B", TF).parent.name == "BRK.B"
    with pytest.raises(ValueError, match="invalid dataset timeframe"):
        revision_path(SYMBOL, "bad/timeframe")
    with pytest.raises(ValueError, match="invalid dataset symbol"):
        revision_path(".invalid", TF)
