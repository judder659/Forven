"""Built-in application guide for the in-app assistant.

Single source of truth for what the Forven app can do, page by page, plus
step-by-step walkthroughs for common operator tasks and the domain concepts
behind them. Consumed two ways:

  * ``render_app_map()`` — a compact one-line-per-page map injected into the
    assistant system prompt so the model always knows what exists and where.
  * ``get_app_guide`` tool (tools_assistant.py) — on-demand detail: full page
    entries, how-to walkthroughs, and concept explainers, so walkthrough depth
    never bloats the per-turn prompt.

``is_valid_app_route`` also gates the assistant's ``open_app_page`` navigation
tool: only routes that exist in this map (or match a known parameterized
pattern) may be opened — fail closed on anything else.

Keep this file in sync with the frontend routes (frontend/src/routes/) when
pages are added or renamed.
"""

from __future__ import annotations

import re
from urllib.parse import unquote

from forven.navigation import is_recall_path

# ---------------------------------------------------------------------------
# Pages — every user-facing route, what it's for, and its main actions.
# ---------------------------------------------------------------------------

PAGES: list[dict] = [
    {
        "route": "/",
        "name": "Dashboard",
        "kind": "dashboard",
        "summary": "Start an offline example or review positions, performance, alerts and data health.",
        "actions": [
            "Scan headline KPIs and the equity/exposure strip",
            "Read the alerts feed and data-integrity panel",
            "Watch scheduler jobs and agent activity at a glance",
        ],
    },
    {
        "route": "/data",
        "name": "Data Manager",
        "kind": "data_engine",
        "summary": "Market data health and operations: what is late for live and paper strategies, every stored series, downloads and CSV imports, background jobs, storage and the trash.",
        "actions": [
            "Health: see which series live and paper strategies read are late; refresh one or fix all",
            "Catalog: open a series for its chart, month-by-month coverage, gaps, stored rows and who reads it",
            "Get data: download a market with size and time estimates; Import file: CSV with a preview first",
            "Jobs, Storage, Log: follow or cancel background work, reclaim space (restorable from the trash)",
        ],
    },
    *[
        {"route": f"/data/{slug}", "name": name, "kind": "data_engine", "summary": summary, "actions": [summary]}
        for slug, name, summary in (
            ("setup", "Data setup", "Start from a download preset and review its estimate."),
            ("catalog", "Data catalog", "Search stored series by market, timeframe, stream and venue."),
            ("coverage", "Data coverage", "Review missing series and history before running a test."),
            ("get", "Get data", "Estimate and queue a market data download."),
            ("import", "Import file", "Preview and validate a CSV before importing it."),
            ("jobs", "Data jobs", "Follow downloads and imports or inspect a failed job."),
            ("storage", "Data storage", "Review storage usage and restorable trash."),
            ("log", "Data log", "Review changes and automatic data collection."),
            ("series/{symbol}/{timeframe}", "Series detail", "Inspect one stored series, coverage and gaps."),
        )
    ],
    {
        "route": "/strategy-creator",
        "name": "Strategy Creator",
        "kind": "strategy_creator",
        "summary": "Build a strategy with visual rules or Python and review it before submission.",
        "actions": [
            "Build entry/exit rules visually",
            "Open and edit an existing strategy",
            "Import a strategy export",
            "Save, then 'Send to Forge →' to enter the pipeline",
        ],
    },
    {
        "route": "/backtest/new",
        "name": "Manual Backtest",
        "kind": "backtest",
        "summary": "Run a one-off test with stored data or try the local example without an AI provider.",
        "actions": ["Pick strategy/symbol/timeframe/window and run", "Review the result summary"],
    },
    {
        "route": "/lab",
        "name": "The Forge",
        "kind": "lab",
        "summary": "Browse strategies, stages and gate status from Quick Screen through paper, live probation and graduation.",
        "actions": [
            "Browse/sort strategies by stage, trades, robustness, gate status",
            "Move a strategy to another stage (gated)",
            "Open a strategy's detail page",
        ],
    },
    {
        "route": "/lab/strategy/{id}",
        "name": "Strategy detail",
        "kind": "strategy_detail",
        "summary": "One strategy container: metrics, equity, params, robustness results, gate report, lifecycle actions, export/import, Pine script.",
        "actions": [
            "Review metrics/equity and robustness accordions",
            "Edit params, rename the display name",
            "Run lifecycle actions (stage control)",
            "Export, import, or view TradingView Pine v6",
        ],
    },
    {
        "route": "/lab/backtests",
        "name": "Backtest history",
        "kind": "lab",
        "summary": "Search and sort saved runs, then open the exact report. Offline examples do not count as evidence.",
        "actions": ["Sort and inspect past backtest runs"],
    },
    {
        "route": "/risk",
        "name": "Risk Command",
        "kind": "risk",
        "summary": "Review limits, exposure, halt status, emergency controls and equity baselines.",
        "actions": [
            "Request an emergency halt and verify the resulting positions and orders",
            "Review the halt reason and any outstanding restrictions",
            "Re-baseline equity/HWM to a fresh wallet reading",
            "Review live budget usage and pair correlations",
        ],
    },
    {
        "route": "/paper-trades",
        "name": "Paper Trades",
        "kind": "paper_trading",
        "summary": "Paper trading desk: each paper strategy's chart, open legs, funding and open interest, what needs attention, fills, a decisions journal with refused signals, and full manual position controls (simulated fills only).",
        "actions": [
            "See what needs attention and why a strategy did or didn't trade",
            "View open positions, fills and refused signals per paper strategy",
            "Manually open/close/partial-close/flip a position",
            "Set or edit stop-loss and take-profit",
        ],
    },
    {
        "route": "/live-trades",
        "name": "Live Trades",
        "kind": "live_trading",
        "summary": "Live trading desk: real equity, each live strategy's chart, open legs, funding and open interest, what needs attention, fills with slippage, a decisions journal, and full manual position controls — actions drive REAL exchange orders.",
        "actions": [
            "See what needs attention: refused exits, stale data, failing gates, capacity conflicts",
            "View open positions, fills and refused signals per live strategy",
            "Manually open/close/partial-close/flip a REAL position",
            "Set or edit stop-loss and take-profit",
        ],
    },
    {
        "route": "/all-trades",
        "name": "All Trades",
        "kind": "paper_trading",
        "summary": "Cross-strategy trade blotter; jump into a strategy's session.",
        "actions": ["Browse all trades across strategies"],
    },
    {
        "route": "/pnl-calendar",
        "name": "PnL Calendar",
        "kind": "paper_trading",
        "summary": "Monthly calendar of realized daily net P&L (UTC) with weekly rollups, green/red day counts, mode/asset/strategy filters, and click-to-inspect closed trades.",
        "actions": [
            "Review realized daily P&L across a month (paper, live, or combined)",
            "Click any active day to inspect its closed trades",
        ],
    },
    {
        "route": "/bot-factory",
        "name": "Bot Factory",
        "kind": "bot_factory",
        "summary": "Autonomous LLM trading bots (paper by default; live only behind typed GO LIVE arming). Separate from pipeline strategies.",
        "actions": ["Create a bot (from template or strategy)", "List/start/stop bots", "Kill-all bots"],
    },
    {
        "route": "/bot-factory/arena",
        "name": "Bot Arena",
        "kind": "bot_factory",
        "summary": "Compare bots by replaying a shared market window.",
        "actions": ["Start a replay or inspect earlier comparisons"],
    },
    {
        "route": "/bot-factory/{id}",
        "name": "Bot detail",
        "kind": "bot_factory",
        "summary": "One bot: start/stop/clone, GO LIVE / go-paper, wallet assignment, positions, decisions, versions & diffs, stats.",
        "actions": [
            "Start/stop/clone the bot",
            "Arm GO LIVE (typed confirmation + notional ceiling) or return to paper",
            "Assign a wallet/sub-account",
            "Review decisions, versions, and stats",
        ],
    },
    {
        "route": "/bot-factory/editor",
        "name": "Bot template editor",
        "kind": "bot_factory",
        "summary": "Create, edit, and delete bot templates.",
        "actions": ["Author or edit a bot template"],
    },
    {
        "route": "/agents",
        "name": "Agents",
        "kind": "agents",
        "summary": "The agent roster and its plumbing: tasks, providers & API keys, models, routing & fallbacks, schedules, health, agent terminal.",
        "actions": [
            "Manage the roster and each agent's model",
            "Add provider API keys / OAuth; watch spend and health",
            "Set model routing and fallbacks",
        ],
    },
    {
        "route": "/agents/toolsets",
        "name": "What agents can use",
        "kind": "agents",
        "summary": "Read-only list of each agent's tools by kind of job (building strategies, research, routine work, when you ask).",
        "actions": ["See which tools an agent can call", "Remove saved tool exceptions"],
    },
    {
        "route": "/brain",
        "name": "Brain",
        "kind": "brain",
        "summary": "The autonomous orchestrator: autonomy state, blockers and memory (Overview), decision ledger (Decisions), short-term notes (Working Notes).",
        "actions": ["Review what the Brain saw/decided/spawned", "Edit working notes"],
    },
    {
        "route": "/brain/{kind}/{id}",
        "name": "Brain recall",
        "kind": "brain_recall",
        "summary": "Open the exact decision or task returned by recall. Use its deep link and positive row ID.",
        "actions": [
            "Review a decision at /brain/decisions/{id}",
            "Read a run at /brain/tasks/{id}",
        ],
    },
    {
        "route": "/diagnostics",
        "name": "Diagnostics",
        "kind": "diagnostics",
        "summary": "System self-check snapshot; re-run all checks; view/resume resumable tasks.",
        "actions": ["Re-run self-checks", "Resume interrupted tasks"],
    },
    {
        "route": "/pipeline",
        "name": "Operations",
        "kind": "pipeline",
        "summary": "Strategies shows gate decisions, queue depth and worker activity. Processes and Code Review show background work.",
        "actions": ["Review the next action for a blocked strategy", "Watch background jobs and scheduler state"],
    },
    {
        "route": "/integrations",
        "name": "Integrations",
        "kind": "integrations",
        "summary": "AI Clients (the AI Drop Zone for connecting external agents over MCP) and Agent Tool Servers tabs.",
        "actions": ["Connect an external AI client via the Drop Zone", "Jump to Agent Tool Servers"],
    },
    {
        "route": "/integrations/mcp",
        "name": "Agent Tool Servers",
        "kind": "integrations",
        "summary": "Register/configure/test/remove outbound MCP tool servers and manage per-agent grants.",
        "actions": ["Register or test an MCP server", "Grant servers to agents"],
    },
    {
        "route": "/integrations/mcp/{name}",
        "name": "Tool server detail",
        "kind": "integrations",
        "summary": "Inspect a configured MCP server, its tools, and access.",
        "actions": ["Review tool server details"],
    },
    {
        "route": "/settings",
        "name": "Settings",
        "kind": "settings",
        "summary": "Review automation, risk, exchange, strategy pipeline, backtesting, data, AI, notifications and system settings.",
        "actions": [
            "Review Strategy pipeline presets (Relaxed, Default, Strict and Custom) and their effective thresholds",
            "Review backtest defaults and evaluation windows in Backtesting",
            "Configure Hyperliquid credentials",
            "Choose which events pop up, which go to Discord, and which sidebar badges show (Notifications)",
            "Danger zone: factory reset",
        ],
    },
    {
        "route": "/tasks",
        "name": "Task queue",
        "kind": "tasks",
        "summary": "Redirects to the Tasks tab in Agents.",
        "actions": ["Review, assign, or dismiss agent tasks"],
    },
    {
        "route": "/tasks/{id}",
        "name": "Task detail",
        "kind": "tasks",
        "summary": "One agent task: audit trail, transcript, cost/tokens/provider-model.",
        "actions": ["Read the task transcript and audit trail"],
    },
]


# ---------------------------------------------------------------------------
# How-to walkthroughs — step-by-step guides for common operator goals.
# ---------------------------------------------------------------------------

HOWTOS: dict[str, dict] = {
    "create-strategy": {
        "title": "Create a new strategy",
        "steps": [
            "Fastest: tell me the idea right here — I can create it (assistant_create_strategy) and backtest it immediately.",
            "Visual: Strategy Creator (/strategy-creator) → build entry/exit rules → Save → 'Send to Forge →'.",
            "Idea-first: The Forge (/lab) → 'Submit idea' → describe it or paste a URL; the strategy-developer writes it up and builds strategies from it.",
            "All paths land the strategy in the quick_screen stage of The Forge (/lab).",
        ],
        "routes": ["/strategy-creator", "/lab"],
    },
    "run-backtest": {
        "title": "Backtest a strategy",
        "steps": [
            "First run without data? Open /backtest/new?example=1 for an offline example. It cannot qualify a strategy for trading.",
            "Open Manual Backtest (/backtest/new) to test stored candles. No AI provider is required.",
            "From a strategy's detail page (/lab/strategy/{id}) you can run and review results in place.",
            "Search Backtest history (/lab/backtests) to reopen a saved report.",
        ],
        "routes": ["/backtest/new", "/lab/backtests"],
    },
    "advance-to-gauntlet": {
        "title": "Get a strategy into the gauntlet (automated evaluation)",
        "steps": [
            "Open the strategy in The Forge. Check its market, timeframe, data coverage and current Quick Screen requirements.",
            "With actions enabled, ask me to queue the registered candidate. The scheduler reuses existing work and checks the active gates.",
            "Track its next action in Operations → Strategies (/pipeline). Wait for queued work, backfills and required approvals.",
            "After Quick Screen, Gauntlet runs the configured optimization and validation steps. Check the measured results before requesting any transition.",
        ],
        "routes": ["/lab", "/pipeline"],
    },
    "promote-to-paper": {
        "title": "Promote a strategy to paper trading",
        "steps": [
            "Check the current paper gate, including required Gauntlet results and available pool capacity. A full pool can mean a wait after validation.",
            "Check what's blocking: ask me for the gate report, or open the strategy detail page's gate/robustness sections.",
            "Review the effective preset and thresholds under Settings → Strategy pipeline (/settings#lab).",
            "For an eligible strategy, review the stage change in The Forge or confirm the proposal in chat. Check the new stage after submission.",
        ],
        "routes": ["/lab", "/settings"],
    },
    "go-live": {
        "title": "Take a strategy live",
        "steps": [
            "Review the paper record and each live probation entry check on the strategy page.",
            "Probation trades real capital at reduced size. Review the target size, network and wallet before any operator decision.",
            "Manual entry uses the PROBATION confirmation on the strategy page. Graduation to full size is a separate decision with GO LIVE confirmation or explicitly authorized automation.",
            "Check the assigned wallet, live authorization and notional ceiling. Settings → Exchange shows the network and account configuration.",
            "Live opens are further gated by the portfolio budget: risk caps, asset/group exposure limits, and correlation-weighted exposure (see /risk).",
        ],
        "routes": ["/lab", "/risk", "/settings"],
    },
    "manage-risk": {
        "title": "Manage live risk / stop everything",
        "steps": [
            "Risk Command (/risk) is the emergency page.",
            "Emergency halt requests a trading stop and position closures. Verify remaining positions and orders before assuming the account is flat.",
            "Review the active drawdown, daily-loss and per-trade limits in Settings → Live trading & risk. Resolve the incident before considering a reset.",
            "Check wallet freshness and the high-water mark. Never change a baseline to clear a risk limit.",
            "Ask me for portfolio status any time — I read live equity, drawdown, and open positions.",
        ],
        "routes": ["/risk"],
    },
    "manual-trade-controls": {
        "title": "Manually control a position (paper or live)",
        "steps": [
            "Open Paper Trades (/paper-trades) for paper sessions, or Live Trades (/live-trades) for deployed strategies.",
            "Pick the strategy in the left rail. Its position card has Close, Close 50%/25%, Flip, Pause auto, and the stop and target fields.",
            "The order ticket opens a manual position sized by risk to a stop. Live Trades drives REAL exchange orders — treat it accordingly.",
        ],
        "routes": ["/paper-trades", "/live-trades"],
    },
    "fix-blocked-strategy": {
        "title": "Fix a paper or live strategy whose new entries are blocked",
        "steps": [
            "A paper or live strategy only trades the exact settings it was validated with. Editing its parameters or execution settings blocks new entries until the change is accepted or undone.",
            "Open the strategy's Why tab on Live/Paper Trades, or its Forge page (/lab/strategy/<id>): the Execution check lists what changed since validation.",
            "Live: run a backtest of the current settings, then 'Accept a backtest as the live baseline' (a recorded operator acceptance; research gates are not re-run). Or 'Restore validated settings'.",
            "Paper: 'Restore validated settings', or move it back to Gauntlet (stage control on its Forge page): the pipeline re-runs the gauntlet on the current settings and promotes it back to paper if it passes. A Forge backtest alone does not verify paper, and there is no operator shortcut.",
            "Moving a live strategy to paper and back does not clear it: going live again is refused while another live strategy trades the same coin and side.",
        ],
        "routes": ["/live-trades", "/paper-trades", "/lab"],
    },
    "add-data": {
        "title": "Add or fix market data",
        "steps": [
            "Data Manager (/data) → Get data: pick a market, timeframes and history; it shows the size and time before anything starts.",
            "Import file: drop a CSV, check the columns, time zone and timeframe, then import.",
            "A series page (/data/series/<symbol>/<timeframe>) refreshes it, repairs gaps or extends its history.",
            "Coverage is also self-healing: backtests demand-backfill what they need, and the collector keeps every series current, most overdue first.",
        ],
        "routes": ["/data"],
    },
    "bot-factory": {
        "title": "Run an autonomous trading bot",
        "steps": [
            "Bot Factory (/bot-factory): create a bot from a template (or from an existing strategy).",
            "Bots run on PAPER by default.",
            "To go live: bot detail → GO LIVE — typed confirmation, a notional ceiling, and a wallet/sub-account assignment are required.",
            "Watch its decisions, versions & diffs, and stats on the bot detail page. Kill-all is on the Bot Factory page.",
        ],
        "routes": ["/bot-factory", "/bot-factory/editor"],
    },
    "approvals": {
        "title": "Answer agent requests (human gates)",
        "steps": [
            "Requests only you can answer (demote a live strategy, update a skill) wait under \"Waiting for your decision\" on the Agents page (/agents), with Approve/Deny buttons and details.",
            "What runs by itself and what waits for you is set in Settings → Automation (/settings#automation).",
        ],
        "routes": ["/agents", "/settings"],
    },
    "agents-and-models": {
        "title": "Configure agents, models, and API keys",
        "steps": [
            "Agent Hub (/agents): the roster tab lists every agent; set each one's provider/model.",
            "Providers & Keys tab: add API keys or OAuth for providers; watch spend and health.",
            "Routing & Fallbacks tab sets the global model policy.",
            "Each agent's tools are listed at /agents/toolsets (read-only; safety rules decide them).",
            "My own model is whatever the 'brain' agent is set to — change it there.",
        ],
        "routes": ["/agents", "/agents/toolsets"],
    },
    "connect-external-ai": {
        "title": "Connect an external AI client (MCP)",
        "steps": [
            "Integrations (/integrations) → AI Clients: the AI Drop Zone lets an external agent (e.g. Claude) connect over MCP to design, backtest, validate, and promote strategies through the real gates.",
            "Sessions self-manage: one opens on the client's first write and closes on disconnect.",
            "Agent Tool Servers (/integrations/mcp) is the outbound side: register MCP servers that YOUR internal agents may call, and grant them per agent.",
        ],
        "routes": ["/integrations", "/integrations/mcp"],
    },
    "configure-settings": {
        "title": "Find your way around Settings",
        "steps": [
            "Settings (/settings) has areas: Overview, Automation, Live trading & risk, Exchange, Strategy pipeline, Backtesting, Data, AI & agents, Notifications, System, Danger zone.",
            "Automation: what runs on its own and what waits for you (system mode, promotions, probation). Strategy pipeline shows the active preset and configurable gate thresholds.",
            "Live trading & risk: risk limits, each showing the value the engine enforces. Exchange: Hyperliquid credentials and wallets.",
            "AI & agents > What the assistant knows about you: name, timezone, how you trade, and rules the assistant must follow.",
            "Notifications: for every kind of event, whether it pops up in the app and whether it goes to Discord; which sidebar badges show; Discord credentials; and a test button.",
            "'Show only what I changed' lists every setting that differs from its default. Danger zone: factory reset.",
        ],
        "routes": ["/settings"],
    },
    "ideas": {
        "title": "Turn an idea into strategies",
        "steps": [
            "The Forge (/lab) → 'Submit idea': describe the idea, fill in any fields you know, or paste a URL.",
            "The strategy-developer writes it up (what it exploits, why, and what would prove it wrong) and builds strategies from it.",
            "Those strategies enter quick_screen; each strategy's page shows the idea it tests.",
            "Separately, the strategy-creation job writes and builds new ideas on its own within the daily budget (Settings → AI & agents).",
        ],
        "routes": ["/lab"],
    },
    "notifications": {
        "title": "Set up notifications",
        "steps": [
            "Settings › Notifications: one row per kind of event (live and paper trades, approvals, risk, jobs, system, agents) with a Pop-up switch and a Discord switch, plus a switch per sidebar badge and a test button.",
            "Paper-trade and AI-client pop-ups are off by default; kill switch / loss halts and live order failures always pop up.",
            "Any pop-up has a Mute button (turns that kind off) and a Pause control (15 min to 24 h; safety alerts still show).",
            "Sidebar badges are real counts (pending approvals, open live positions, late data, running bots); Diagnostics counts issues raised since you last opened it.",
            "Routines each pick their own Discord channel.",
        ],
        "routes": ["/settings"],
    },
    "diagnose": {
        "title": "Diagnose a problem",
        "steps": [
            "Diagnostics (/diagnostics): run the self-check snapshot; resume interrupted tasks.",
            "Open Operations → Strategies (/pipeline) for queue depth, blocked steps and worker freshness. Processes shows scheduler jobs.",
            "Dashboard alerts feed and Data Integrity panel surface active issues.",
            "Ask me for an ops overview — I read system mode, kill-switch, scheduler, approvals, and recent alerts in one shot.",
        ],
        "routes": ["/diagnostics", "/pipeline", "/"],
    },
    "export-import": {
        "title": "Export, import, or share a strategy",
        "steps": [
            "Strategy detail (/lab/strategy/{id}) → Export produces a shareable bundle.",
            "Import accepts a bundle on the same page (or via Strategy Creator). Imports are sandbox-guarded — spec/params only by default.",
            "The Pine v6 view renders the strategy for TradingView.",
        ],
        "routes": ["/lab"],
    },
    "why-blocked": {
        "title": "Why isn't my strategy advancing?",
        "steps": [
            "Ask me for its gate report — it lists exactly which gates pass/fail toward the next stage.",
            "Common causes: too few trades, failed walk-forward/robustness, missing data coverage for its symbol/timeframe, or an errored validation that needs a re-run.",
            "The strategy detail page shows gauntlet status and robustness results per test.",
            "Follow the next action. Repair missing data before retrying, wait for queued work and never tune on a held-back failure. Keep untestable archives separate from merit rejections.",
        ],
        "routes": ["/lab", "/pipeline", "/data/coverage"],
    },
}


# ---------------------------------------------------------------------------
# Concepts — the domain vocabulary behind the app.
# ---------------------------------------------------------------------------

CONCEPTS: dict[str, dict] = {
    "lifecycle": {
        "title": "Strategy lifecycle stages",
        "body": (
            "Quick Screen → Gauntlet → paper → live probation → graduated live. Paper is simulated. "
            "Live probation uses real capital at reduced size and requires separate authorization. "
            "The stored live_graduated stage includes probation. Read the current gate report to "
            "distinguish them. A strategy archived as untestable lacks a fair test."
        ),
    },
    "gauntlet": {
        "title": "The gauntlet",
        "body": (
            "The automated evaluation a strategy must survive before paper: backtest → optimization → "
            "robustness suite (walk-forward, Monte Carlo, parameter jitter, cost stress, regime split) → "
            "verdict. Results are PERSISTED artifacts — the paper gate reads the stored robustness "
            "verdict, not a fresh opinion. Scope note: Monte Carlo bootstraps the realized trades, so it "
            "tests path/sequencing stability and tail risk — NOT whether the edge is real; that is "
            "walk-forward's and regime-split's job."
        ),
    },
    "gates": {
        "title": "Promotion gates & presets",
        "body": (
            "Read the gate report for actual measurements and the threshold applied to each. "
            "Settings → Strategy pipeline shows Relaxed, Default, Strict or Custom. Missing "
            "evidence, capacity waits, approvals and measured rejections have different next actions."
        ),
    },
    "kill-switch": {
        "title": "Kill-switch & hard risk rules",
        "body": (
            "Read the active drawdown, daily-loss and per-trade limits from the current risk "
            "profile. Risk Command (/risk) shows active halts and position exposure. Verify "
            "wallet freshness and reconcile orders after any emergency action."
        ),
    },
    "regime": {
        "title": "Market regime",
        "body": (
            "Forven classifies the market regime per asset and can gate strategy activity on it "
            "(strict regime gating + minimum confidence are settings). The current regime shows on the "
            "dashboard and is available to me on demand."
        ),
    },
    "brain": {
        "title": "The Brain",
        "body": (
            "The autonomous orchestrator: it observes system state on a cycle, makes decisions "
            "(logged to a ledger you can audit at /brain), and spawns agent tasks. The in-app chat "
            "assistant (me) runs under the same identity but only acts when you ask."
        ),
    },
    "idea": {
        "title": "Ideas",
        "body": (
            "An idea is the written reason behind a strategy: the market behaviour it exploits, why "
            "that edge exists, and the result that would prove it wrong. Agents write one before "
            "building strategies; each strategy's page shows its idea."
        ),
    },
    "wallets": {
        "title": "Wallets & capital isolation",
        "body": (
            "Named Hyperliquid wallets/sub-accounts isolate capital: pipeline strategies and Bot "
            "Factory bots trade from their assigned wallets, never the master. Live equity is "
            "computed books-only from those wallets."
        ),
    },
    "paper-parity": {
        "title": "Paper ↔ backtest parity",
        "body": (
            "Compare simulated paper trades against the validated backtest configuration. "
            "Check fees, slippage, funding and execution settings. Real fills can differ from "
            "both simulations. Verify orders and fills before reporting live exposure."
        ),
    },
    "bots-vs-strategies": {
        "title": "Bots vs pipeline strategies",
        "body": (
            "Pipeline strategies are rule-based and graduate through gates in The Forge. Bot Factory "
            "bots are autonomous LLM traders that reason per decision — separate lifecycle, separate "
            "wallets, paper by default, typed GO LIVE arming for live."
        ),
    },
}


# ---------------------------------------------------------------------------
# Rendering / lookup / route validation
# ---------------------------------------------------------------------------

_PARAM_ROUTE_PATTERNS: tuple[re.Pattern, ...] = (
    re.compile(r"^/lab/strategy/[^/?#]+$"),
    re.compile(r"^/data/series/[^/?#]+/[^/?#]+$"),
    re.compile(r"^/bot-factory/[^/?#]+$"),
    re.compile(r"^/tasks/[^/?#]+$"),
    re.compile(r"^/integrations/mcp/[^/?#]+$"),
)

_STATIC_ROUTES: frozenset[str] = frozenset(
    p["route"] for p in PAGES if "{" not in p["route"]
) | {"/approval", "/settings/profile", "/trading"}  # legacy redirects

_QUERY_RE = re.compile(r"^[\w.=&%-]*$")


def is_valid_app_route(route: str) -> bool:
    """True only for in-app routes we know exist. Fail closed on anything else."""
    raw = str(route or "").strip()
    if not raw.startswith("/") or "://" in raw or raw.startswith("//"):
        return False
    route_path, _, section = raw.partition("#")
    path, _, query = route_path.partition("?")
    if query and not _QUERY_RE.fullmatch(query):
        return False
    path = path.rstrip("/") or "/"
    if section and (path != "/settings" or not re.fullmatch(r"[a-z]+(?:/[\w.-]+)?", section)):
        return False
    if path in _STATIC_ROUTES or is_recall_path(path):
        return True
    if not any(rx.fullmatch(path) for rx in _PARAM_ROUTE_PATTERNS):
        return False
    for raw_segment in path[1:].split("/"):
        segment = unquote(raw_segment)
        if not segment.strip() or segment.strip() in {".", ".."}:
            return False
        if any(char in segment for char in "/\\?#%{}") or not segment.isprintable():
            return False
    return True


def render_app_map() -> str:
    """Compact one-line-per-page map for the system prompt."""
    lines = ["# APP MAP (pages you can guide the user to / open with open_app_page)"]
    for p in PAGES:
        lines.append(f"- {p['name']} ({p['route']}): {p['summary']}")
    lines.append(
        "\nFor step-by-step walkthroughs, concepts, or full page detail, call get_app_guide "
        "(topics include: " + ", ".join(sorted(HOWTOS)) + ")."
    )
    return "\n".join(lines)


def _render_page(p: dict) -> str:
    out = [f"## {p['name']} ({p['route']})", p["summary"], "", "What you can do here:"]
    out += [f"- {a}" for a in p.get("actions", [])]
    return "\n".join(out)


def _render_howto(slug: str, h: dict) -> str:
    out = [f"## How to: {h['title']}"]
    out += [f"{i}. {s}" for i, s in enumerate(h["steps"], 1)]
    if h.get("routes"):
        out.append("\nRelevant pages: " + ", ".join(h["routes"]))
    return "\n".join(out)


def _render_concept(slug: str, c: dict) -> str:
    return f"## {c['title']}\n{c['body']}"


def render_guide_index() -> str:
    lines = ["# FORVEN APP GUIDE — INDEX", "", "## Pages"]
    lines += [f"- {p['route']} — {p['name']}: {p['summary']}" for p in PAGES]
    lines += ["", "## How-to walkthroughs (pass the slug as `topic`)"]
    lines += [f"- {slug}: {h['title']}" for slug, h in HOWTOS.items()]
    lines += ["", "## Concepts (pass the slug as `topic`)"]
    lines += [f"- {slug}: {c['title']}" for slug, c in CONCEPTS.items()]
    return "\n".join(lines)


def lookup_guide(topic: str) -> str:
    """Best-effort match of ``topic`` against howtos, concepts, and pages."""
    q = str(topic or "").strip().lower()
    if not q:
        return render_guide_index()

    if is_recall_path(q):
        q = "/brain/{kind}/{id}"
    if q in HOWTOS:
        return _render_howto(q, HOWTOS[q])
    if q in CONCEPTS:
        return _render_concept(q, CONCEPTS[q])

    # Route or page-name match.
    for p in PAGES:
        if q == p["route"].lower() or q == p["name"].lower() or q == p["kind"]:
            return _render_page(p)

    # Substring fallback across everything; collect up to 3 hits.
    hits: list[str] = []
    for slug, h in HOWTOS.items():
        if q in slug or q in h["title"].lower() or any(q in s.lower() for s in h["steps"]):
            hits.append(_render_howto(slug, h))
    for slug, c in CONCEPTS.items():
        if q in slug or q in c["title"].lower() or q in c["body"].lower():
            hits.append(_render_concept(slug, c))
    for p in PAGES:
        if q in p["name"].lower() or q in p["summary"].lower() or q in p["route"].lower():
            hits.append(_render_page(p))
    if hits:
        return "\n\n---\n\n".join(hits[:3])

    return "No guide entry matched " + repr(topic) + ".\n\n" + render_guide_index()
