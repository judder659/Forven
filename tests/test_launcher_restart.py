from pathlib import Path

import pytest

from forven.launcher_restart import consume_startup_request, request_identity


def test_cold_start_only_consumes_the_observed_restart_request(tmp_path: Path) -> None:
    marker = tmp_path / "restart.request"
    assert request_identity(marker) == ""
    marker.write_text("older request", encoding="utf-8")
    first = request_identity(marker)
    assert not consume_startup_request(marker, "")
    later = tmp_path / "request.tmp"
    later.write_text("newer request", encoding="utf-8")
    later.replace(marker)
    assert request_identity(marker, marker.stat().st_mtime_ns - 1) == ""
    assert not consume_startup_request(marker, first)
    assert marker.read_text(encoding="utf-8") == "newer request"
    assert consume_startup_request(marker, request_identity(marker))
    assert not marker.exists()
    assert not list(tmp_path.glob("restart-claim-*"))


@pytest.mark.parametrize("after_claim", [False, True])
def test_a_request_published_during_marker_claim_stays_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_claim: bool,
) -> None:
    marker = tmp_path / "restart.request"
    marker.write_text("older request", encoding="utf-8")
    first = request_identity(marker)
    rename = Path.rename

    def replace_during_claim(path: Path, target: Path) -> Path:
        if path != marker:
            return rename(path, target)
        incoming = tmp_path / "incoming"
        incoming.write_text("newer request", encoding="utf-8")
        incoming.replace(marker)
        claimed = rename(path, target)
        if after_claim:
            incoming.write_text("latest request", encoding="utf-8")
            incoming.replace(marker)
        return claimed

    monkeypatch.setattr(Path, "rename", replace_during_claim)
    assert not consume_startup_request(marker, first)
    assert marker.read_text(encoding="utf-8") == ("latest request" if after_claim else "newer request")
    assert not list(tmp_path.glob("restart-claim-*"))
