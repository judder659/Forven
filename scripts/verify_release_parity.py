"""Compare both SMA execution paths on the shipped price samples in an installed wheel.

Run with the isolated wheel interpreter and -I. Each window starts flat and
uses its own warmup. Results are parity checks, never a continuous equity curve.
"""

import hashlib
import json
import os
import runpy
import sys
import tempfile
import tomllib
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "packaging/config/seed_data/ohlcv"


def windows(length: int, size: int = 400) -> list[int]:
    """Cover every input row, overlapping only the last window if necessary."""
    if size < 1 or length < size:
        raise ValueError("Insufficient input rows or invalid window size")
    starts = list(range(0, length - size + 1, size))
    if starts[-1] != length - size:
        starts.append(length - size)
    return starts


def compare(home: Path) -> None:
    import pandas as pd

    from forven import db
    from forven.engine_provenance import BACKTEST_ENGINE_VERSION

    if not Path(db.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()):
        raise RuntimeError("Expected the installed package")
    if db.FORVEN_DB.resolve() != home / "forven.db":
        raise RuntimeError("Unexpected data directory")
    with (ROOT / "pyproject.toml").open("rb") as file:
        expected = tomllib.load(file)["project"]["version"]
    if version("forven") != expected:
        raise RuntimeError("Installed version differs from the checkout")
    db.init_db()
    fx = runpy.run_path(str(ROOT / "tests/test_per_bar_kernel_adapter.py"))
    results = []
    for market in ("BTC-USDT", "ETH-USDT"):
        for period in ("1h", "4h", "1d"):
            path = DATA / market / f"{period}.parquet"
            frame = pd.read_parquet(path).set_index("timestamp")
            if not frame.index.is_monotonic_increasing or not frame.index.is_unique or frame.index.hasnans:
                raise RuntimeError(f"Invalid timestamps in {path.name}")
            gaps = int((frame.index.to_series().diff() > pd.Timedelta("1D" if period == "1d" else period)).sum())
            starts = windows(len(frame))
            digest = hashlib.sha256()
            trades = 0
            for start in starts:
                part = frame.iloc[start:start + 400]
                vector = fx["_run"](fx["_VecSMA"]("VEC", {}), part.copy())
                bar = fx["_run"](fx["_PerBarSMA"]("PB", {}), part.copy())
                reference = fx["_closed"](vector, part)
                if not reference or reference != fx["_closed"](bar, part):
                    raise RuntimeError(f"Execution mismatch or empty result on {market} {period} at row {start}")
                trades += len(reference)
                digest.update(json.dumps([start, reference], sort_keys=True, allow_nan=False, default=str).encode())
            result = {"market": market, "period": period, "rows": len(frame), "windows": len(starts),
                      "gaps": gaps, "closed_trades": trades, "digest": digest.hexdigest(),
                      "input_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            results.append(result)
            print(json.dumps(result, sort_keys=True), flush=True)
    summary = {key: sum(item[key] for item in results) for key in ("rows", "windows", "gaps", "closed_trades")}
    print(json.dumps({"engine": BACKTEST_ENGINE_VERSION, "version": expected, **summary}, sort_keys=True))


def main() -> None:
    if not sys.flags.isolated or sys.prefix == sys.base_prefix:
        raise RuntimeError("Use the clean wheel environment's Python interpreter with -I")
    with tempfile.TemporaryDirectory(prefix="forven-parity-") as temp:
        for key in list(os.environ):
            if key.upper().startswith("FORVEN_"):
                del os.environ[key]
        os.environ.update(HOME=temp, USERPROFILE=temp, FORVEN_HOME=temp, FORVEN_ALLOW_MAINNET="0",
                          FORVEN_DATA_DIR=str(Path(temp) / "ohlcv"), FORVEN_REPO_RESULTS_DIR=str(Path(temp) / "results"))
        compare(Path(temp).resolve())


if __name__ == "__main__":
    main()
