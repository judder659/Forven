"""Tests for the Forven MCP server.

These do not spawn a backend — they verify that the FastMCP server builds,
registers every expected tool, and that each tool has a non-empty
description (MCP clients display this to users, so a blank description is
a bug). Session stickiness and the robustness submission fan-out are
exercised against a stub client. For end-to-end smoke of the HTTP layer,
see the README snippet — that requires a live backend.
"""

from __future__ import annotations

import asyncio
from typing import Any

from forven.mcp_server.server import (
    _SessionTracker,
    _normalize_robustness_tests,
    _split_dataset_id,
    build_server,
)


EXPECTED_TOOL_NAMES = {
    "forven_get_context",
    "forven_list_sessions",
    "forven_get_session",
    "forven_list_strategies",
    "forven_get_recent_runs",
    "forven_get_result",
    "forven_get_robustness_result",
    "forven_get_gate_report",
    "forven_get_quant_skills",
    "forven_get_data_readiness",
    "forven_create_session",
    "forven_close_session",
    "forven_register_strategy_file",
    "forven_run_backtest",
    "forven_create_strategy",
    "forven_run_optimization",
    "forven_run_robustness",
    "forven_promote_strategy",
    "forven_get_paper_readiness",
    "forven_start_paper_session",
    "forven_run_gauntlet_candidate",
    "forven_get_probation",
    "forven_reduce_probation_risk",
}


class StubClient:
    """Records calls; returns canned payloads keyed by path prefix."""

    base_url = "http://stub"
    api_key = ""
    operator_key = ""

    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.responses = responses or {}
        self.calls: list[tuple[str, str, Any]] = []
        self._session_counter = 0

    def _lookup(self, path: str) -> Any:
        for prefix, payload in self.responses.items():
            if path.startswith(prefix):
                return payload
        return {}

    def get(self, path: str, params: dict | None = None) -> Any:
        self.calls.append(("GET", path, params))
        return self._lookup(path)

    def post(self, path: str, json_body: dict | None = None, *, timeout: float | None = None) -> Any:
        self.calls.append(("POST", path, json_body))
        if path == "/api/ai-dropzone/sessions":
            self._session_counter += 1
            return {"id": f"ADZ-{self._session_counter:04d}", "status": "active"}
        return self._lookup(path)


def _list_tool_names() -> list[str]:
    server = build_server(client=StubClient())
    tools = asyncio.run(server.list_tools())
    return [t.name for t in tools]


def test_build_server_registers_expected_tools():
    names = set(_list_tool_names())
    assert names == EXPECTED_TOOL_NAMES, f"missing: {EXPECTED_TOOL_NAMES - names}; unexpected: {names - EXPECTED_TOOL_NAMES}"


def test_all_tools_have_descriptions():
    server = build_server(client=StubClient())
    tools = asyncio.run(server.list_tools())
    for t in tools:
        assert t.description and t.description.strip(), f"tool {t.name} has no description"


def test_tools_namespaced_with_forven_prefix():
    for name in _list_tool_names():
        assert name.startswith("forven_"), f"tool {name} missing forven_ prefix — will collide with other MCP servers"


def test_register_strategy_file_schema_has_required_file_path():
    server = build_server(client=StubClient())
    tools = asyncio.run(server.list_tools())
    reg = next(t for t in tools if t.name == "forven_register_strategy_file")
    schema = reg.inputSchema
    assert schema.get("type") == "object"
    props = schema.get("properties", {})
    assert "file_path" in props
    # session_id is optional
    assert "session_id" in props


def test_run_backtest_schema_exposes_session_id():
    server = build_server(client=StubClient())
    tools = asyncio.run(server.list_tools())
    bt = next(t for t in tools if t.name == "forven_run_backtest")
    props = bt.inputSchema.get("properties", {})
    assert "strategy_id" in props
    assert "dataset_id" in props
    assert "session_id" in props
    assert "compact" in props


def test_lifecycle_tools_exposed():
    server = build_server(client=StubClient())
    tools = asyncio.run(server.list_tools())
    by_name = {t.name: t for t in tools}
    for name in [
        "forven_run_robustness",
        "forven_get_robustness_result",
        "forven_promote_strategy",
        "forven_get_gate_report",
        "forven_start_paper_session",
        "forven_run_gauntlet_candidate",
    ]:
        assert name in by_name


# ── Session stickiness ─────────────────────────────────────────────────


def test_session_tracker_auto_opens_and_reuses():
    stub = StubClient()
    tracker = _SessionTracker(stub)  # type: ignore[arg-type]

    first = tracker.resolve(None, auto_label="auto · test")
    assert first == "ADZ-0001"
    assert tracker.owned == ["ADZ-0001"]

    # Second resolve reuses the sticky session — no new create call.
    second = tracker.resolve(None, auto_label="auto · test")
    assert second == "ADZ-0001"
    creates = [c for c in stub.calls if c[0] == "POST" and c[1] == "/api/ai-dropzone/sessions"]
    assert len(creates) == 1


def test_session_tracker_explicit_id_switches_without_ownership():
    stub = StubClient()
    tracker = _SessionTracker(stub)  # type: ignore[arg-type]

    resolved = tracker.resolve("ADZ-9999", auto_label="ignored")
    assert resolved == "ADZ-9999"
    assert tracker.active == "ADZ-9999"
    assert tracker.owned == []  # not ours — disconnect must not close it

    # Later calls keep tagging to the adopted session.
    assert tracker.resolve(None, auto_label="ignored") == "ADZ-9999"


def test_session_tracker_close_owned_on_exit_only_closes_owned():
    stub = StubClient()
    tracker = _SessionTracker(stub)  # type: ignore[arg-type]
    tracker.adopt("ADZ-7777")  # operator session, not owned
    tracker.close_owned_on_exit()
    closes = [c for c in stub.calls if c[1].endswith("/close")]
    assert closes == []


def test_release_clears_active_and_ownership():
    stub = StubClient()
    tracker = _SessionTracker(stub)  # type: ignore[arg-type]
    sid = tracker.resolve(None, auto_label="x")
    tracker.release(sid)
    assert tracker.active is None
    assert tracker.owned == []


# ── Robustness helpers ─────────────────────────────────────────────────


def test_normalize_robustness_tests_defaults_and_aliases():
    assert _normalize_robustness_tests(None) == ["walk_forward", "cost_stress", "param_jitter"]
    assert _normalize_robustness_tests(["wfa", "jitter", "cost"]) == [
        "walk_forward",
        "param_jitter",
        "cost_stress",
    ]
    assert _normalize_robustness_tests(["bogus"]) == []


def test_split_dataset_id():
    assert _split_dataset_id("BTC/USDT-1h") == ("BTC/USDT", "1h")
    assert _split_dataset_id("ETH-4h") == ("ETH", "4h")
    assert _split_dataset_id(None) == (None, None)


def test_run_robustness_submits_persisted_endpoints():
    stub = StubClient(
        responses={
            "/api/results": {
                "results": [
                    {"result_id": "S1-btc-1", "result_type": "backtest"},
                ]
            },
            "/api/robustness/walk-forward/submit": {"job_id": "j1", "result_id": "r1", "status": "running"},
            "/api/robustness/cost-stress/submit": {"job_id": "j2", "result_id": "r2", "status": "running"},
            "/api/robustness/param-jitter/submit": {"job_id": "j3", "result_id": "r3", "status": "running"},
        }
    )
    server = build_server(client=stub)  # type: ignore[arg-type]

    async def _call():
        return await server.call_tool(
            "forven_run_robustness",
            {"strategy_id": "S00001", "dataset_id": "BTC/USDT-1h"},
        )

    asyncio.run(_call())
    submit_paths = [c[1] for c in stub.calls if "/submit" in c[1]]
    assert submit_paths == [
        "/api/robustness/walk-forward/submit",
        "/api/robustness/cost-stress/submit",
        "/api/robustness/param-jitter/submit",
    ]
    # param_jitter auto-resolved the baseline backtest result.
    jitter_body = next(c[2] for c in stub.calls if c[1] == "/api/robustness/param-jitter/submit")
    assert jitter_body == {"strategy_id": "S00001", "result_id": "S1-btc-1"}
    # cost_stress replays the same baseline's window, as the gauntlet does.
    cost_body = next(c[2] for c in stub.calls if c[1] == "/api/robustness/cost-stress/submit")
    assert cost_body == {
        "strategy_id": "S00001",
        "symbol": "BTC/USDT",
        "timeframe": "1h",
        "baseline_result_id": "S1-btc-1",
    }


def _cost_stress_body(results: list[dict[str, Any]]) -> dict[str, Any]:
    stub = StubClient(
        responses={
            "/api/results": {"results": results},
            "/api/robustness/cost-stress/submit": {"job_id": "j2", "result_id": "r2", "status": "running"},
        }
    )
    server = build_server(client=stub)  # type: ignore[arg-type]
    asyncio.run(
        server.call_tool(
            "forven_run_robustness",
            {"strategy_id": "S00001", "dataset_id": "BTC/USDT-1h", "tests": ["cost_stress"]},
        )
    )
    return next(c[2] for c in stub.calls if c[1] == "/api/robustness/cost-stress/submit")


def test_cost_stress_alone_still_resolves_the_baseline():
    body = _cost_stress_body([{"result_id": "S1-btc-7", "result_type": "backtest"}])

    assert body["baseline_result_id"] == "S1-btc-7"


def test_cost_stress_without_a_backtest_still_submits():
    body = _cost_stress_body([])

    assert body == {"strategy_id": "S00001", "symbol": "BTC/USDT", "timeframe": "1h"}


def test_tool_reference_and_workflow_match_the_published_schema() -> None:
    import re
    from pathlib import Path

    tools = {t.name: t for t in asyncio.run(build_server(client=StubClient()).list_tools())}
    manual = (Path(__file__).resolve().parents[1] / "docs" / "mcp-server.md").read_text(encoding="utf-8")
    assert set(re.findall(r"^\| `(forven_[a-z_]+)` \|", manual, re.MULTILINE)) == set(tools)
    assert "STEP 5" in tools["forven_run_gauntlet_candidate"].description
    assert "STEP 6" in tools["forven_get_gate_report"].description
    for name in ("forven_run_backtest", "forven_run_optimization", "forven_run_robustness"):
        assert "Optional" in tools[name].description
        assert "STEP" not in tools[name].description
    assert "forven serve" not in manual


def _manual_probe(client: StubClient, **options: Any) -> dict[str, Any]:
    _, response = asyncio.run(build_server(client=client).call_tool(
        "forven_run_robustness", {"strategy_id": "S1", "dataset_id": "BTC/USDT-1h", "tests": ["jitter"], **options},
    ))
    return response


def test_manual_validation_takes_the_reports_current_baseline_without_searching_names() -> None:
    report = {"ok": True, "strategy_id": "S1", "agent_may_promote": False, "latest_result": {"result_id": "canonical"}}
    stub = StubClient(responses={
        "/api/lifecycle/strategies/S1/gate-report": report,
        "/api/results": [{"result_id": "experiment"}, {"strategy_id": "S11", "result_id": "other"}],
        "/api/robustness/param-jitter/submit": {"result_id": "r1", "status": "running"},
    })
    response = _manual_probe(stub)
    assert response["ok"] and response["baseline_result_id"] == "canonical"
    assert stub.calls == [
        ("GET", "/api/lifecycle/strategies/S1/gate-report", None),
        ("POST", "/api/robustness/param-jitter/submit", {"strategy_id": "S1", "result_id": "canonical"}),
    ]
    report["latest_result"] = None
    stub.calls.clear()
    response = _manual_probe(stub)
    assert not response["ok"] and "baseline" in response["errors"]["param_jitter"]
    assert stub.calls == [("GET", "/api/lifecycle/strategies/S1/gate-report", None)]


def test_manual_validation_preserves_a_running_or_waiting_workflow() -> None:
    for status in ("pending", "running"):
        stub = StubClient(responses={
            "/api/lifecycle/strategies/S1/gate-report": {
                "ok": True, "strategy_id": "S1", "agent_may_promote": False, "workflow": {"status": status},
            },
        })
        response = _manual_probe(stub, baseline_result_id="explicit")
        assert response["status"] == "workflow_managed"
        assert response["submitted"] == {}
        assert stub.calls == [("GET", "/api/lifecycle/strategies/S1/gate-report", None)]


def test_manual_validation_checks_the_selected_baseline_before_submitting() -> None:
    good = {"strategy_id": "S1", "result_type": "backtest", "result_id": "explicit"}
    for override in (
        {"strategy_id": "S11"}, {"result_id": "other"}, {"strategy_id": None}, {"deleted_at": "yesterday"},
        {"config": {"what_if": True}}, {"config": {"offline_example": True}}, {"metrics": {"error": "failed"}},
        {"result_type": "holdout"}, {"config": {"status": "pending"}}, {"metrics": {"status": "invalid"}},
    ):
        client = StubClient(responses={
            "/api/lifecycle/strategies/S1/gate-report": {"ok": True, "strategy_id": "S1", "agent_may_promote": False},
            "/api/results/explicit": {**good, **override},
        })
        report = _manual_probe(client, baseline_result_id="explicit")
        assert not report["ok"] and not report["submitted"]
        assert all(method == "GET" for method, *_ in client.calls)
    client = StubClient(responses={
        "/api/lifecycle/strategies/S1/gate-report": {"ok": True, "strategy_id": "S1", "agent_may_promote": False},
        "/api/results/explicit": good,
        "/api/robustness/param-jitter/submit": {"result_id": "r1", "status": "running"},
    })
    assert _manual_probe(client, baseline_result_id="explicit")["ok"]
    assert client.calls[-1] == ("POST", "/api/robustness/param-jitter/submit", {"strategy_id": "S1", "result_id": "explicit"})


def test_blocked_workflow_defers_only_its_scheduled_tests_and_new_evidence() -> None:
    report = {
        "ok": True, "strategy_id": "S1", "agent_may_promote": False, "workflow": {"status": "blocked_runtime"},
        "latest_result": {"result_id": "confirmation"},
        "blockers": [{"validation_reruns": {
            "parameter_jitter": "scheduled", "walk_forward": "changed",
            "cost_stress": "exhausted", "regime_split": "held", "timeframe_sweep": "scheduled",
        }}],
    }
    path = "/api/lifecycle/strategies/S1/gate-report"
    cost = "/api/robustness/cost-stress/submit"
    regime = "/api/robustness/regime-split/submit"
    monte = "/api/robustness/monte-carlo/submit"
    stub = StubClient(responses={
        path: report, cost: {"result_id": "cost"}, regime: {"result_id": "regime"}, monte: {"result_id": "monte"},
    })
    managed = _manual_probe(stub, tests=["jitter", "parameter-jitter", "wfa"])
    assert managed["status"] == "workflow_managed" and managed["submitted"] == {}
    assert managed["deferred"] == {"param_jitter": "scheduled", "walk_forward": "changed"}
    assert stub.calls == [("GET", path, None)]

    stub.calls.clear()
    # A manual repair or an independent validation still runs in a mixed request.
    partial = _manual_probe(stub, tests=["cost", "jitter", "walkforward", "regime_split", "montecarlo"])
    assert partial["ok"] and not partial["errors"]
    assert partial["deferred"] == managed["deferred"]
    assert set(partial["submitted"]) == {"cost_stress", "regime_split", "monte_carlo"}
    assert "forven_get_gate_report" in partial["next"]
    assert stub.calls == [
        ("GET", path, None),
        ("POST", cost, {"strategy_id": "S1", "symbol": "BTC/USDT", "timeframe": "1h", "baseline_result_id": "confirmation"}),
        ("POST", regime, {"result_id": "confirmation"}), ("POST", monte, {"result_id": "confirmation"}),
    ]


def test_paper_rechecks_own_pending_validation_only_until_pass_or_operator_hold() -> None:
    path = "/api/lifecycle/strategies/S1/gate-report"
    jitter = "/api/robustness/param-jitter/submit"
    for state in ("queued", "running", "retry", "held", "passed"):
        queue = {"status": state, "strategy_id": "S1", "reason_code": "validation_pending"}
        stub = StubClient(responses={
            path: {
                "ok": True, "strategy_id": "S1", "stage": "paper", "agent_may_promote": False,
                "latest_result": {"result_id": "confirmation"}, "execution": {"paper_revalidation": queue},
                "next_action": {"key": "wait"},
            },
            jitter: {"result_id": "manual"},
        })
        result = _manual_probe(stub)
        if state in {"held", "passed"}:
            assert result["submitted"]["param_jitter"]["result_id"] == "manual"
            assert stub.calls[-1] == ("POST", jitter, {"strategy_id": "S1", "result_id": "confirmation"})
        else:
            assert result["status"] == "workflow_managed" and not result["submitted"]
            assert result["paper_revalidation"] == queue and result["deferred"] == {"param_jitter": state}
            assert "paper" in result["next"] and "forven_get_gate_report" in result["next"]
            assert stub.calls == [("GET", path, None)]


def test_workflow_repair_requests_survive_a_wait_on_a_different_test() -> None:
    for state in ("held", "removed", "exhausted", "unavailable"):
        stub = StubClient(responses={
            "/api/lifecycle/strategies/S1/gate-report": {
                "ok": True, "strategy_id": "S1", "agent_may_promote": False,
                "latest_result": {"result_id": "confirmation"}, "workflow": {"status": "blocked_runtime"},
                "blockers": [{"validation_reruns": {"parameter_jitter": state, "cost_stress": "scheduled"}}],
                "next_action": {"key": "wait"},
            },
            "/api/robustness/param-jitter/submit": {"result_id": "requested"},
        })
        result = _manual_probe(stub)
        assert result["ok"] and result["submitted"]["param_jitter"]["result_id"] == "requested"
        assert not result.get("deferred")
