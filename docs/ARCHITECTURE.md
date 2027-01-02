# Forven 1.0.0 architecture

Forven is a local-first application. The dashboard, command-line harness and MCP clients use the same FastAPI control plane. Strategy evidence, operator decisions and trading state persist across restarts. Optional exchanges, providers, data sources, Discord and external MCP servers can communicate outside the machine.

```mermaid
flowchart TD
    Web["SvelteKit dashboard"] -->|typed HTTP| API["FastAPI"]
    Web <-->|WebSocket| API
    Agent["Python and TypeScript clients"] --> API
    MCP["MCP stdio server"] --> API
    API --> Domain["Control plane and domain services"]
    Domain --> DB[("forven.db")]
    Workers["Scheduler, validation, agents and execution"] --> DB
    Workers --> Market["Market data and result files"]
    Workers --> External["Configured external services"]
    Domain --> Lab[("forven_lab.db")]
    Domain --> Memory[("bot-memory.sqlite3")]
    Domain --> Profile["Workspace and protected settings"]
```

## Web application

SvelteKit 2, Svelte 5, Tailwind CSS and Vite live in `frontend/`. Route shells use shared components and stores. The [sidebar](../frontend/src/lib/components/Sidebar.svelte) defines navigation and search shortcuts. The [user manual](USER_MANUAL.md) covers the individual workflows.

| Area | Primary routes |
|---|---|
| Dashboard | `/` |
| Research | `/data`, `/strategy-creator`, `/backtest/new`, `/lab/backtests`, `/lab`, `/lab/strategy/[id]` |
| Trading | `/paper-trades`, `/live-trades`, `/all-trades`, `/risk` and optional `/propr` |
| Automation | `/bot-factory`, `/bot-factory/editor`, `/bot-factory/arena`, `/bot-factory/[id]`, `/agents`, `/agents/toolsets`, `/tasks/[id]`, `/brain`, `/brain/[kind]/[id]` |
| System and settings | `/pipeline`, `/diagnostics`, `/integrations`, `/integrations/mcp`, `/integrations/mcp/[name]`, `/settings` |

Operations opens Processes at `/pipeline?tab=pipeline`. The Strategies view is `/pipeline?tab=strategies`. Legacy `/approval` and `/tasks` links redirect to decisions and task runs in Agents. Strategy reports validate the requested `resultId` against the strategy and restrict `returnTo` to a local destination. A report link does not change the pinned baseline.

- In development, Vite normally serves port 5173 and proxies `/api` and `/health` to the backend on port 8003, including WebSocket upgrades under `/api`.
- For a static build, `FORVEN_PACKAGE_BUILD=1` selects the packaged build. With `FORVEN_FRONTEND_DIR` set, [PackagedFrontend](../forven/frontend_static.py) serves generated pages and recognized dynamic route paths after API registration. Test a direct load and reload of every new deep link.
- [Typed clients](../frontend/src/lib/api/) own HTTP access, authentication and response types. [Browser access](../frontend/src/lib/api/browserAccess.ts) scopes server access credentials to the selected destination and tab. Keep secrets out of client builds, URLs and logs.

## API and runtime

[The application](../forven/api.py) registers middleware, routers and the lifespan handler. [Access checks](../forven/api_security.py) enforce server authentication and operator privileges. Set `FORVEN_BIND_HOST=127.0.0.1` for local use. A non-loopback bind requires both `FORVEN_API_KEY` and `FORVEN_OPERATOR_KEY`. Configured keys also apply locally. Use the same host in the process that binds the socket and the configuration supplied to Forven.

Thin [routers](../forven/routers/) validate requests and delegate to [control-plane services](../forven/control_plane/), [API domains](../forven/api_domains/) or focused modules. [API core](../forven/api_core.py) carries shared startup logic and compatibility code including `ForvenV1CompatMiddleware` for legacy `/api/forven` routes. The [agent harness](../forven/agent/README.md) and [stdio MCP server](mcp-server.md) call these APIs. Tool restrictions do not limit the power of credentials used directly by another REST client.

| Endpoint | Role |
|---|---|
| `/api/health` and compatibility `/health` | Reachability, health and reported issues. A responding backend can still be degraded. |
| `/api/system/status` | Operational state for the dashboard. |
| `/api/ws/live` and compatibility `/ws/live` | Authenticated live updates when keys are configured. After a disconnect, restore current state before acting on cached values. |
| `/api/lifecycle/pipeline/activity` | Stage counts, current validation work, largest waiting group and scheduler sample. |
| `/api/lifecycle/strategies/{id}/gate-report` | Evidence, current requirements, blockers and next actions for a single strategy. |

### Startup and ownership

1. The Windows launcher can prepare the environment and dependencies. On macOS and Linux, prepare them first. The Bash launcher sources a repository `.env` if present. Follow the [first-run checklist](FIRST_RUN_CHECKLIST.md) and run `python -m forven.preflight` in the selected environment.
2. The API checks access configuration, opens the profile, applies schema changes and attempts recovery for interrupted validation and bot replays. It initializes workspace and agent defaults while preserving existing operator documents. A normal restart can recover bots and register enabled MCP servers.
3. Runtime ownership controls which process runs the background loops. Scheduler and job state can outlive an individual API worker. A local count from an unrelated process cannot establish that the scheduler has no work.
4. Startup reconciliation protects new exchange entries. Account, mode, wallet, risk, confirmation and reconciliation checks must still hold when an action executes. An uncertain fill or close stays subject to reconciliation.

`START_BOT=0` and `START_DAEMON=0` control separate Discord and daemon processes. The API can still run workers. `FORVEN_API_CONTROL_PLANE_ONLY=1` suppresses in-process runtime workers and running-bot recovery, but initialization, recovery writes and registration of enabled MCP servers can still occur. Use isolated homes, data, result trees and credentials for tests. Block external connectivity when rehearsing an upgrade.

### Optional research coordinator

[Research coordination](agent-research/phase-4-pilot.md) is isolated behind paper, control-plane and additional feature switches. The operator API reads projections on a SQLite snapshot. An explicit check or separate foreground runner evaluates a bounded set of sources. Shadow replay has a separate clock. A queue grant samples queue pressure alone.

[Admission](../forven/research_missions/mandates.py) ties a decision to its policy revision, authority, worker identity, evidence, grant debit and mission. A failed admission can leave a visible acceptance and hold without a task. Dedicated mission leases recheck authority before effects. The original operator owner remains separate from the initiating mode. A paper follow-up has no model task. [Planning receipts](../forven/research_missions/research_routes.py) are exercised with recording fakes. Legacy scheduling and validation keep their existing owners.

## Strategy evidence and execution

- [Quick Screen](../forven/quick_screen_rule.py) and [policy](../forven/policy.py) evaluate the current candidate against the active requirements. An ordinary backtest is distinct from an offline example, a what-if experiment, a validation run or a held-back result. [Engine provenance](../forven/engine_provenance.py) identifies results needing revalidation.
- [Gauntlet](../forven/gauntlet/) persists workflow steps and job ownership. A running optimization can be waiting for collection. Recovery checks ownership before reclaiming interrupted work. [Throughput](../forven/throughput_policy.py) controls scheduling separately from eligibility.
- [Lifecycle](../forven/strategy_lifecycle.py), [paper admission](../forven/paper_door.py) and the [paper pool](../forven/paper_pool.py) coordinate transitions, approval holds, capacity and cooldowns. Structured gate reasons distinguish a measured failure from missing evidence, pending work and infrastructure issues. An `archived` strategy with `untestable:<code>` has a testability issue. This is separate from a merit rejection.
- The operator path is `quick_screen → gauntlet → paper → probation → live_graduated`. **Probation is stored as a separate record.** On entry the strategy moves to `live_graduated` with a `strategy_probation` row. Active, paused and demoting states still count as probation. Read [probation state](../forven/probation.py) and [rules](../forven/probation_rules.py) before interpreting size or execution eligibility. The strategy stage alone cannot grant full size.

[Pipeline activity](../forven/pipeline_activity.py) reads active candidates, current workflows and the scheduler sample in one SQLite snapshot. Pre-paper counts separate queued, running, collecting, blocked and unassigned work. Unassigned means a missing or terminal workflow. The largest waiting group is by stage, step and status. A stale or unavailable worker sample has an unknown count.

[Explanations](../forven/pipeline_explain.py) expose measured values and thresholds when available, reason codes and actions. The [aggregate cache](../forven/pipeline_explain_cache.py) can serve a prior snapshot during refresh and reports age and freshness. A stale view cannot authorize a transition. The server rechecks the active gates.

## Persistence and recovery boundaries

The profile defaults to `~/.forven` and can be selected with `FORVEN_HOME`. Paths to market data, result files, custom Python source and the encryption key can be outside the profile.

| Store | Responsibility |
|---|---|
| `forven.db` | [Primary SQLite database](../forven/db.py) for strategies, results, trades, workflows, tasks, approvals, settings and runtime state. Connections use WAL and foreign keys. Use write transactions for decisions that depend on the row being changed. |
| `forven_lab.db` | [Separate lab database](../forven/lab_db.py) for lab experiments with its own connection checks and schema changes. The Forge’s strategy and result views also use the primary database. |
| `bot-memory.sqlite3` | [Bot observations](../forven/bot_factory/memory.py) scoped by bot ID. SQLite FTS5 powers ranked recall and read-only operator keyword search. Operator search requires all query words. Recall can match any query word. |
| Brain working notes | [Brain memory](../forven/brain_memory.py) stores its current body and edit history in the primary database. |
| `workspace/` | Agent identity, instructions and local overrides. Nonempty role files can override database instructions. |
| Settings and credentials | Configuration, authentication files, protected database settings and [encryption key handling](../forven/secret_storage.py). Preserve the original key separately. |

A regular first memory read can import materialized notes from a stopped legacy `chroma/bots` snapshot. Keyword search alone cannot create or migrate an index. There is no vector rebuild or ongoing synchronization. See [bot memory migration](BOT_MEMORY.md).

A managed main-database backup omits other stores and external files. Never substitute a raw copy of an active WAL database for a consistent snapshot. See the [upgrade guide](UPGRADE.md) for a full restore, [release checks](RELEASING.md) for isolated verification and [repository conventions](../AGENTS.md) for development.
