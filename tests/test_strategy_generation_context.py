"""Agent instructions must describe a real, runnable path through the public API."""

import asyncio
import json
import re
import runpy
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from forven.agent import ForvenAgentClient, cli
from forven.mcp_server.server import build_server
from forven.sandbox.ast_guard import scan_source
from forven.strategies.lookahead_probe import probe_lookahead
from tests.test_mcp_server import StubClient


def _context(monkeypatch: pytest.MonkeyPatch) -> dict:
    from forven.api_domains import data
    from forven.routers.strategies import get_ai_dropzone_context

    def catalog(remote_skip: bool = False) -> list[dict]:
        assert remote_skip, "the context must not request a remote download"
        return [{"id": "dataset-0-BTC/USDT-1h", "symbol": "BTC/USDT", "timeframe": "1h"}]

    monkeypatch.setattr(data, "get_datasets_stub", catalog)
    return get_ai_dropzone_context()


def test_template_runs_both_signal_paths_on_the_same_closed_bars(
    forven_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _context(monkeypatch)
    template = context["strategy_template"]
    assert "template_error" not in context and "quick_screen" in str(context["workflow"])
    assert "forven-agent enqueue" in template and "forven-agent gate-report" in template
    assert ">= 15 trades" not in str(context["gotchas"])
    example = template.split("## Complete Working Example")[1].split("```python\n")[1].split("\n```")[0]
    assert scan_source(example).ok
    path = tmp_path / "example.py"
    path.write_text(example, encoding="utf-8")
    exports = runpy.run_path(str(path))
    assert exports["TYPE_NAME"] not in context["prebuilt_families"]
    strategy = exports["STRATEGY_CLASS"]("S1")
    assert not {"risk_pct", "risk_per_trade", "stop_loss_pct", "take_profit_pct"}.intersection(strategy.default_params)
    assert strategy.default_params["_timeframe"] == "1h" and strategy.supported_trade_modes == {"long_only"}
    assert set(strategy.compatible_regimes) == {"trending", "volatile", "range_bound"}
    verdict = probe_lookahead(strategy)
    assert verdict.reason is None and verdict.comparisons > 0
    frame = pd.DataFrame({"close": 100 + np.sin(np.arange(220) / 7)})
    entries, exits = strategy.generate_signals(frame)
    assert entries.any() and exits.any()
    for i in range(len(frame)):
        signal = strategy.generate_signal(frame.iloc[:i + 1])
        assert (signal.entry_signal, signal.exit_signal) == (entries.iloc[i], exits.iloc[i])


def test_context_describes_registered_endpoints_and_matches_cli_and_stdio(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from forven.api import app, iter_effective_routes

    context = _context(monkeypatch)
    def route(method: str, path: str) -> tuple[str, str]:
        return method, re.sub(r"{[^}]+}", "{}", path)

    routes = {route(*pair) for pair in iter_effective_routes(app.routes)}
    assert ("GET", "/api/ai-dropzone/context") in routes
    for name, endpoint in context["api_endpoints"].items():
        assert route(endpoint["method"], endpoint["path"]) in routes, name
    assert context["available_datasets"][0]["id"] == "dataset-0-BTC/USDT-1h"
    client = StubClient(responses={"/api/ai-dropzone/context": context})
    monkeypatch.setattr(ForvenAgentClient, "get", client.get)
    assert cli.main(["context"]) == 0
    assert json.loads(capsys.readouterr().out) == context
    server = build_server(client=client)
    for section, key in (("template", "strategy_template"), ("datasets", "available_datasets"), ("endpoints", "api_endpoints")):
        _, reply = asyncio.run(server.call_tool("forven_get_context", {"section": section}))
        assert reply[key] == context[key]


def test_data_catalog_failure_is_distinct_from_no_data(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.api_domains import data
    from forven.api_domains.agent_context import strategy_generation_context

    def unavailable(remote_skip: bool = False) -> list[dict]:
        raise OSError("internal read error")

    monkeypatch.setattr(data, "get_datasets_stub", unavailable)
    context = strategy_generation_context()
    assert context["available_datasets"] == [] and "Diagnostics" in context["datasets_error"]
    assert "internal read error" not in context["datasets_error"]
    server = build_server(client=StubClient(responses={"/api/ai-dropzone/context": context}))
    _, reply = asyncio.run(server.call_tool("forven_get_context", {"section": "datasets"}))
    assert reply["datasets_error"] == context["datasets_error"]
