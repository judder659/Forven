import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts.verify_release_soak import EXPECTED_DIGEST, main, verify

SHA = "a" * 40


def _log(path: Path, cycles: int = 3, **header: Any) -> None:
    metadata = {"revision": SHA, "dirty": False, "start": 1, "seconds": 86400, "interval": 30}
    with path.open("w", encoding="utf-8") as stream:
        print(json.dumps(metadata | header), file=stream)
        for index in range(cycles):
            print(json.dumps({
                "cycle": index + 1, "digest": EXPECTED_DIGEST, "elapsed_s": index * 30,
                "wall_time": 2 + index * 30, "rss_bytes": 100 + index, "filter_ms": index, "restored": index % 20 == 0,
                "finished": index == 2880, "trades": 23,
            }), file=stream)


def test_soak_reference_matches_the_real_execution_fixture(forven_db: Path) -> None:
    """Check the actual trade shape before launching a 24-hour rehearsal."""
    from tests import test_per_bar_kernel_adapter as fixture

    frame = fixture._soak_frame()
    trades = fixture._closed(fixture._run(fixture._VecSMA("VEC", {}), frame), frame)
    assert len(trades) == 23
    assert trades == fixture._closed(fixture._run(fixture._PerBarSMA("PB", {}), frame), frame)
    payload = json.dumps(trades, sort_keys=True, default=str, allow_nan=False).encode()
    assert hashlib.sha256(payload).hexdigest() == EXPECTED_DIGEST
    # The new entry cost is the only addition to the original reference.
    for trade in trades:
        cost = (fixture.FEE_BPS + fixture.SLIP_BPS) / 10_000 * fixture.LEVERAGE * trade["size_fraction_raw"]
        assert trade["entry_drag_pct_raw"] == pytest.approx(cost, rel=1e-12)
    prior = [{k: v for k, v in trade.items() if k != "entry_drag_pct_raw"} for trade in trades]
    payload = json.dumps(prior, sort_keys=True, default=str, allow_nan=False).encode()
    assert hashlib.sha256(payload).hexdigest() == "96670aeb357ed3b87240ac8b6030aec751f5b91683d10c6343ba59edd5b29417"


def test_exit_distinguishes_partial_from_complete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "samples.jsonl"
    monkeypatch.setattr(sys, "argv", ["check", str(path), "--revision", SHA])
    _log(path)
    assert main() == 2
    _log(path, 2881)
    assert main() == 0
    evidence = verify(path, SHA)
    assert evidence["restores"] == 145
    assert evidence["rss_peak"] == 2980
    assert evidence["p95_ms"] == 2736


@pytest.mark.parametrize("header", [
    {"dirty": True}, {"revision": "b" * 40}, {"seconds": 60}, {"interval": 300},
])
def test_requires_clean_full_run_configuration(tmp_path: Path, header: dict[str, Any]) -> None:
    path = tmp_path / "samples.jsonl"
    _log(path, **header)
    with pytest.raises(ValueError):
        verify(path, SHA)


@pytest.mark.parametrize(("index", "change"), [
    (1, {"digest": "0" * 64}), (1, {"restored": False}), (2, {"finished": True}),
    (2, {"elapsed_s": 2}), (2, {"elapsed_s": 3600}), (2, {"cycle": 1}),
    (2, {"wall_time": 1}), (2, {"wall_time": 3602}), (2, {"wall_time": None}),
    (2, {"trades": 22}), (2, {"filter_ms": float("nan")}), (2, {"rss_bytes": 0}),
    (21, {"restored": False}), (2881, {"restored": False}), (2881, {"finished": False}),
])
def test_invalid_evidence_is_rejected(tmp_path: Path, index: int, change: dict[str, Any]) -> None:
    path = tmp_path / "samples.jsonl"
    _log(path, min(index + 1, 2881))
    lines = path.read_text(encoding="utf-8").splitlines()
    lines[index] = json.dumps(json.loads(lines[index]) | change)
    path.write_text("\n".join(lines), encoding="utf-8")
    with pytest.raises(ValueError):
        verify(path, SHA)


def test_concatenating_logs_cannot_extend_a_run(tmp_path: Path) -> None:
    path = tmp_path / "samples.jsonl"
    _log(path)
    path.write_bytes(path.read_bytes() * 2)
    with pytest.raises(ValueError):
        verify(path, SHA)


@pytest.mark.parametrize(("now", "stale"), [(65, False), (123, True), (0, True)])
def test_partial_run_reports_staleness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    now: int, stale: bool,
) -> None:
    path = tmp_path / "samples.jsonl"
    _log(path)
    monkeypatch.setattr(sys, "argv", ["check", str(path), "--revision", SHA])
    monkeypatch.setattr("scripts.verify_release_soak.time.time", lambda: now)
    assert main() == 2
    assert json.loads(capsys.readouterr().out)["stale"] == stale
