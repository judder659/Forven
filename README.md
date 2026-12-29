<p align="center">
  <a href="https://forven.app/">
    <picture>
      <source media="(max-width: 600px)" srcset="docs/brand/github/forven-mobile.png">
      <img src="docs/brand/github/forven.png" width="100%" alt="Forven — A research lab for crypto strategies.">
    </picture>
  </a>
</p>

<p align="center">
  <a href="#quick-start-from-source"><strong>Get started</strong></a> ·
  <a href="https://forven.app/docs">Docs</a> ·
  <a href="https://github.com/judder659/Forven/releases/tag/v1.2.0">v1.2.0</a> ·
  <a href="https://discord.gg/vzSQTneq6a">Discord</a>
</p>

**Forven** lets you build, backtest and paper trade crypto strategies on your computer. It’s free and open source. The bundled Bitcoin example needs no exchange account, wallet or AI key.

**Paper trading is the only supported mode.** It simulates fills locally. Testnet sends orders to a test exchange. Mainnet puts real funds at risk, even during probation. [Read the disclaimer](DISCLAIMER.md).

## What you can do

What if you bought Bitcoin when its hourly relative strength index (RSI) dropped below 30? Build that rule in **Strategy Creator** or [Python](https://forven.app/docs/strategy-authoring). Select a trade on the chart to see the signal and fill.

![Strategy Creator with an hourly BTC rule on the left and the price chart, RSI and separate test results on the right.](docs/brand/github/strategy-creator.png)

In this simulation, the last trade gained **1.17%**. Across all 47 trades on the later dates, the rule lost **15.1%**. [Trace the signal and check the other trades](https://forven.app/docs/walkthroughs/build-a-strategy).

- **Test an idea.** Compare a [backtest](https://forven.app/docs/backtesting) with buying and holding. Change fees and slippage in the [interactive cost example](https://forven.app/#validation).
- **Check the result.** Use [The Forge](https://forven.app/docs/walkthroughs/run-the-gauntlet) to test other dates, nearby settings and higher costs.
- **Follow new prices.** Watch [paper trades](https://forven.app/docs/paper-trading) and use the [PnL Calendar](https://forven.app/docs/trade-history) to see which trades closed on a given UTC day.
- **Automate research.** Replay a bot in [Bot Factory](https://forven.app/docs/bot-factory) or connect [research agents](https://forven.app/docs/agents) to help investigate an idea.

[**What’s new in v1.2.0**](https://forven.app/changelog/2026-12-28-forven-1-2) · Interrupted agent runs can resume after temporary OpenAI overloads. Trading screens clear resolved blocks and funding checks account for shared positions.

## Quick start from source

**Used Forven here before?** [Read the upgrade guide](https://forven.app/docs/updating) first. A new checkout can reopen your existing databases and resume workers.

For a fresh installation, use Git 2.23+, Python 3.11.5+ and Node.js with npm (20.19+ on 20.x, 22.12+ on 22.x, or 24+). Start in a directory without a `Forven` folder. Choose one block below or use the [install page](https://forven.app/download).

Each block checks out **v1.2.0** and creates a local `main` branch for [in-app updates](https://forven.app/docs/updating#in-app-updates). Git’s initial detached HEAD message is expected.

<a name="windows"></a>
<details>
<summary><strong>Windows · PowerShell</strong></summary>

The launcher prepares the Python environment and dashboard. Run the whole block in one PowerShell window.

```powershell
& {
  git clone --branch v1.2.0 https://github.com/judder659/Forven.git
  if ($LASTEXITCODE) { return }
  Set-Location Forven -ErrorAction Stop
  git switch -c main
  if ($LASTEXITCODE) { return }
  $env:FORVEN_BIND_HOST = '127.0.0.1'
  $env:FORVEN_EXECUTION_MODE = 'paper'
  $env:START_BOT = '0'
  $env:START_DAEMON = '0'
  powershell -ExecutionPolicy Bypass -File .\start_all.ps1
}
```

</details>

<a name="macos-and-linux"></a>
<details>
<summary><strong>macOS and Linux · Bash</strong></summary>

Use Bash with `python3`, `venv` and `curl` available. The launcher reads a local `.env` file if present. Review it first because it can override the shell settings.

```bash
(
  set -e
  git clone --branch v1.2.0 https://github.com/judder659/Forven.git
  cd Forven
  git switch -c main
  python3 -m venv .venv
  source .venv/bin/activate
  python -m pip install --upgrade pip
  python -m pip install -e .
  python -m forven.preflight
  (cd frontend && npm ci)
  export FORVEN_BIND_HOST=127.0.0.1 FORVEN_EXECUTION_MODE=paper
  START_BOT=0 START_DAEMON=0 bash start_all.sh
)
```

</details>

Both commands request local paper trading and skip the separate Discord bot and daemon. The API can still run background jobs. Use the [first-run checklist](docs/FIRST_RUN_CHECKLIST.md) to check the connection. For later starts, use your existing checkout or the [desktop launcher](docs/desktop-launcher.md).

### Run your first backtest

1. Open the dashboard at the address printed by the launcher, usually [127.0.0.1:5173](http://127.0.0.1:5173). Choose **Continue with Paper Trading**, skip AI and continue past the market download.
2. Choose **Run a Manual Backtest**. If you already finished setup, open [Try an example](http://127.0.0.1:5173/backtest/new?example=1). Select **Use bundled BTC history** if offered.
3. Keep the example settings. Select **Run backtest** once, then **Open full report**. Check the dates, trade count and costs. You can reopen the report in **Research → Backtest history**.

<details>
<summary><strong>Read the example report</strong> · Why the second row matters</summary>

The bundled example uses **ADL 20**, a price and volume rule. The first row covers the earlier dates. The second row and the chart show what happened on the later dates.

![ADL 20 report with 38 out-of-sample trades. The cyan strategy line ends below its starting value while the orange buy-and-hold line ends above it.](docs/brand/github/backtest.png)

Over those 38 simulated trades, $10,000 fell to about $9,644. Buying and holding Bitcoin ended near $10,711. Some funding payments are missing from this example, so costs may be incomplete.

[Read the analysis](https://forven.app/blog/2026-05-15-out-of-sample-is-the-only-number) or [follow the illustrated walkthrough](https://forven.app/docs/walkthroughs/first-launch).

</details>

The offline example cannot qualify a strategy for paper trading. Use [your own market history](https://forven.app/docs/walkthroughs/get-data) for a regular test. Simulated returns cannot predict future results.

### Optional connections

Connect a model in **Agents → Setup → Providers** and review **Agent models** before starting a run. Providers can receive workspace context and charge for usage. The [agent client](forven/agent/README.md) and [MCP server](docs/mcp-server.md) use the same local API.

Paper trading needs no exchange credentials. Setup and **Settings → Exchange** explain the [optional Hyperliquid referral](https://forven.app/docs/hyperliquid#optional-referral). Forven earns a share of trading fees if you use it on Mainnet.

## How a strategy advances

1. **Quick Screen** checks the backtest, market data and sample size.
2. **The Gauntlet** tests other dates and market conditions, varies costs and parameters, and runs Monte Carlo simulations.
3. **Paper trading** simulates orders as new prices arrive. Admission can wait for capacity or operator approval.

Open **The Forge** to compare each result with its [required threshold](https://forven.app/docs/gates). **Operations → Strategies** shows queues and workers. A missing input or busy worker can delay a test. **Rejected** means a measured check failed. **Archived** can mean the strategy was untestable.

Probation and graduated live trading have separate checks. Both involve unsupported exchange execution. Automatic probation entry and automatic graduation are off by default.

## Configuration and safety

- **Local access.** Keep `FORVEN_BIND_HOST=127.0.0.1`. A non-loopback bind requires both `FORVEN_API_KEY` and `FORVEN_OPERATOR_KEY`. Configured keys also apply on localhost. Keep them out of frontend builds, URLs and chat.
- **Execution.** Keep `FORVEN_EXECUTION_MODE=paper`. Review [risk controls](https://forven.app/docs/risk-controls), jobs and existing positions before restarting a workspace. `START_BOT=0` and `START_DAEMON=0` do not stop the API from recovering existing workers.
- **Backups.** The profile usually lives in `~/.forven`. Preserve `FORVEN_HOME`, custom strategies, market data, saved reports and the encryption key. [Check storage and backups](https://forven.app/docs/maintenance) before upgrading.

See the [environment template](.env.example), [security policy](SECURITY.md) and [troubleshooting guide](https://forven.app/docs/troubleshooting).

## Development

Forven uses Python, FastAPI and SQLite for the backend and SvelteKit 2, Svelte 5, Tailwind CSS and Vite for the dashboard. The default API port is `8003`. Run `python -m forven --help` to see the CLI commands.

<details>
<summary><strong>Run the development checks</strong></summary>

Use a separate checkout with a disposable profile, isolated data and results directories, and no credentials. Activate a fresh Python environment first.

```bash
python -m pip install -e '.[test]'
(cd frontend && npm ci)
python -m ruff check forven tests
python -m pytest tests -q
(cd frontend && npm run check && npm test)
```

[Architecture](docs/ARCHITECTURE.md) · [Repository guide](AGENTS.md) · [Release checks](docs/RELEASING.md) · [CI runs](https://github.com/judder659/Forven/actions/workflows/ci.yml)

</details>

## Documentation and community

[Walkthroughs](https://forven.app/docs/walkthroughs) · [Repository guides](docs/README.md) · [Research notes](https://forven.app/blog) · [Discord](https://discord.gg/vzSQTneq6a) · [Reddit](https://www.reddit.com/r/Forven/) · [X](https://x.com/forvenapp)

## Contributing

[Bug reports and ideas](https://github.com/judder659/Forven/issues) are welcome. External code contributions are paused pending a contributor agreement. See [Contributing](CONTRIBUTING.md) and the [Code of conduct](CODE_OF_CONDUCT.md). Please [report security issues privately](SECURITY.md#reporting-a-vulnerability).

## License

Copyright © 2026 Judder &lt;judder@forven.app&gt;

Forven is free software under the [GNU Affero General Public License v3.0 or later](LICENSE), distributed without warranty. Under AGPL §13, if people interact with your modified version over a network, you must offer them its corresponding source. The Forven name and logo have separate [trademark terms](TRADEMARK.md). See [NOTICE](NOTICE).
