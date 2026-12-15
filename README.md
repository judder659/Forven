<p align="center">
  <img src="docs/brand/social/forven-x-header.png" alt="Forven: local-first quant research and operations" width="100%">
</p>

<p align="center">
  <strong>A self-hosted workspace where AI agents research crypto trading strategies, and a strict evidence pipeline decides which ones deserve your attention.</strong>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0--or--later-blue.svg" alt="License: AGPL-3.0-or-later"></a>
  <a href="https://github.com/judder659/Forven/actions/workflows/ci.yml"><img src="https://github.com/judder659/Forven/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.11.5%2B-3776ab.svg" alt="Python 3.11.5+">
  <img src="https://img.shields.io/badge/Svelte-5-ff3e00.svg" alt="Svelte 5">
  <a href="https://forven.app"><img src="https://img.shields.io/badge/docs-forven.app-0b7285.svg" alt="Docs"></a>
  <a href="https://discord.gg/vzSQTneq6a"><img src="https://img.shields.io/badge/chat-Discord-5865f2.svg" alt="Discord"></a>
</p>

---

> [!WARNING]
> **Forven 1.0.0 is research software.** Paper mode is the default and the only supported execution mode. It simulates fills. Testnet sends orders to a test exchange. Mainnet can spend real funds, including during probation. Neither a backtest nor a paper result establishes profitability. See the [disclaimer](DISCLAIMER.md).

## What you can do

Start with a built-in strategy and historical BTC prices on your own machine. You can run a manual backtest, read the report and compare results without an AI subscription or an exchange account. There is no Forven account. Connecting a provider sends requests and relevant context to that provider and can incur charges.

- **Research** covers data coverage, Strategy Creator, manual backtests, searchable history and The Forge. Reports show their engine version, costs and missing observations.
- **Trading** separates simulated fills, exchange activity and the combined trade history. Risk shows limits and the kill switch.
- **Automation** includes AI research agents, Brain and Bot Factory. Create a grid, DCA, signal follower or AI bot, replay its saved settings and compare results in Arena.
- **System** includes pipeline activity in Operations, Diagnostics, Integrations and Settings. Use the [agent client](forven/agent/README.md) or [MCP server](docs/mcp-server.md) to inspect the same backend from other tools.

## Quick start from source

**Already used Forven on this machine?** Read the [upgrade guide](docs/UPGRADE.md) before launching. A new checkout can open your existing databases and resume work. The following steps assume a fresh profile.

Use Git, Python 3.11.5 or later, and Node.js 20.19+ on 20.x, 22.12+ on 22.x, or 24+. Check the revision you intend to run. Cloning the default branch alone does not identify a release.

```bash
git clone https://github.com/judder659/Forven.git
cd Forven
```

### Windows

In PowerShell, start the launcher from the repository root. It prepares the environment and checks dependencies.

```powershell
$env:FORVEN_BIND_HOST = '127.0.0.1'
$env:FORVEN_EXECUTION_MODE = 'paper'
$env:START_BOT = '0'
$env:START_DAEMON = '0'
powershell -ExecutionPolicy Bypass -File .\start_all.ps1
```

### macOS and Linux

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
python -m forven.preflight
(cd frontend && npm ci)
FORVEN_BIND_HOST=127.0.0.1 FORVEN_EXECUTION_MODE=paper START_BOT=0 START_DAEMON=0 bash start_all.sh
```

The Bash launcher sources a local `.env` if present. Review it first because it can override the shell values. The [desktop launcher guide](docs/desktop-launcher.md) describes the optional launch controls.

### Run your first backtest

1. Open [the dashboard](http://127.0.0.1:5173). Select **Paper Trading**, skip the AI connection and continue without a market download.
2. Choose **Run a Manual Backtest**, or open [Try an example](http://127.0.0.1:5173/backtest/new?example=1). If the BTC/USDT hourly library is empty, choose **Use bundled BTC history**.
3. Select **Run backtest** once, then **Open full report**. Check the scoring period, trades, costs and any coverage warnings. The offline example cannot be pinned or used to qualify a strategy.
4. Open **Research → Manual Backtest** for a regular run. Find saved reports in **Backtest history**. The [first-run checklist](docs/FIRST_RUN_CHECKLIST.md) covers missing data, interrupted jobs and troubleshooting.

### Optional connections

Use **Agents → Setup → Providers** to connect a model, then **Agent models** to review assignments. For supported command-line logins, use `python -m forven auth login openai` or `python -m forven auth login minimax` and check `python -m forven auth status`. Exchange credentials and the network are under **Settings → Exchange**. Keep both connections optional during the first session.

## How a strategy advances

```mermaid
flowchart LR
    A[Strategy] --> B[Quick Screen]
    B --> C[Gauntlet]
    C --> D[Paper]
    D --> E[Probation]
    E --> F[Graduated live]
    B -->|measured failure| G[Rejected]
    C -->|measured failure| G
    B -->|untestable| H[Archived]
```

This diagram shows the main path. **Operations → Strategies** shows queues, worker activity and reasons for waiting. In **The Forge**, open the strategy to see the measured value, the requirement and the next action. Missing evidence, a busy worker and a full paper pool do not count as merit failures. A strategy archived as `untestable:<code>` needs its testing issue addressed.

Quick Screen checks the backtest and data. The Gauntlet checks robustness, including walk-forward, parameter jitter, Monte Carlo, regime split and cost stress. Paper admission can require operator approval. Paper results build forward evidence. Probation and graduation each have further mandatory checks. Automatic entry and graduation are off by default. See the [user manual](docs/USER_MANUAL.md) for the current rules and the [1.0.0 notes](docs/release-notes/v1.0.0.md) for changes.

## Configuration and safety

| Setting | What to check |
|---|---|
| `FORVEN_HOME` | The profile defaults to `~/.forven`. Preserve it, any external encryption key, custom strategies, market data and result files before upgrading. |
| `FORVEN_EXECUTION_MODE` | Keep `paper`. The unsupported exchange path has additional checks. Mainnet requires explicit authorization including `FORVEN_ALLOW_MAINNET=1`. |
| `FORVEN_BIND_HOST` | Set `127.0.0.1` explicitly for local access. A non-loopback bind requires both server access keys. |
| `FORVEN_API_KEY` and `FORVEN_OPERATOR_KEY` | Configured keys apply even on localhost. Verify the server address at sign-in. Never put these keys in a frontend build, a URL or a chat message. |
| `START_BOT` and `START_DAEMON` | These control the separate Discord bot and daemon processes. The backend can still run scheduled work and recover existing Bot Factory workers. |

Use **Settings → Data → Storage & archives** to check local space and [archive backups and older results](docs/USER_MANUAL.md#store-backups-and-older-results-on-another-drive) on a mounted drive. Live databases stay local.

See [the environment template](.env.example) and [security reporting](SECURITY.md). Keep credentials, private databases and backups out of version control.

## Development

The backend uses FastAPI and SQLite. The frontend uses SvelteKit 2, Svelte 5, Tailwind CSS and Vite. The source dashboard uses port 5173 and the API uses port 8003 by default. `python -m forven --help` lists CLI commands. [Architecture](docs/ARCHITECTURE.md) maps the services and the [repository guide](AGENTS.md) covers code conventions.

Run checks in a separate checkout and disposable profile. Install the test extra and dashboard dependencies first.

```bash
python -m pip install -e '.[test]'
(cd frontend && npm ci)
python -m ruff check forven tests
python -m pytest tests -q
(cd frontend && npm run check && npm test)
```

See the [release guide](docs/RELEASING.md) for browser, clean-install and recovery checks.

## Documentation and community

- **Docs:** [forven.app](https://forven.app), plus the [`docs/`](docs/) folder
- **Discord:** [discord.gg/vzSQTneq6a](https://discord.gg/vzSQTneq6a)
- **Reddit:** [r/Forven](https://www.reddit.com/r/Forven/)
- **X:** [@forvenapp](https://x.com/forvenapp)

## Contributing

Issues, ideas and discussion are very welcome. Forven is **not yet accepting outside code contributions** because a contributor agreement isn't in place. See [`CONTRIBUTING.md`](CONTRIBUTING.md) and the [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md). Please report security issues privately as described in [`SECURITY.md`](SECURITY.md).

## License

Copyright (C) 2026 Judder &lt;judder@forven.app&gt;

Forven is free software under the [GNU Affero General Public License v3.0 or later](LICENSE), distributed without any warranty. If you run a modified version as a network service, you must offer its source to the people using it (AGPL §13). The "Forven" name and logo are not covered by the license: see [`TRADEMARK.md`](TRADEMARK.md) and [`NOTICE`](NOTICE).
