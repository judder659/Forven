"""Private, crash-safe OHLCV pages. Only the normal final merge publishes a series."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import shutil
import tempfile
from pathlib import Path

import pandas as pd

from forven.columnar import frame_to_arrow
from forven.result_artifacts import open_result_file, safe_directory

log = logging.getLogger(__name__)


class CheckpointError(OSError):
    """A local storage failure should not trip the exchange circuit breaker."""


def directory(database: Path, job_id: str) -> Path:
    root = database.parent.resolve() / (database.name + ".downloads")
    return root / hashlib.sha256(job_id.encode()).hexdigest()


def discard(database: Path, job_id: str) -> None:
    folder = directory(database, job_id)
    if safe_directory(folder):
        shutil.rmtree(folder)


class DownloadPages:
    """A page is reusable only for the same request, resolved market and cursor."""

    def __init__(self, database: Path, job_id: str, params: dict, lake: Path, started_ms: int) -> None:
        self.folder = directory(database, job_id)
        self.started_ms = started_ms
        self._request = json.dumps([job_id, params, str(lake.resolve())], sort_keys=True)

    def path(self, exchange: str, market: str, timeframe: str, cursor: int) -> Path:
        key = json.dumps([self._request, exchange, market, timeframe, cursor]).encode()
        return self.folder / (hashlib.sha256(key).hexdigest() + ".page")

    def read(self, path: Path) -> pd.DataFrame | None:
        if not path.exists():
            return None
        import pyarrow.parquet as pq

        try:
            with open(path, "rb", opener=open_result_file) as stream:
                digest, payload = stream.read(32), stream.read()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise CheckpointError(exc.errno, str(exc)) from exc
        if digest != hashlib.sha256(path.name.encode() + payload).digest():
            log.warning("Refetching a damaged OHLCV checkpoint page")
            return None
        return pq.read_table(io.BytesIO(payload)).to_pandas()

    def save(self, path: Path, frame: pd.DataFrame) -> None:
        import pyarrow.parquet as pq

        buffer = io.BytesIO()
        pq.write_table(frame_to_arrow(frame), buffer, compression="zstd")
        payload = buffer.getvalue()
        pending = None
        try:
            root = self.folder.parent
            root.mkdir(mode=0o700, exist_ok=True)
            if not safe_directory(root):
                raise OSError("Invalid checkpoint root")
            self.folder.mkdir(mode=0o700, exist_ok=True)
            if not safe_directory(self.folder):
                raise OSError("Invalid checkpoint directory")
            with tempfile.NamedTemporaryFile(dir=self.folder, delete=False) as stream:
                pending = Path(stream.name)
                stream.write(hashlib.sha256(path.name.encode() + payload).digest())
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(pending, path)
        except OSError as exc:
            raise CheckpointError(exc.errno, str(exc)) from exc
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)
