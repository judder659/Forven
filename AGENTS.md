# Forven - Agent Instructions

## Project Overview

Forven 1.0.0 is a local-first workspace for strategy research, backtesting, evidence review and risk management. Keep paper mode as the supported default.

- **Backend**: Python 3.11.5+ / FastAPI - serves on `http://127.0.0.1:8003`
- **Frontend**: SvelteKit 2 (Svelte 5) + TailwindCSS + Vite - serves on `http://127.0.0.1:5173`
- **Database**: SQLite via `forven/db.py`
- **Backtesting**: Built-in bar-by-bar engine with vectorized signal generation
- **Bot memory** uses SQLite FTS5 in `bot-memory.sqlite3`. Brain working notes and workspace files are separate.
- **Exchange**: CCXT / Hyperliquid integration under `forven/exchange/`

---

## Repository Layout

```text
forven/                    # Python backend package
  api.py                   # FastAPI app, lifespan, router registration
  api_core.py              # Shared startup, compatibility, and legacy helpers
  control_plane/           # Operator-facing control-plane logic
  api_domains/             # API-facing domain modules and compatibility helpers
  routers/                 # FastAPI routers (one file per domain)
    agents.py              #   /api/agents
    analytics.py           #   /api/dashboard/*, /api/stats, scanner analytics
    approvals.py           #   /api/approvals
    auth.py                #   /api/auth/providers/*
    backtesting.py         #   /api/backtesting/*
    bot_factory.py         #   /api/bot-factory/*, replays and memory
    brain.py               #   /api/brain/*
    data.py                #   /api/data/* and dataset routes
    diagnostics.py         #   /api/diagnostics/*
    gauntlet.py            #   Validation workflows and steps
    jobs.py                #   /api/jobs
    legacy.py              #   /api/forven/* compatibility routes
    lifecycle.py           #   /api/lifecycle/*
    mcp.py                 #   /api/mcp/servers
    notifications.py       #   /api/notifications/*
    ops.py                 #   /api/system/*, /api/logs, scheduler, resets
    paper.py               #   /api/paper/*
    quant_factory.py       #   /api/quant-factory
    robustness.py          #   /api/robustness/*
    probation.py           #   /api/probation/*
    status.py              #   /, /api/health, dashboard and status routes
    strategies.py          #   /api/strategies and results routes
    system.py              #   /api/settings/*, brain chat, system helpers
    tasks.py               #   /api/agent-tasks and task audits
    trading.py             #   /api/trades/*
    verdict.py             #   /verdict/*
    webhooks.py            #   /api/webhooks/*
    websockets.py          #   /api/ws/live and /ws/live
  strategies/
    base.py                # BaseStrategy interface - all strategies extend this
    backtest.py            # Backtest engine, run_backtest()
    optimizer.py           # Grid search and optimization helpers
    fitness.py             # Fitness scoring functions
    registry.py            # Strategy discovery and loading
    sentiment.py           # Sentiment-based signal helpers
    builtin/               # Shipped strategies
    custom/                # User-created strategies (gitignored)
  cli.py                   # Click CLI (`python -m forven ...`)
  config.py                # Global configuration loader
  data.py                  # Market data download and ingestion
  db.py                    # SQLite schema and session helpers
  policy.py                # Pipeline stages and gate criteria
  scanner.py               # Market screener / scanner logic
  scheduler.py             # Cron-style task scheduling
  gauntlet/                # Persisted validation workflows and recovery
  bot_factory/             # Worker lifecycle, replay, memory and bot execution checks
  agent/                   # HTTP client and forven-agent CLI
  frontend_static.py       # Packaged pages and approved parameterized deep links

frontend/                  # SvelteKit frontend
  src/
    routes/
      +page.svelte         #   / (dashboard)
      data/                #   /data, acquisition, coverage, series and jobs
      strategy-creator/    #   /strategy-creator
      backtest/new/        #   /backtest/new (manual backtest)
      lab/                 #   /lab (The Forge)
        backtests/         #   /lab/backtests (Backtest history)
        strategy/[id]/     #   /lab/strategy/:id, including ?resultId= and #probation
      paper-trades/        #   /paper-trades
      live-trades/         #   /live-trades
      all-trades/          #   /all-trades
      risk/                #   /risk
      propr/               #   /propr (hidden integration flag only)
      bot-factory/         #   /bot-factory, /editor, /arena and /:id under that route
      agents/              #   /agents, /agents/toolsets, Runs, Schedules and Setup
      brain/               #   /brain and /brain/:kind/:id
      approval/            #   /approval redirects to /agents#decisions
      diagnostics/         #   /diagnostics
      pipeline/            #   /pipeline (Operations)
      integrations/        #   /integrations, /integrations/mcp and server details
      settings/            #   /settings and /settings/profile
      tasks/[id]/          #   /tasks/:id (/tasks redirects to /agents?tab=tasks)
      trading/             #   /trading routes legacy links to a trading desk
    lib/
      api/                 # Typed API client modules
      stores/              # Svelte writable stores
      components/          # Reusable Svelte components

tests/                     # pytest suite
docs/                      # project documentation
templates/workspace/       # agent workspace file templates
```

---

## Key Conventions

### Backend (Python)

- **Import style**: Always use absolute imports - `from forven.module import X`, never relative.
- **Router pattern**: Keep FastAPI endpoints thin and delegate business logic to focused modules.
- **Pipeline stages** follow `quick_screen → gauntlet → paper → probation → live_graduated`, with `rejected` and `archived` outcomes. See `forven/policy.py`, `forven/strategy_lifecycle.py` and `forven/probation.py`. Preserve compatibility aliases such as `research_only`. An archive with `status_reason=untestable:<code>` records a testability problem, separate from merit rejection.
- **Gate decisions** use structured `GateRejection` reason codes. Distinguish a measured failure from missing evidence, pending work, approval holds and infrastructure problems. Keep gates, order confirmation, reconciliation, kill switches, account checks and API-key enforcement intact. Never force an upward transition, infer eligibility from a display label or spend another held-back test to clear a review.
- **Data safety** requires an isolated test profile and separate market data, result and custom strategy paths. Protect SQLite sidecars, encryption keys and each profile’s files. See [upgrade and rollback](docs/UPGRADE.md).
- **Type hints**: All function signatures should have type hints.
- **Linter**: Ruff.
- **Tests**: pytest under `tests/`.
- **Async**: FastAPI endpoints are async where appropriate; heavy compute can be offloaded.

### Frontend (SvelteKit / TypeScript)

- **API calls**: Route backend communication through `frontend/src/lib/api/`.
- **State**: Shared stores live in `frontend/src/lib/stores/`.
- **Styling**: TailwindCSS utility classes.
- **Components**: Reusable UI belongs in `frontend/src/lib/components/`.

---

## Running the Project

Use the [first-run checklist](docs/FIRST_RUN_CHECKLIST.md) for Windows and Unix launchers. Run the following from the repository root in an isolated environment. Install the Python test extra and run `npm ci` inside `frontend` first. Use Node.js 20.19+ on 20.x, 22.12+ on 22.x, or 24+.

```bash
python -m forven.preflight
python -m forven --help
python -m ruff check forven tests
python -m pytest tests -q
(cd frontend && npm run check && npm test)
(cd frontend && npm run test:e2e)
```

For separate development processes, start `python -m uvicorn --app-dir . forven.api:app --host 127.0.0.1 --port 8003 --reload` and run `npm run dev` inside `frontend` in another terminal. `python -m forven` is the CLI. Starting the backend can migrate an existing profile, recover workers and start scheduled tasks. Never use a live profile for tests.

Read the [release guide](docs/RELEASING.md) for isolated wheel, packaged frontend, parity and recovery checks. Keep `pyproject.toml`, `forven/__init__.py`, `frontend/package.json`, its lockfile and release notes aligned.

---

## Important Patterns To Follow

1. **Adding a new backend endpoint**
   - Create or edit a router in `forven/routers/`
   - Add business logic in a focused backend module
   - Register the router in `forven/api.py` if it is new
   - Add a corresponding API wrapper in `frontend/src/lib/api/`

2. **Adding a new strategy**
   - Extend `BaseStrategy` from `forven/strategies/base.py`
   - Place it in `forven/strategies/builtin/` or `forven/strategies/custom/`
   - Register it through `forven/strategies/registry.py`

3. **Adding a frontend route**
   - Create `frontend/src/routes/<name>/`
   - Add `+page.svelte` and optional loader files
   - Add typed API client functions if the route needs new backend data
   - Review the sidebar, assistant navigation, packaged path handling and link checks. Test a direct page load as well as in-app navigation.

---

## Do NOT

- Commit `.env`, `*.db`, auth tokens, or files in `.forven_home/`
- Modify `forven/exchange/` without explicit instruction
- Use relative imports in backend code
- Put business logic directly in router files
- Use raw `fetch()` in Svelte components when a typed API client belongs in `frontend/src/lib/api/`
- Install new Python dependencies without updating `pyproject.toml` and the applicable pins in `packaging/requirements-frozen.txt`. Preserve dependency floors and caps. Keep `orjson` out of the environment.

---

## Driving Forven programmatically (no MCP) — `forven.agent`

The [HTTP harness](forven/agent/README.md), typed TypeScript client and [MCP stdio server](docs/mcp-server.md) use the same REST backend. The Python HTTP client uses only the standard library. Verify connectivity with `health` and operator access with `pipeline`. Use IDs returned by the current installation in place of the examples.

```bash
python -m forven.agent health
python -m forven.agent pipeline
python -m forven.agent context --out .tmp/ctx.json     # datasets, template, param families (large)
python -m forven.agent list --status paper
python -m forven.agent gate-report S02545              # why a strategy is/isn't promotable
python -m forven.agent readiness --symbol BTC/USDT --timeframe 1h --streams funding,oi   # is the data there?
# Register trusted local source and start or reuse its asynchronous validation workflow.
python -m forven.agent enqueue --file /abs/path/strat.py --dataset BTC/USDT-1h
python -m forven.agent wait-paper --strategies S02545,S02604 --timeout 1800
```
The `forven-agent` console script exposes the same commands. A queued response is pending. Retain the strategy and workflow IDs and check `gate-report` for the next action. Read `ok`, `error` and the process exit code before assuming success.

**Python (sidecars/embedding):**
```python
from forven.agent import ForvenAgentClient
fc = ForvenAgentClient()                       # http://127.0.0.1:8003, env-overridable
verdict = fc.enqueue_candidate("/abs/strat.py", "BTC/USDT-1h")   # asynchronous, server-gated
```

**In-app / Tauri / browser (TypeScript):** use `frontend/src/lib/api/agent.ts`
(`ForvenAgent`), which reuses the app's `fetchApi` (auth + base discovery):
```ts
import ForvenAgent from '$lib/api/agent';
const v = await ForvenAgent.enqueueCandidate('/abs/strat.py', 'BTC/USDT-1h');
```

Never pass `force=true` to skip a gate. Set `compatible_regimes = ["trending", "volatile", "range_bound"]` on custom strategies and keep `stop_loss_pct` out of `default_params`. Verify parity between `generate_signals` and the per-bar implementation. Use `FORVEN_API_KEY` and `FORVEN_OPERATOR_KEY` privately on protected installations, including localhost when configured. A non-loopback bind requires both. Never embed access keys in the dashboard bundle.

## Maintaining the in-app agents' guidance

- This repository guide governs development work. The in-app full-stack-engineer is a separate, read-only diagnosis agent; its retired repair path does not restrict an operator-authorized Codex development task.
- `forven/roster.py` defines core identities and ownership; `forven/agents/instructions.py` supplies reviewed default roles and instructions to `forven.bot._build_default_agents()`.
- Shared workspace defaults live in `templates/workspace/`. Each current agent has `agents/<id>/SOUL.md`, `AGENTS.md`, and `ROLE.md` under the configured `FORVEN_HOME/workspace`. Shared `IDENTITY.md` is loaded alongside them.
- A nonempty `ROLE.md` takes precedence over the database instructions in task execution. Update both when asked to revise an existing agent's instructions. Startup refreshes built-in database defaults but deliberately preserves nonempty workspace documents; template edits alone do not update existing agents.
- Review the live roster, including enabled/disabled custom agents, rather than treating old workspace directories as active agents. Back up the affected documents and instruction fields before an authorized bulk revision. Preserve names, models, schedules, enablement, memory, and unrelated operator settings.
- Workspace reads currently choose the longest nonempty copy across canonical and legacy roots. Use the supported document API or `write_workspace`, then verify both roots and the API readback so a stale legacy file cannot shadow the revision.
- Keep effective risk settings and gate thresholds out of static prompts. Refer to current policy and verified results. `request_fix` records operator triage; it does not create an approval or dispatch autonomous code repair. Order execution belongs to the kernel/operator controls, not an LLM trading agent.
- After prompt-loading changes, verify worker, research, Brain-cycle, and direct-chat contexts with isolated tests. Existing in-flight prompts/checkpoints retain their captured text; code changes require a normal process restart to load, while subsequent fresh tasks read updated workspace files.
