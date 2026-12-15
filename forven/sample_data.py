"""Install the shipped example only into a previously empty candle series."""

from __future__ import annotations

import hashlib
import os
import shutil
import sysconfig
import tempfile
from pathlib import Path


# Also checked in the wheel probe. Updating the fixture is a reviewed change.
BTC_SAMPLE_SHA256 = "0a070153116b290a68e7f22e5e1d8c03f0331041072fba6ab89ca269eb0c9305"


def btc_sample() -> Path | None:
    """Resolve the fixed sample location in a checkout or an installed wheel."""
    package_root = Path(__file__).resolve().parent.parent
    for path in (
        package_root / "packaging/config/seed_data/ohlcv/BTC-USDT/1h.parquet",
        package_root / "share/forven/examples/1h.parquet",
        Path(sysconfig.get_path("data")) / "share/forven/examples/1h.parquet",
    ):
        if path.is_file() and not path.is_symlink():
            return path
    return None


def seed_if_absent(source: Path, target: Path, digest: str | None = None) -> bool:
    """Publish a complete, private copy without replacing concurrent writes.

    A tail alone means the operator already has data. A hard link to a
    same-directory temporary file publishes atomically and fails if another
    process created the destination during the copy. The bundle stays separate.
    """
    tail = Path(f"{target}.tail")
    if target.parent.is_symlink() or target.exists() or tail.exists() or tail.is_symlink():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp: Path | None = None
    try:
        with source.open("rb") as src, tempfile.NamedTemporaryFile(
            dir=target.parent, prefix=".forven-seed-", delete=False,
        ) as out:
            tmp = Path(out.name)
            shutil.copyfileobj(src, out)
            out.flush()
            os.fsync(out.fileno())
            if digest is not None:
                out.seek(0)
                if hashlib.file_digest(out, "sha256").hexdigest() != digest:
                    raise ValueError("The example data failed its checksum.")
        if tail.exists() or tail.is_symlink():
            return False
        try:
            os.link(tmp, target)
        except FileExistsError:
            return False
        return True
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
