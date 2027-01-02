"""All proof checks here are recordings. The measured journals stay out of the repository."""

import json
from pathlib import Path

import pytest

from scripts import openai_reviewer as oauth, reviewer_design as design, verify_subscription_reviewer as proof


@pytest.mark.asyncio
async def test_design_is_blinded_and_never_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("socket.socket.connect", lambda *a: pytest.fail("No provider access"))
    monkeypatch.setattr(oauth, "_login", lambda: "fake")
    calls = []
    folder = tmp_path / "design"
    folder.mkdir()
    frozen = design.manifest()
    pin = design.panel.repo.digest(frozen)
    design.panel.write_new(folder / "freeze.json", frozen)

    async def recording(token: str, model: str, **options: object) -> dict:
        assert token == "fake" and model == oauth.TRANSFER_MODEL and not options["tools"]
        assert options["instructions"] == design.INSTRUCTIONS and options["response_schema"] == design.SCHEMA
        case = list(design.cases.CASES)[len(calls)]
        assert options["messages"] == [{"role": "user", "content": design.panel.repo.encode(design.cases.CASES[case])}]
        calls.append(case)
        choice, refs = design.key.KEY[case]
        return dict(response_id=f"fake-{case}", response_model=model, tool_calls=[], truncated=False,
                    text=json.dumps({"choice": choice, "citations": refs}),
                    usage=dict(input_tokens=320, output_tokens=15, total_tokens=335))

    monkeypatch.setattr(oauth.codex_responses, "call_codex", recording)
    result = await design.run(folder, pin)
    assert len(calls) == 3 and result == design.score(folder, pin)
    assert result["calendar"]["follow_up"] == {"pooled_pp": 0.8, "matched_pp": 0}
    assert result["queue"]["follow_up"] == {"original_minutes": -13, "warm_minutes": 2, "cold_minutes": 2}
    assert result["negative"]["follow_up"] == {}
    with pytest.raises(FileExistsError):
        await design.run(folder, pin)
    paper = folder / "calendar.json"
    paper.write_text((folder / "queue.json").read_text())
    with pytest.raises(ValueError, match="journal"):
        design.score(folder, pin)
    assert len(calls) == 3


def test_private_proof_rejects_missing_or_edited_rehearsal(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="evidence"):
        proof._service(tmp_path, "1" * 64)
    design.panel.write_new(tmp_path / "test.json", {"scope": "recording"})
    pin = design.panel.repo.digest({"test.json": {"scope": "recording"}})
    proof._match(tmp_path, pin)
    (tmp_path / "test.json").write_text('{"scope":"something else"}')
    with pytest.raises(ValueError, match="evidence"):
        proof._match(tmp_path, pin)
