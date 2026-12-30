# What can Forven investigate?

[Phase 2 design](phase-2-experiment-review.md) · [Comparison history](phase-3-memory-and-discovery.md) · [Workflow map](operator-capabilities.json) · [Source checker](../../scripts/research_capabilities.py)

A research question can start anywhere in the app. At this stage an operator can commission **one fixed strategy comparison** or **one isolated settings comparison**. A favorable result changes neither an operating profile nor a trading decision. The other rows below show what existing services can do and how a future study could test them.

## Read the map

The [map](operator-capabilities.json) links 21 workflows to 41 Svelte pages, 661 declared HTTP and WebSocket actions across 52 source modules, 62 built-in agent tools and 23 external MCP stdio tools. Shared pages and routers appear under multiple workflows. Counts include redirects, internal endpoints and conditional mounts. Visibility depends on the installed build and profile.

- **Inspect and propose** describes the information an existing tool can expose and a question it might motivate. Only the operator can create a Phase 2 mission. No always-on research grant is implemented here.
- **Test** distinguishes the two supported studies from existing separate tools and proposed fixtures. A fixture is a test design. It requires a disposable profile, isolated strategy, result and market-data directories, and recordings or fakes for any external effects.
- **Apply** identifies the existing decision owner and gaps. The table gives no permissions. Normal validation, budgets, approvals, controls and operator intent still apply.

### Research, data and evidence

| Workflow | Inspect and propose | Test | Apply and remaining limits |
| --- | --- | --- | --- |
| `data` | Data pages, `list_local_datasets`, `get_local_ohlcv` and `record_data_gap` can flag missing coverage. | Fixture with recorded bars, gaps, import preview, readiness and fingerprints. | `fetch_exchange_data` can fetch and store bars under its existing grant. Storage reclamation, trash recovery and collector changes remain operator actions. No mission repairs a gap. |
| `sources` | Ideas and Brain show hypotheses. Granted developer tools discover and inspect sources, attach artifacts and derive a proposed rule. | Recorded, permitted source with its date, version and contrary evidence. Compare the proposed rule with the original claim. | Developer tools can persist hypotheses and artifacts. External claims alone cannot support a measured result or justify a protected test. |
| `creation` | Strategy Creator, the Forge and Deep Dive expose rule specs and source. Brain can propose a draft. | Separate creator previews and guard checks. Use trusted synthetic inputs, matching controls and the original registration path in a copy. | Existing developer, Brain and Deep Dive tools have different registration and editing rights. The assistant requires confirmation for custom file registration. A mission cannot manufacture a registration. |
| `backtests` | Backtest history and `forven_get_results` show samples, costs and comparison windows. | Separate backtest, optimization and optional regime lab services. Pin bars, settings, search bounds and trial counts in a fixture. | Authorized previews and simulations can run through existing tools. Repeating a search does not create new confirmation evidence. No general optimizer mission. |
| `validation` | Operations and strategy detail show gate reports, Gauntlet attempts, robustness and probation evidence. | Existing gate reports and recorded outcomes. Model a missing input, measured failure, pending work and approval hold separately. | Canonical services own gate decisions. `assistant_enqueue_candidate` submits work. Brain's `promote_strategy` requests a permitted non-live change or retirement. Starting, resuming or increasing live probation and graduation require the operator. |
| `missions` | Agents shows the frozen question, attempts and selection evidence. No agent tool commissions a mission. | **Supported strategy study** through the Simulation Agent. Compare the stated BTC/USDT 4h pullback with and without its volume filter. | Operator starts, amends or stops the work. Only a separately authorized eligible local registration can be submitted to the normal validation workflow. No automatic lifecycle transition. |
| `discoveries` | Agents → Discoveries lets the operator preview, save and search verifiable comparisons in the opted-in paper profile. | Reopen the same evidence after disabling every agent. Recheck source access, the original declaration and review, including after restore. | Explicit confirmation saves references for one preview page. Only the operator can inspect them. No trusted publication, model calls, automatic guidance, proposals or setting changes. |
| `reviews` | Agents shows diagnostics, the first critique, citations, replies and private history across requests. The Skeptic sees a bounded packet without the author's identity or verdict. | Offline observation with scripted responses and a separate reservation. The [qualification](phase-2-audit.md) exercises a local model only in a disposable test. | The operator can request a review and ask the original Simulation Agent to read back the cited evidence. Only an independent operator can record a disposition. No reviewer tool, trial, publication or spending authority comes from a reply. |

### Configuration, scheduling and agent work

| Workflow | Inspect and propose | Test | Apply and remaining limits |
| --- | --- | --- | --- |
| `settings` | Settings and profile pages expose configuration. Brain's `get_settings_overview` summarizes settings. Compare the effective value with the saved preference. | **Supported settings study** for Ideas in progress at once. Use two and four slots on the same frozen queues, reverse run order and verify restoration after restart. | Only the disposable worker writes the comparison values. Operator saves changes to the working profile through normal validation. No general settings writer is available to the reviewer. |
| `schedules` | Agents schedules, Operations and `get_ops_overview` show jobs. `list_agent_tasks` shows recent work. | Separate queue fixture with a fixed clock, recorded replies, explicit slot and spend limits. The settings study exercises admissions. | Brain can assign eligible tasks. Editing job schedules, reconciling them and changing system mode remain operator actions. A schedule is a separate authority from a mission. |
| `routing` | Agents setup exposes model options, health, spend, model policy and effective toolsets. | Fixture with fixed replies, quota failures, known costs and no provider traffic. | Operator controls model choices, agent configuration and override resets. No general model experiment or autonomous provider fallback is included. |
| `connections` | Integrations shows server health, grants and provider configuration status. Keep credentials and private responses outside evidence. | Simulated MCP server or recorded non-secret capability list. Use a fake provider for connection checks. | Operators manage provider access and MCP servers and grants. Installed MCP tools depend on live configuration and cannot be inferred from the built-ins. |
| `memory` | Brain, Skills and the assistant expose prior observations, working notes and relevant tools. An agent can suggest a skill update. | Fixture with synthetic notes, contradictory artifacts and separate bot memory. Check scope and provenance. | Existing memory and workspace tools remain role- and context-bound. Skill proposals use approvals. The reviewer gets no notes, arbitrary files, code execution or tools. |
| `decisions` | Agents decisions, task details, notifications and Operations show blocked work and pending requests. | Fixture with duplicate replies, stale versions and a held approval. | The authorized resolver and existing approval policy decide. A review response cannot satisfy a gate or authorize more spending. `/approval` and `/tasks` are compatibility links. |

### Portfolios, trading and operations

| Workflow | Inspect and propose | Test | Apply and remaining limits |
| --- | --- | --- | --- |
| `dashboard` | Dashboard and P&L calendar show fleet, health, coverage and performance. Brain can inspect market regime and recent trades. | Fixture with recorded snapshots and WebSocket events. Include stale marks and missing trades. | A chart or suggestion conveys no power to move a strategy or place an order. Follow the owning workflow. |
| `bots` | Bot Factory, editor, arena and detail expose config, versions, replays and memory. `list_bots` gives a scoped overview. | Existing replay and arena paths in a copy with recorded inputs and external calls replaced. | Operators manage templates, startup, shutdown and live controls. Internal broker calls belong to the local bot process with its own authorization. No mission can launch a bot. |
| `portfolio` | Risk pages and `get_portfolio_status` show exposures. Similar strategies could prompt an overlap or retirement proposal. | Separate portfolio previews, replays, rehearsals and pool sandbox commands. Matched portfolio missions are deferred to Phase 3. | Existing allocation services and operator controls own settings and decisions. No study reweights capital, retires an offsetting strategy or authorizes live netting. |
| `risk` | Risk and Settings show effective limits, account state, controls and positions. Brain and the Risk Manager can inspect permitted portfolio facts. | Fixtures with stale equity, halted work and recorded account checks. Exercise the real guard with a recording fake. | Risk enforcement belongs to the kernel. Operator controls handle halt, reset and rebaseline, including additional desk checks where required. A study cannot weaken a limit. |
| `execution` | Paper, live and all-trades desks, journal and fills support a discrepancy report. `/trading` redirects to a desk. | Existing paper paths in a copy. Use recording fakes for submission, reconciliation, ambiguous responses, wallet transfers and closes. | Operator controls and the execution kernel own orders, reconciliation, balances and transfers. No built-in agent order tool. An external harness may request a gated paper start or reduce probation risk. |
| `propr` | The feature-gated integration has its own status, overview, mirror and scorecard. | Recorded mirror snapshots and a non-sending fake. | Connection setup, mirror changes, close and cancel are integration controls. No dedicated in-app agent tool or mission. |
| `operations` | Diagnostics and Operations show health, running tasks and logs. `request_fix` records triage. | Fixture with simulated worker loss, failed update, stale snapshot and isolated recovery. Keep resets and shutdown out of real profiles. | Operators manage recovery, storage, updates and service controls. The legacy Brain `factory_reset` tool has a catastrophic category and restricted contexts. Triage never dispatches a repair. |

## Verify the boundaries

**Service access.** The [router mounts](../../forven/api.py) and [access checks](../../forven/api_security.py) govern every installation. A declared `require_operator_access` dependency includes normal API access and the configured operator check. Keyless local profiles follow the existing loopback policy. A `see-handler` label in the checker means there is no explicit FastAPI dependency in that declaration. Middleware, WebSocket checks, worker credentials and service-specific checks still apply. Some status and analytics reads use API-level access. Trade mutations and private mission routes require operator access. Development webhooks and the regime lab are conditional mounts.

**Agent access.** The [registry](../../forven/agents/tool_registry.py) holds base grants, role tokens, aliases and context filters. `*` indicates a base wildcard. `None` in a grant is the legacy caller subject. Neither bypasses current task restrictions. Check the installed agent's effective toolset, approval state and operation-specific validators. The [chat tiers](../../forven/agents/tool_definitions.py) further narrow what the operator's assistant can request. The [roster](../../forven/roster.py) keeps `@skeptic` out of ordinary delegation, strategy ownership and approval ownership. A custom worker named `skeptic` remains distinct.

**Two MCP directions.** The [in-app client](../../forven/agents/mcp_client.py) discovers external tools with server-specific grants. The [stdio server](../../forven/mcp_server/server.py) offers its own fixed tools to external callers using the REST backend. A shared tool name never transfers grants between those callers or grants the reviewer access.

**Matched studies.** The [strategy engine](../../forven/research_missions/experiments.py) checks execution inputs, dates, timing and costs against a frozen rule. The [settings worker](../../forven/research_missions/settings_study_worker.py) uses the same `put_settings_section` service as the Settings UI and reads `creation_settings()` in the worker. It measures actual queue admissions with simulated workloads, durations and costs. The separate [review service](../../forven/research_missions/reviews.py) accepts evidence-linked commands only. No profile key, raw transcript or protected observation is needed to check this inventory.

## Maintain the inventory

Run these from a source checkout. The checker reads source files only. Use a disposable test profile for pytest.

```bash
python scripts/research_capabilities.py
python scripts/research_capabilities.py --show settings
python scripts/research_capabilities.py --show reviews
python scripts/research_capabilities.py --signatures
python -m pytest tests/test_research_capability_inventory.py tests/test_research_phase2.py tests/test_skeptic_role.py -q
```

The checker lists the owning pages, representative exports under `frontend/src/lib/api`, service modules under `forven`, representative actions, in-app grants, external tools and the full referenced router surface. Shared routers include other workflows. When an interface changes, inspect that group, check the effective permission and isolation path, and update the map and explanation. Replace only the reviewed signatures after inspecting the diff. The command never edits the inventory.

Each signature contains a count and a shortened digest of sorted source declarations. The checker tracks HTTP method, path, handler, declared dependencies, conditional mounts, built-in tool names, categories, permissions, aliases, chat tiers and role declarations. Tests compare the declarations with the loaded routers and tool lists without starting the backend. A name match cannot prove behavior inside a handler, an operator's effective grants or the quality of a review. Those require the relevant workflow tests.
