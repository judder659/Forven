"""2026-06-13 — extract_insight dropped 100% of insights (165/165 one night) when the
model's JSON was fenced, prefixed with prose, or truncated. _parse_insight_json now
tolerates fences and recovers the outermost {...} object; the action allowlist still
gates partial dicts."""
import forven.quant_skills_extractor as qse
import pytest


def test_independent_backtest_leaves_skill_extraction_in_background(monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import Future
    from unittest.mock import Mock

    pending = Mock(spec=Future)
    submit = Mock(return_value=pending)
    monkeypatch.setattr(qse._executor, "submit", submit)
    qse.maybe_extract({"metrics": {"total_trades": 42}})
    submit.assert_called_once()
    pending.result.assert_not_called()


def test_parse_clean_json():
    out = qse._parse_insight_json('{"action": "skip", "pattern": "x"}')
    assert out == {"action": "skip", "pattern": "x"}


def test_parse_fenced_json():
    text = '```json\n{"action": "update_skill", "skill_name": "rsi-mr"}\n```'
    assert qse._parse_insight_json(text) == {"action": "update_skill", "skill_name": "rsi-mr"}


def test_parse_prose_wrapped_json_recovers_via_brace_slice():
    text = 'Here is the analysis you asked for:\n{"action": "new_hypothesis", "pattern": "vol-expansion"}\nHope that helps!'
    assert qse._parse_insight_json(text) == {"action": "new_hypothesis", "pattern": "vol-expansion"}


def test_parse_truncated_json_returns_none():
    # Genuinely unclosed/invalid — no balanced object to recover.
    assert qse._parse_insight_json('{"action": "update_skill", "observation": "the sharpe was') is None


def test_parse_non_dict_json_returns_none():
    assert qse._parse_insight_json('["not", "a", "dict"]') is None
    assert qse._parse_insight_json("") is None


@pytest.fixture
def authorized_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise response parsing only after the normal authorization check."""
    monkeypatch.setattr("forven.model_selection.enforcement_enabled", lambda: True)
    monkeypatch.setattr("forven.model_selection.allowed_pairs", lambda: {("openai", "gpt-x")})
    monkeypatch.setattr(
        "forven.model_routing.get_auxiliary_routing",
        lambda _task: {"provider": "openai", "model_id": "gpt-x"},
    )


def test_extract_insight_recovers_prose_wrapped_response(monkeypatch, authorized_route):
    monkeypatch.setattr(
        "forven.ai.call_ai_sync",
        lambda **_kwargs: 'Sure!\n{"action": "skip", "observation": "unremarkable"}\n',
    )
    out = qse.extract_insight({"metrics": {"total_trades": 5}}, [])
    assert out is not None
    assert out["action"] == "skip"


def test_extract_insight_rejects_bad_action_after_recovery(monkeypatch, authorized_route):
    monkeypatch.setattr(
        "forven.ai.call_ai_sync",
        lambda **_kwargs: '{"action": "delete_everything", "pattern": "evil"}',
    )
    # Recovered dict carries an action outside the allowlist -> rejected.
    assert qse.extract_insight({"metrics": {"total_trades": 5}}, []) is None


def test_extract_insight_returns_none_on_unparseable(monkeypatch, authorized_route):
    monkeypatch.setattr("forven.ai.call_ai_sync", lambda **_kwargs: "not json at all, sorry")
    assert qse.extract_insight({"metrics": {"total_trades": 5}}, []) is None


def test_provider_free_backtest_never_attempts_optional_ai(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from forven import model_selection

    monkeypatch.setattr(model_selection, "enforcement_enabled", lambda: True)
    monkeypatch.setattr(model_selection, "allowed_pairs", set)
    monkeypatch.setattr("forven.model_routing.get_auxiliary_routing",
                        lambda _: {"provider": "openai", "model_id": "demo"})
    monkeypatch.setattr("forven.ai.call_ai_sync", lambda **_: pytest.fail("unconfigured model call"))
    monkeypatch.setattr(qse, "_relevant_skills", lambda *_args, **_kwargs: [])
    qse._extract_and_store({"metrics": {"total_trades": 40}})
    assert not caplog.records


def test_insight_uses_only_selected_fallback_when_primary_is_disconnected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import model_selection

    monkeypatch.setattr(model_selection, "enforcement_enabled", lambda: True)
    monkeypatch.setattr(model_selection, "allowed_pairs", lambda: {("local", "chosen")})
    monkeypatch.setattr("forven.model_routing.get_auxiliary_routing", lambda _: {
        "provider": "disconnected", "model_id": "default",
        "fallbacks": [("local", "chosen"), ("other", "unselected")],
    })
    calls = []
    monkeypatch.setattr("forven.ai.call_ai_sync", lambda **kw: calls.append(kw) or '{"action":"skip"}')
    assert qse.extract_insight({"metrics": {"total_trades": 40}}, []) == {"action": "skip"}
    assert len(calls) == 1
    assert (calls[0]["provider"], calls[0]["model"]) == ("local", "chosen")
    assert calls[0]["route"] == [("local", "chosen")]
    assert calls[0]["fallback"] is False


@pytest.mark.parametrize("local_profile", [False, True])
def test_first_backtest_in_a_worker_without_api_startup(
    monkeypatch: pytest.MonkeyPatch, local_profile: bool, caplog: pytest.LogCaptureFixture,
) -> None:
    """Local profiles survive startup migration; seeded routes alone never authorize a request."""
    from forven import model_routing, model_selection
    from forven.auth import store

    settings: dict = {}
    monkeypatch.setattr(model_selection, "kv_get", settings.get)
    monkeypatch.setattr(model_selection, "kv_set", settings.__setitem__)
    monkeypatch.setattr(model_selection, "_agent_selections", set)
    profiles = {"lmstudio:default": {"base_url": "http://127.0.0.1:1234"}} if local_profile else {}
    monkeypatch.setattr(store, "load_auth", lambda: {"profiles": profiles})
    monkeypatch.setattr(store, "get_profile", lambda provider: profiles.get(f"{provider}:default"))
    monkeypatch.setattr(store, "get_token", lambda provider: "")
    routing = {"provider": "lmstudio", "model_id": "local-model"} if local_profile else {
        "provider": "openrouter", "model_id": "seeded-default",
    }
    monkeypatch.setattr(model_routing, "get_auxiliary_routing", lambda _: routing)
    monkeypatch.setattr(model_routing, "get_model_routing", lambda: {"auxiliary": {"skill_extraction": routing}})
    calls = []
    monkeypatch.setattr("forven.ai.call_ai_sync", lambda **kw: calls.append(kw) or '{"action":"skip"}')

    assert not model_selection.enforcement_enabled()
    result = qse.extract_insight({"metrics": {"total_trades": 40}}, [])
    if local_profile:
        assert result == {"action": "skip"}
        assert [call["route"] for call in calls] == [[("lmstudio", "local-model")]]
    else:
        assert not calls and result is None
    assert model_selection.enforcement_enabled()
    assert not [r for r in caplog.records if r.levelname in ("WARNING", "ERROR", "CRITICAL")]
