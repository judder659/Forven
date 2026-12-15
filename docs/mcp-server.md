# Forven MCP server

An MCP client can use Forven's research tools over stdio. The client starts a small Python process that talks to the same local API as the app. The **AI Clients** tab under **Integrations** shows a connection example for the configured backend.

## Connect a client

1. Start Forven with the launcher. For a backend-only session, use `python -m uvicorn forven.api:app --host 127.0.0.1 --port 8003` from the installed environment.
2. Use the Python interpreter where Forven is installed. Check the backend with `python -m forven.agent health` and operator access with `python -m forven.agent pipeline`.
3. In your client's local MCP configuration, register the command below. Replace `python` with the absolute path to that interpreter if the client uses a different environment.

```json
{
  "mcpServers": {
    "forven": {
      "command": "python",
      "args": ["-m", "forven.mcp_server"],
      "env": {
        "FORVEN_API_URL": "http://127.0.0.1:8003"
      }
    }
  }
}
```

4. Restart the client. Check that the `forven_*` tools appear. Ask for `forven_get_gate_report()` to verify access without changing anything. Running `python -m forven.mcp_server` directly in a terminal waits for protocol messages on stdin.

| Environment variable | Default | Purpose |
|---|---|---|
| `FORVEN_API_URL` | `http://127.0.0.1:8003` | Backend base URL |
| `FORVEN_API_KEY` | Unset | API access via `x-api-key` |
| `FORVEN_OPERATOR_KEY` | Unset | Operator access via `x-operator-key` |
| `FORVEN_MCP_TIMEOUT` | `60` | HTTP timeout in seconds |

The default loopback-only installation accepts keyless requests. Configured keys apply on localhost too. For protected access, supply both keys privately in the MCP process environment. Keep credentials out of prompts, command lines, shared logs and checked-in configuration. A non-loopback bind requires protection.

The research tools send `agent_request: true` when requesting a transition, so the server applies the automated promotion rules. A program holding full operator credentials can also call REST endpoints directly with operator authority. Only share those credentials with trusted clients.

## Research workflow

1. Read `forven_get_context` with the `overview`, `template`, `datasets` and `gotchas` sections. Pick an available dataset.
2. Read `forven_get_quant_skills` and check `forven_get_data_readiness` for the symbol, timeframe and any additional streams. A `needs_data` result includes suggested repairs. If an input is `blocked`, choose an available alternative or wait for enough forward data.
3. Write a strategy in the workspace indicated by the template. Keep held-back data out of research.
4. Pass the absolute file path to `forven_register_strategy_file`. Save the returned strategy ID.
5. Call `forven_run_gauntlet_candidate` once with that ID and the dataset. An `enqueued` response means work is pending. The configured workflow owns the backtest, screen, optimization and validation steps. Check current progress before retrying any interrupted request.
6. Read `forven_get_gate_report(strategy_id)`. Compare measured values to required thresholds in `comparisons`. Inspect `blockers`, `failed_gates`, `data_readiness` and `next_action`. Wait for work or approvals when indicated. Only request a research transition if `agent_may_promote` is true and `target_stage` matches the request. The server checks the gates again.

A capacity wait, incomplete evidence or an `untestable:<code>` archive is distinct from a measured rejection. Respect operator review on a held-back result and never rerun that test to obtain another draw. Live probation admission, resumption, size increases and graduation remain operator decisions or actions of explicitly authorized runtime controls.

## Sessions

Registration, backtests and candidate submission can open a Drop Zone session automatically. Pass a session ID to resume work in that session. On an orderly disconnect the MCP process closes sessions it opened, leaving borrowed sessions alone. The backend idle sweep handles interrupted clients. Open a labeled session explicitly if you want to record an objective.

## Tool reference

### Reads

| Tool | What it returns |
|---|---|
| `forven_get_context` | A section of the Drop Zone context. Choose `overview`, `template`, `datasets`, `params`, `gotchas`, `endpoints` or `all`. |
| `forven_list_sessions` | Recent sessions and strategy counts. |
| `forven_get_session` | Tagged strategies and runs. Defaults to the active session. |
| `forven_list_strategies` | Registered strategies, optionally filtered by status. |
| `forven_get_recent_runs` | Recent backtest runs. |
| `forven_get_result` | Metrics, trades and configuration for a saved result. |
| `forven_get_robustness_result` | Status and scorecard for a submitted validation. |
| `forven_get_gate_report` | Without an ID, stage totals, queues and scheduler activity. With an ID, the next decision and its evidence. |
| `forven_get_paper_readiness` | Current gate report with `paper_ready` and `agent_may_start_paper`. A null `paper_ready` means the current decision is outside paper admission. |
| `forven_get_quant_skills` | Curated observations by regime. |
| `forven_get_data_readiness` | Availability and repair instructions for a strategy ID or a symbol, timeframe and streams. |
| `forven_get_probation` | Live probation overview or one strategy's evidence and triggers. |

### Changes

| Tool | What it does |
|---|---|
| `forven_create_session` | Open a labeled research session. |
| `forven_close_session` | Close a session explicitly. |
| `forven_register_strategy_file` | Register a local Python file. |
| `forven_create_strategy` | Create a strategy using a built-in execution family. |
| `forven_run_gauntlet_candidate` | Queue or reuse the configured workflow for a registered strategy. |
| `forven_run_backtest` | Run a separate backtest. Returns compact metrics by default. |
| `forven_run_optimization` | Run an independent parameter search. |
| `forven_run_robustness` | Submit chosen persisted tests. Defaults to walk-forward, cost stress and parameter jitter. Poll IDs in `submitted`. Check the gate report for `deferred` tests managed by Gauntlet or a paper engine check. |
| `forven_promote_strategy` | Request a gated non-live transition. Keep `force` false. |
| `forven_start_paper_session` | Request paper admission from Gauntlet through the normal gate. |
| `forven_reduce_probation_risk` | Pause new entries or demote to paper. Use the operator controls to resume. |

## Connecting external tools to Forven agents

**Integrations → Agent Tool Servers** is the opposite direction. These servers provide tools to Forven agents. Only enable trusted servers. Enabling a local server runs its command on this computer. Opening its details leaves a disabled server stopped. Testing a disabled server or checking its tools requires confirmation for a one-time connection.

Saved arguments, environment values, header values and private URLs stay on the backend. Leave a replacement blank to keep a saved value. Remove its row to delete it. Argument replacement replaces the full list, with one argument per row. Review the destination before sending existing credentials to a new command or URL.

For programmatic edits, `GET /api/mcp/servers/{name}` returns names, argument count through null placeholders, and the public URL origin. On PUT, omit an unchanged field. Within an environment or header mapping, null preserves a saved value and a missing name removes it. An empty mapping clears it. An empty argument array removes all arguments. Pass the displayed `updated_at` as `expected_updated_at` in a PUT body or DELETE query. A 409 means the settings changed. Reload them and review the changes before retrying.

## Troubleshooting

- **401** — Check which key the error names. Supply the corresponding key to the client and restart it.
- **503 for a missing server key** — Configure the required key on the backend, then restart Forven.
- **Timeout or disconnected client** — Check the current workflow, session and saved results before resubmitting. Increase `FORVEN_MCP_TIMEOUT` for a slow local backtest if necessary.
- **Connection refused** — Check the backend address and port. A desktop client may need the absolute interpreter path.
- **Tool errors** — Inspect `isError`, `ok` and `error`. A valid MCP reply may contain a refused application request. Use the reported next action.
