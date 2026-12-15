"""First-run examples use only local, verified candles and preserve operator files."""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd
import pytest
from fastapi import HTTPException

from forven import config, data
from forven.api_domains import manual_backtest


@pytest.fixture()
def destination(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "profile" / "data" / "ohlcv"
    monkeypatch.setenv("FORVEN_HOME", str(tmp_path / "profile"))
    monkeypatch.setenv("FORVEN_DATA_DIR", str(root))
    monkeypatch.setattr(data, "DATA_DIR", root)
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {})
    monkeypatch.setattr("forven.research_contract.research_read_cutoff", lambda: pd.Timestamp("2026-07-01", tz="UTC"))
    data._invalidate_catalog_cache()
    yield root / "BTC-USDT" / "1h.parquet"
    data._invalidate_catalog_cache()


def test_first_run_is_opt_in_and_idempotent_without_overwriting(destination: Path) -> None:
    from forven.dataeng.contracts import spec_contract
    from forven.sample_data import BTC_SAMPLE_SHA256

    assert "example" not in manual_backtest.manual_backtest_defaults()
    example = manual_backtest.manual_backtest_defaults(example=True)["example"]
    assert example == {"source": "bundled", "start_date": "2026-01-22", "end_date": "2026-04-22"}
    assert not destination.exists()
    imported = manual_backtest.install_example_data()["example"]
    assert imported == {**example, "source": "local"}
    assert hashlib.sha256(destination.read_bytes()).hexdigest() == BTC_SAMPLE_SHA256
    report = spec_contract("BTC", "1h", start_date=imported["start_date"], end_date=imported["end_date"])
    assert report["verdict"] == "ready", report
    before = destination.stat()
    with pytest.raises(HTTPException) as conflict:
        manual_backtest.install_example_data()
    assert conflict.value.status_code == 409
    assert destination.stat().st_mtime_ns == before.st_mtime_ns


def test_packaged_bootstrap_preserves_a_tail_even_without_a_cold_file(
    destination: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_root = destination.parents[3] / "seeds"
    source = seed_root / "ohlcv" / "BTC-USDT" / "1h.parquet"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"seed")
    source.with_name("notes.txt").write_text("ignore", encoding="utf-8")
    monkeypatch.setenv("FORVEN_DEFAULT_SEED_DATA", str(seed_root))
    tail = Path(f"{destination}.tail")
    tail.parent.mkdir(parents=True)
    tail.write_bytes(b"operator history")
    assert config.ensure_seed_data_bootstrapped() == 0
    assert not destination.exists()
    assert not destination.with_name("notes.txt").exists()
    assert tail.read_bytes() == b"operator history"


@pytest.mark.parametrize("suffix", ["", ".tail"])
def test_an_unreadable_existing_series_is_not_an_empty_library(destination: Path, suffix: str) -> None:
    existing = Path(f"{destination}{suffix}")
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"operator data")
    assert manual_backtest.manual_backtest_defaults(example=True)["example"]["source"] == "unreadable"
    with pytest.raises(HTTPException) as conflict:
        manual_backtest.install_example_data()
    assert conflict.value.status_code == 409
    assert list(existing.parent.iterdir()) == [existing]
    assert existing.read_bytes() == b"operator data"


def test_example_ends_before_a_sealed_holdout(destination: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("forven.research_contract.research_read_cutoff", lambda: pd.Timestamp("2026-01-01", tz="UTC"))
    example = manual_backtest.manual_backtest_defaults(example=True)["example"]
    assert example["end_date"] == "2025-12-31"
    assert example["start_date"] == "2025-09-30"
    assert not destination.exists()


def test_broken_bundle_is_rejected_without_leaving_a_partial_file(
    destination: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from forven import sample_data

    source = tmp_path / "broken.parquet"
    source.write_bytes(b"incomplete")
    monkeypatch.setattr(sample_data, "btc_sample", lambda: source)
    with pytest.raises(HTTPException) as invalid:
        manual_backtest.install_example_data()
    assert invalid.value.status_code == 503
    assert not destination.exists()
    assert not list(destination.parent.glob("*"))


def test_concurrent_seed_publications_are_exclusive(destination: Path) -> None:
    from forven.sample_data import BTC_SAMPLE_SHA256, btc_sample, seed_if_absent

    source = btc_sample()
    assert source is not None
    with ThreadPoolExecutor(max_workers=4) as executor:
        writes = list(executor.map(lambda _: seed_if_absent(source, destination, BTC_SAMPLE_SHA256), range(4)))
    assert sorted(writes) == [False, False, False, True]
    assert list(destination.parent.iterdir()) == [destination]
    assert hashlib.sha256(destination.read_bytes()).hexdigest() == BTC_SAMPLE_SHA256
