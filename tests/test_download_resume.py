"""Restart recovery for paginated Data Manager and Gauntlet downloads."""

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest

from forven import data, db
from forven.dataeng import jobs
from forven.dataeng.download_pages import DownloadPages, directory
from tests.test_data_job_ownership import _other_api
from tests.test_data_next_acquire import FakeOHLCV, H, _exchange, _hour_now
from tests.test_data_next_acquire import acquire as acquire, lake as lake


def test_system_download_resumes_after_worker_process_dies(
    forven_db: Path, lake: Path, acquire: ModuleType,
) -> None:
    start = _hour_now() - 2500 * H
    worker = """
os.environ['FORVEN_DATA_DIR'] = sys.argv[1]
from forven import data
from forven.dataeng import acquire
import threading
ready = threading.Event()
start = int(sys.argv[2])
existing_id = sys.argv[3]
expected = start + (1000 * 3600000 if existing_id else 0)
class CrashOnSecondPage:
    rateLimit = 0
    def fetch_ohlcv(self, symbol, timeframe, since, limit):
        if since != expected:
            assert since == expected + 1000 * 3600000
            assert ready.wait(5)
            os._exit(0)
        return [[since + i * 3600000, 100, 101, 99, 100, 1] for i in range(limit)]
data._resolve_ohlcv_target = lambda *_: (CrashOnSecondPage(), 'BTC/USDT:USDT', 'binanceusdm')
if existing_id:
    jobs.recover_interrupted()
    job_id = existing_id
else:
    job_id = acquire.submit_ingestion_run('BTC/USDT', '1h', since_ms=start, origin='system')['id']
print(job_id, flush=True)
ready.set()
jobs.wait_for(job_id, timeout=10)
raise AssertionError(jobs.get_job(job_id))
"""
    job_id = _other_api(forven_db, worker, str(lake), str(start), "")
    assert jobs.get_job(job_id)["status"] == "running"
    folder = directory(forven_db, job_id)
    assert len(list(folder.glob("*.page"))) == 1
    assert _other_api(forven_db, worker, str(lake), str(start), job_id) == job_id
    assert len(list(folder.glob("*.page"))) == 2
    assert not data.parquet_path("BTC-USDT", "1h").exists()
    # The persisted UI count can lag an fsynced page. It must never drive paging.
    fake = FakeOHLCV(200, start, start + 2499 * H)
    _exchange("binanceusdm", fake)
    assert jobs.recover_interrupted() == 0
    final = jobs.wait_for(job_id)
    assert final["status"] == "succeeded", final
    assert final["attempts"] == 3
    assert final["progress"]["done"] == 2500
    assert fake.calls[0][1] == start + 2000 * H
    frame = data.load_parquet("BTC-USDT", "1h")
    assert frame["timestamp"].is_unique and len(frame) == 2500
    assert frame["close"].tolist() == [100] * 2000 + [200] * 500
    assert not folder.exists()


def test_startup_claim_is_atomic_and_preserves_deduplication(
    forven_db: Path, acquire: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = Mock()
    monkeypatch.setattr(jobs, "_executor", lambda lane: pool)
    job = acquire.submit_ingestion_run("BTC/USDT", "1h")
    pool.reset_mock()
    with db.get_db() as conn:
        conn.execute("UPDATE kv SET value='dead' WHERE key=?", (jobs._OWNER_PREFIX + job["id"],))
    barrier = threading.Barrier(2)

    def probe(owner: str) -> bool:
        assert owner == "dead"
        barrier.wait(timeout=5)
        return True

    with monkeypatch.context() as startup:
        startup.setattr(jobs, "_owner_gone", probe)
        with ThreadPoolExecutor(max_workers=2) as workers:
            assert list(workers.map(lambda _: jobs.recover_interrupted(), range(2))) == [0, 0]
    jobs.recover_interrupted()  # the new owner is live
    assert acquire.submit_ingestion_run("BTC/USDT", "1h")["id"] == job["id"]
    pool.submit.assert_called_once()
    jobs.cancel_job(job["id"])
    jobs._run(job["id"], pool.submit.call_args.args[2])


def test_cancel_requested_before_crash_prevents_restart(
    forven_db: Path, acquire: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = Mock()
    monkeypatch.setattr(jobs, "_executor", lambda lane: pool)
    job_id = acquire.submit_ingestion_run("BTC/USDT", "1h")["id"]
    jobs._update(job_id, expected="queued", status="running", cancel_requested=1)
    monkeypatch.setattr(jobs, "_owner_gone", lambda _: True)
    jobs.recover_interrupted()
    assert jobs.get_job(job_id)["status"] == "cancelled"
    pool.submit.assert_called_once()
    jobs._run(job_id, pool.submit.call_args.args[2])


def test_damaged_page_is_refetched_and_live_bar_is_never_replayed(
    forven_db: Path, lake: Path,
) -> None:
    now = _hour_now()
    start = now - 5 * H
    pages = DownloadPages(forven_db, "test", {}, lake, now)

    def fetch(price: int) -> FakeOHLCV:
        fake = FakeOHLCV(price, start, now)
        data._fetch_range(fake, "BTC/USDT", "1h", start, now, limit_per_call=2, pages=pages, exchange_id="binance")
        return fake

    assert len(fetch(100).calls) == 3
    first = pages.path("binance", "BTC/USDT", "1h", start)
    first.write_bytes(b"truncated")
    assert [call[1] for call in fetch(120).calls] == [start, now - H]
    assert [call[1] for call in fetch(130).calls] == [now - H]
    assert pages.read(pages.path("other", "BTC/USDT", "1h", start)) is None


def test_failed_checkpoint_write_does_not_publish_or_blame_the_venue(
    forven_db: Path, lake: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import errno

    from forven.dataeng import download_pages

    start = _hour_now() - 2000 * H
    _exchange("binanceusdm", FakeOHLCV(100, start, _hour_now()))
    pages = DownloadPages(forven_db, "full", {}, lake, _hour_now())
    monkeypatch.setattr(download_pages.os, "replace", Mock(side_effect=OSError(errno.ENOSPC, "disk full")))
    with pytest.raises(download_pages.CheckpointError) as exc:
        data.fetch_ohlcv_chunked("BTC/USDT", "1h", since_ms=start, pages=pages)
    assert jobs.classify_error(exc.value)[0] == "disk_full"
    assert data._candle_breaker("binanceusdm").consecutive_failures == 0
    assert not list(pages.folder.iterdir())
    assert not data.parquet_path("BTC-USDT", "1h").exists()
