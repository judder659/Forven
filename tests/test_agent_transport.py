"""Small protocol checks for the same error cases exercised over real MCP stdio."""

import asyncio
import io
import json
import urllib.error
import urllib.request

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from forven import __version__
from forven.agent import cli
from forven.agent.client import ForvenAgentClient, ForvenAPIError
from forven.mcp_server.client import ForvenAccessError, ForvenClient
from forven.mcp_server.server import _SessionTracker, build_server
from tests.test_mcp_server import StubClient


def test_client_versions_are_the_forven_release(capsys: pytest.CaptureFixture[str]) -> None:
    server = build_server(client=StubClient())
    assert server._mcp_server.create_initialization_options().server_version == __version__
    with pytest.raises(SystemExit) as result:
        cli.main(["--version"])
    assert result.value.code == 0
    assert capsys.readouterr().out == f"forven-agent {__version__}\n"


@pytest.mark.parametrize("compact", [False, True])
def test_invalid_dataset_remains_a_failure_in_cli_and_mcp(
    compact: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    payload = {"ok": False, "error": "Choose an available dataset", "reason_code": "missing_data", "retryable": False}
    stub = StubClient(responses={"/api/backtesting/run": payload})
    monkeypatch.setattr(ForvenAgentClient, "post", stub.post)
    args = ["backtest", "--strategy", "S1", "--dataset", "dataset-999"]
    assert cli.main(args + (["--compact"] if compact else [])) == 1
    assert json.loads(capsys.readouterr().out) == payload
    result = asyncio.run(build_server(client=stub).call_tool(
        "forven_run_backtest", {"strategy_id": "S1", "dataset_id": "dataset-999", "compact": compact},
    ))
    text = result[0] if isinstance(result, list) else result[0][0]
    mcp = json.loads(text.text)
    assert {k: mcp[k] for k in payload} == payload
    assert "trade_count" not in mcp


def test_cli_rejects_invalid_parameters_before_registering(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(ForvenAgentClient, "register_file", lambda *a, **kw: pytest.fail("unexpected registration"))
    for value in ("[1,2]", '{"incomplete":'):
        assert cli.main(["enqueue", "--file", "unused.py", "--dataset", "BTC/USDT-1h", "--params", value]) == 1
        assert "JSON object" in json.loads(capsys.readouterr().err)["message"]


def test_cli_transport_errors_stay_machine_readable(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def offline(*args: object, **kwargs: object) -> None:
        raise urllib.error.URLError(ConnectionRefusedError("unavailable"))

    monkeypatch.setattr("urllib.request.urlopen", offline)
    assert cli.main(["gate-report", "S1"]) == 1
    message = json.loads(capsys.readouterr().err)
    assert message["error"] == "URLError" and "FORVEN_API_URL" in message["hint"]


@pytest.mark.parametrize("failure,hint", [
    (httpx.ConnectError, "FORVEN_API_URL"),
    (httpx.ReadTimeout, "existing runs"),
])
def test_mcp_transport_errors_suggest_recovery(failure: type[httpx.RequestError], hint: str) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise failure("unavailable", request=request)

    client = ForvenClient()
    with httpx.Client(transport=httpx.MockTransport(fail), base_url="http://stub") as transport:
        client._client = transport
        with pytest.raises((ConnectionError, TimeoutError), match=hint):
            client.get("/api/health")


def test_mcp_auth_error_survives_without_query_parameters() -> None:
    request = httpx.Request("GET", "http://stub/check?request=private-user-data")
    response = httpx.Response(403, json={"detail": "Access denied"}, request=request)
    with pytest.raises(httpx.HTTPStatusError) as result:
        ForvenClient()._raise_for_status(response)
    assert result.value.response.status_code == 403
    assert "operator permissions" in str(result.value)
    assert "Access denied" in str(result.value)
    assert "private-user-data" not in str(result.value)

@pytest.mark.parametrize("status,detail,key,owner", [
    (401, "Invalid or missing API key", "FORVEN_API_KEY", "client"),
    (401, "Invalid or missing operator key", "FORVEN_OPERATOR_KEY", "client"),
    (503, "API key not configured", "FORVEN_API_KEY", "server"),
    (503, "Operator key not configured", "FORVEN_OPERATOR_KEY", "server"),
])
def test_access_hints_name_the_key_and_stop_early(
    status: int, detail: str, key: str, owner: str,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    body = json.dumps({"detail": detail})

    def denied(req: urllib.request.Request, **kwargs: object) -> None:
        raise urllib.error.HTTPError(req.full_url, status, detail, {}, io.BytesIO(body.encode()))

    monkeypatch.setattr(urllib.request, "urlopen", denied)
    assert cli.main(["pipeline"]) == 1
    error = json.loads(capsys.readouterr().err)
    assert error["status"] == status
    assert key in error["hint"] and owner in error["hint"]
    calls = []

    def reject(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(status, json={"detail": detail})

    client = ForvenClient()
    with httpx.Client(transport=httpx.MockTransport(reject), base_url="http://stub") as transport:
        client._client = transport
        with pytest.raises(ForvenAccessError, match=key) as caught:
            _SessionTracker(client).resolve(None, auto_label="test")
        assert error["hint"] in str(caught.value)
        assert calls == ["/api/ai-dropzone/sessions"]
        calls.clear()
        with pytest.raises(ToolError, match=key):
            asyncio.run(build_server(client=client).call_tool("forven_run_robustness", {"strategy_id": "S1"}))
        assert calls == ["/api/strategies/S1/container"]

    # A server missing a configured key cannot become ready by polling.
    monkeypatch.setattr("time.sleep", lambda *_: pytest.fail("retried after access denied"))
    with pytest.raises(ForvenAPIError) as denied_request:
        ForvenAgentClient().wait_for_paper(["S1"], timeout=5)
    assert denied_request.value.status == status


def test_stdlib_auth_headers_stay_on_original_request(monkeypatch: pytest.MonkeyPatch) -> None:
    def redirect(req: urllib.request.Request, **kwargs: object) -> io.BytesIO:
        assert req.get_header("X-api-key") == "api-placeholder"
        assert req.get_header("X-operator-key") == "operator-placeholder"
        redirected = urllib.request.HTTPRedirectHandler().redirect_request(
            req, None, 302, "Moved", {}, "https://other.invalid/health",
        )
        assert redirected.get_header("X-api-key") is None
        assert redirected.get_header("X-operator-key") is None
        assert redirected.get_header("Accept") == "application/json"
        return io.BytesIO(b'{"ok": true}')

    monkeypatch.setattr(urllib.request, "urlopen", redirect)
    client = ForvenAgentClient(api_key="api-placeholder", operator_key="operator-placeholder")
    assert client.health() == {"ok": True}


def test_mcp_disconnect_closes_only_owned_sessions_on_the_original_transport() -> None:
    calls: list[str] = []

    def api(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/api/ai-dropzone/sessions":
            return httpx.Response(200, json={"id": f"ADZ-{len(calls)}"})
        assert request.url.path.endswith("/close")
        assert 0 < request.extensions["timeout"]["connect"] <= 5
        return httpx.Response(200, json={"ok": True})

    client = ForvenClient()
    server = build_server(client=client)

    async def run() -> None:
        async with server._mcp_server.lifespan(server._mcp_server):
            await server.call_tool("forven_create_session", {})
            await server.call_tool("forven_create_session", {})
            assert len(calls) == 2
        assert calls[2:] == ["/api/ai-dropzone/sessions/ADZ-1/close", "/api/ai-dropzone/sessions/ADZ-2/close"]
        async with server._mcp_server.lifespan(server._mcp_server):
            pass
        assert len(calls) == 4

    with httpx.Client(transport=httpx.MockTransport(api), base_url="http://stub") as transport:
        client._client = transport
        asyncio.run(run())
        assert not transport.is_closed


@pytest.mark.parametrize("args", [[], ["--symbol", "BTC/USDT"], ["--strategy", " "], ["--timeframe", "1h"]])
def test_invalid_readiness_syntax_exits_before_network_access(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], args: list[str],
) -> None:
    monkeypatch.setattr(cli, "ForvenAgentClient", lambda **kw: pytest.fail("invalid syntax must not contact Forven"))
    with pytest.raises(SystemExit) as error:
        cli.main(["readiness", *args])
    assert error.value.code == 2
    streams = capsys.readouterr()
    assert not streams.out
    diagnostic = json.loads(streams.err)
    assert diagnostic["error"] == "UsageError" and "--timeframe" in diagnostic["message"]
    assert "readiness --help" in diagnostic["hint"]
