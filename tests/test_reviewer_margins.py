"""Freshness, blinding and separation of judgment from operational qualification."""

from collections import Counter
import json
from pathlib import Path

import pytest

from scripts import openai_reviewer as run, reviewer_qualification as panel
from tests import reviewer_margin_key


def test_fourth_panel_blind_and_paired(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("socket.socket.connect", lambda *a: pytest.fail("offline only"))
    manifest, packets, requests = panel._panel(run.route(), margins=True)
    assert manifest["panel"] == panel.MARGINS and len(requests) == 48
    assert Counter(p["subject"] for p in packets.values()) == {"strategy": 12, "setting": 12}
    assert [arm for _, arm in manifest["order"][::2]] == ["measurements", "with_checks"] * 12
    paired = {}
    for (name, arm), req in zip(manifest["order"], requests, strict=True):
        system, user = req["messages"]
        assert all(tok not in str(req["messages"]) for tok in (name, "gold", "conclusion", "reviewer_margin"))
        body = json.loads(user["content"])
        for check in body["checks_name_value_threshold_optional_status"]:
            assert len(check) == (4 if arm == "with_checks" else 3)
            del check[3:]
        assert paired.setdefault(name, (system, body)) == (system, body)
    assert float(paired["E05"][1]["signed_measurements"]["later_A_bp"]) == 0
    assert paired["F10"][1]["signed_measurements"]["worst_scan_delay_percent_of_limit"] == 90
    with pytest.raises(ValueError, match="one panel"):
        panel._panel(run.route(), margins=True, confirmation=True)


def test_score_separates_correctness_from_qualification(tmp_path: Path) -> None:
    route = run.route()
    pin = panel.freeze(tmp_path, route, margins=True)
    root = tmp_path / panel.MARGINS
    manifest = panel._read(root / "freeze.json")
    assert not panel.score(tmp_path, route, pin, margins=True)["judgment_passed"]
    for i, (name, _) in enumerate(manifest["order"]):
        outcome, flags, notes = reviewer_margin_key.EXPECTED[name]
        panel.write_new(root / "receipts" / f"{i+1:02}.json", {
            "call_id": f"fake-{i}", "route_sha256": panel.repo.digest(route.model_dump()),
            "request_sha256": manifest["requests"][i], "input_tokens": 500, "output_tokens": 45,
            "elapsed_ms": 500, "provider_microusd": 150, "fee_basis": "subscription_estimate",
            "response": json.dumps(dict(outcome=outcome, flags=flags, notes=notes)),
        })
    score = panel.score(tmp_path, route, pin, margins=True)
    assert score["judgment_passed"] and score["secondary_coverage_passed"]
    assert not score["qualified"] and not score["trusted_publication"]
    assert "incremental_value_unproved" in score["holds"]
    with pytest.raises(FileExistsError):
        panel.freeze(tmp_path, route, margins=True)


@pytest.mark.asyncio
async def test_model_transfer_uses_its_own_route_and_new_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests import reviewer_recovery_key

    monkeypatch.setattr("socket.socket.connect", lambda *a: pytest.fail("offline only"))
    monkeypatch.setattr(run, "_login", lambda: "fake")
    route = run.route(transfer=True)
    assert route != run.route() and route.model == "gpt-6.2-sol"
    pin = panel.freeze(tmp_path, route, transfer=True)
    manifest = panel._read(tmp_path / panel.TRANSFER / "freeze.json")
    assert len(manifest["order"]) == 48 and manifest["max_microusd"] <= run.CEILING
    sent = []

    async def fake(messages: list[dict], token: str, model: str) -> dict:
        assert model == route.model and token == "fake"
        name, _ = manifest["order"][len(sent)]
        outcome, flags, notes = reviewer_recovery_key.EXPECTED[name]
        sent.append(panel.repo.digest(messages))
        return dict(response_model=model, truncated=False, tool_calls=[], response_id=f"call-{len(sent)}",
                    usage=dict(input_tokens=1100, output_tokens=40, total_tokens=1140),
                    text=json.dumps(dict(outcome=outcome, flags=flags, notes=notes)))

    monkeypatch.setattr(run, "_review", fake)
    result = await run.execute(tmp_path, pin, transfer=True)
    assert len(set(sent)) == 48 and result["judgment_passed"] and not result["qualified"]
    assert result["totals"]["with_checks"]["provider_microusd"] == 24 * 2600
