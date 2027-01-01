"""Synthetic release inputs only. No application startup, profile or transport."""

import hashlib
import json
from pathlib import Path

import pytest

from scripts import paper_runtime_preflight as check, verify_release_soak
from tests.test_release_frontend import _build
from tests.test_verify_release_soak import SHA, _log


def _evidence(root: Path, *, cycles: int = 2881) -> dict:
    root.mkdir()
    log = root / "soak.jsonl"
    _log(log, cycles)
    data = {
        "status": "complete", "exit_code": 0, "revision": SHA, "sha256": hashlib.sha256(log.read_bytes()).hexdigest(),
        "metrics": verify_release_soak.verify(log, SHA), "process_started": 0, "process_ended": 86403,
        "process_duration_s": 86403,
    }
    (root / "report.json").write_text(json.dumps(data))
    return data


def test_git_freeze_and_missing_evidence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    result = [str(tmp_path), SHA, "?? unreleased"]
    monkeypatch.setattr(check, "ROOT", tmp_path)
    monkeypatch.setattr(check.subprocess, "check_output", lambda *a, **kw: result.pop(0))
    report = check.inspect(SHA)
    assert set(report["blocked"]) == {"source", "soak", "pilot", "frontend"}
    assert "untracked" in report["blocked"]["source"]
    result.extend([str(tmp_path), "b" * 40])
    assert "commit" in check.inspect(SHA)["blocked"]["source"]
    with pytest.raises(ValueError):
        check.inspect(SHA[:8])


def test_even_matching_evidence_does_not_imply_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    source, pilot, static, soak = (tmp_path / name for name in ("source", "pilot", "static", "soak"))
    result = [str(source), SHA, ""]
    monkeypatch.setattr(check, "ROOT", source)
    monkeypatch.setattr(check.subprocess, "check_output", lambda *a, **kw: result.pop(0))
    _evidence(soak)
    static.mkdir()
    _build(static)
    pilot.mkdir()
    (pilot / "untrusted.json").write_text('{"qualified":true,"ready":true}')
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert check.main(["--revision", SHA, "--soak", str(soak), "--frontend", str(static),
                       "--paper-pilot", str(pilot)]) == 2
    report = json.loads(capsys.readouterr().out)
    assert set(report["checked"]) == {"source", "soak", "frontend"}
    assert set(report["blocked"]) == {"pilot"} and report["decision"] == "hold"
    assert {"pilot", "reviewer", "handback", "ui", "decision"} <= report["independent_review_required"].keys()
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


def test_pilot_requires_sustained_run_on_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(check, "_source", lambda *args: None)
    (tmp_path / "report.json").write_text("{}")
    record = {"revision": SHA, "mode": "sustained", "elapsed_s": 7 * 86400}

    def verify(folder: Path, revision: str) -> dict:
        assert (folder, revision) == (tmp_path, SHA)
        return record

    monkeypatch.setattr(check.verify_paper_pilot, "verify", verify)
    report = check.inspect(SHA, paper_pilot=tmp_path)
    assert "pilot" in report["checked"] and report["decision"] == "hold"
    for change in ({"revision": "b" * 40}, {"mode": "smoke"}, {"elapsed_s": 7 * 86400 - 1}):
        with monkeypatch.context() as patch:
            for key, value in change.items():
                patch.setitem(record, key, value)
            assert "pilot" in check.inspect(SHA, paper_pilot=tmp_path)["blocked"]


@pytest.mark.parametrize("change", [
    {"revision": "b" * 40}, {"status": "incomplete"}, {"exit_code": False}, {"metrics": {"complete": True}},
    {"sha256": "0" * 64}, {"process_duration_s": 86399}, {"process_started": 42}, {"process_ended": 86400},
])
def test_inconsistent_launcher_report_rejected(tmp_path: Path, change: dict) -> None:
    root = tmp_path / "soak"
    report = _evidence(root)
    (root / "report.json").write_text(json.dumps(report | change))
    assert check._soak(root, SHA)


def test_partial_or_corrupt_evidence_cannot_serve_two_purposes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(check, "_source", lambda *args: None)
    root = tmp_path / "soak"
    _evidence(root, cycles=3)
    report = check.inspect(SHA, soak=root, paper_pilot=root, frontend=tmp_path)
    assert set(report["blocked"]) == {"soak", "pilot", "frontend"}
    assert "incomplete" in report["blocked"]["soak"]
    (root / "soak.jsonl").write_text("PRIVATE malformed record")
    report = check.inspect(SHA, soak=root)
    assert "soak" in report["blocked"] and "PRIVATE" not in str(report)
