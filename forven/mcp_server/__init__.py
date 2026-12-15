"""Forven MCP server.

Exposes the AI Drop Zone HTTP API as Model Context Protocol tools so a
Claude Desktop (or any MCP-compatible client) can drive the strategy
generation + backtest loop directly — no copy-paste.

Run with:
    python -m forven.mcp_server

The Forven backend must be running (the stdio server is a thin HTTP client of
the local API). `command` must be the project's venv interpreter, and unless
`forven` is pip-installed, PYTHONPATH must point at the repo root so
`-m forven.mcp_server` resolves regardless of the client's working directory.

Configuration via environment:
    FORVEN_API_URL        default http://127.0.0.1:8003
    FORVEN_API_KEY        sent as x-api-key when configured
    FORVEN_OPERATOR_KEY   sent as x-operator-key when configured
    FORVEN_MCP_TIMEOUT    HTTP timeout in seconds (default 60)

Claude Desktop config snippet (~/Library/Application Support/Claude/
claude_desktop_config.json or %APPDATA%/Claude/claude_desktop_config.json).
Use the absolute venv Python path and set PYTHONPATH to the repo root.
For a protected backend, supply both keys to the MCP process through its
private environment, including on localhost. Check access with
forven_get_gate_report(). A healthy API alone does not confirm access.
The following example assumes the keyless loopback default.

    {
      "mcpServers": {
        "forven": {
          "command": "<repo>/.venv/Scripts/python.exe",
          "args": ["-m", "forven.mcp_server"],
          "env": {
            "PYTHONPATH": "<repo>",
            "FORVEN_API_URL": "http://127.0.0.1:8003"
          }
        }
      }
    }
"""

from forven.mcp_server.server import build_server, main

__all__ = ["build_server", "main"]
