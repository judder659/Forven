# First run with Forven

Use this checklist for a fresh [Forven v1.2.0](https://github.com/judder659/Forven/releases/tag/v1.2.0) installation. The [illustrated walkthrough](https://forven.app/docs/walkthroughs/first-launch) shows each screen. Installing dependencies requires an internet connection. The bundled backtest runs without a model, exchange credentials or a market download.

**Used Forven here before?** A second checkout can open the same `FORVEN_HOME`, migrate databases and resume workers. [Review the upgrade steps](https://forven.app/docs/updating) before launching. For a separate test, isolate the profile, market data and results, use different ports and leave credentials unset.

## 1. Prepare the source installation

- [ ] Install Git 2.23 or later, Python 3.11.5 or later and Node.js with npm (20.19+ on 20.x, 22.12+ on 22.x, or 24+).
- [ ] For a new clone, start in a directory that has no `Forven` folder. Use only the block for your operating system. If you already ran the [README setup](../README.md#quick-start-from-source), skip to [the connection check](#2-check-the-connection).
- [ ] Verify the release tag before continuing. The commands create a local `main` branch at that tag so the [updater](https://forven.app/docs/updating#in-app-updates) can work. An initial detached HEAD message is expected.

### Windows PowerShell

Run the complete block in one window. The launcher sets up the virtual environment, checks dependencies and starts the services.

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

For later starts, use the existing checkout. In a fresh PowerShell window, set the same environment variables before running the launcher.

### macOS and Linux

Use Bash and make sure `python3` can create virtual environments. The launcher uses `curl` and reads a repository `.env` file if present. Check it first because it can override the shell settings.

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

For later starts, return to the checkout, activate `.venv` and use the same environment settings and launcher. If preflight reports `orjson` or incompatible dependencies, recreate the virtual environment and leave the profile intact.

Both launchers request paper trading on loopback. `START_BOT=0` skips the separate Discord bot and `START_DAEMON=0` skips the separate daemon. The API can still run scheduled tasks, monitor bots and recover work.

## 2. Check the connection

- [ ] Open [the dashboard](http://127.0.0.1:5173) for a source install. In a packaged install use the address shown by the launcher.
- [ ] Check [API health](http://127.0.0.1:8003/api/health). A response means the API is reachable. If `status` is `degraded`, inspect `issues` and **System → Diagnostics** before relying on background work.
- [ ] If **Sign in to Forven** appears, verify the destination first. Enter the server access keys requested for this tab. Never enter an exchange private key or model provider key here.
- [ ] Verify the dashboard is in paper mode. A configured testnet connection does not turn a simulated fill into an exchange order.

## 3. Run the offline example

1. Choose **Get started**, select **Start with Paper Trading**, then choose **Continue with Paper Trading**. On the AI step select **Skip for now**. On **Market Data**, choose **Continue** without downloading anything.
2. Choose **Run a Manual Backtest**. If setup is already closed, search the navigation for **Try an example** or open [the example](http://127.0.0.1:5173/backtest/new?example=1).
3. Check the built-in strategy, BTC/USDT, one-hour candles and dates shown. If offered, select **Use bundled BTC history**. This installs local candles only when that market and interval are empty. If existing history is unreadable or too short, use **Check data** to inspect it. Preserve any existing files.
4. Review the initial capital, fees and slippage. Select **Run backtest** once. If the request times out, check **Operations → Processes** and **Backtest history** before submitting again.
5. Select **Open full report**. Look for **Offline example**. Compare the input dates with the scored dates and check the number of trades, fees and funding coverage. Warmup history is for indicator calculations. Missing funding can leave costs incomplete.
6. Open **Research → Backtest history** (`/lab/backtests`), search for the result and reopen it. Use Back to check that your filters and page were retained.

[Offline examples](https://forven.app/docs/walkthroughs/first-launch#read-the-result) stay in history. You cannot pin them as baselines or use them to satisfy promotion checks. The strategy’s count of evidence runs can still be zero.

## 4. Try a regular backtest

1. Open **Research → Manual Backtest** (`/backtest/new`) without the example query. Choose a saved or built-in strategy, market, interval and research window.
2. If coverage is missing, follow the data link and review the source, interval, dates and any additional streams. Check `/data/jobs` before starting another download for the same market. If offline, resume when connected.
3. Return to the draft in the same tab and check coverage again. Run once and open the report. Review warnings before using a result. Experiments with changed parameters and costs may be marked as what-if runs.
4. Open **System → Operations → Strategies** to inspect progression, pending checks and next actions. An ordinary manual run alone does not start exchange trading.

## 5. Connect optional services later

- [ ] Open **Agents → Setup → Providers** (`/agents?tab=providers`) to connect a provider. Check the selected model in **Agent models** before starting paid work.
- [ ] Paper is the only supported mode and needs no exchange credentials. The [optional Hyperliquid referral](https://forven.app/docs/hyperliquid#optional-referral) appears during setup and in **Settings → Exchange**. It opens Mainnet and Forven earns a share of fees if you use it. Keep automatic probation entry and graduation disabled during setup.
- [ ] Review the [active risk controls](https://forven.app/docs/risk-controls) before changing risk settings or enabling any automation. Probation is exchange execution and can risk real funds on mainnet from the first order.

## Troubleshooting

A fresh, keyless installation can show an [exchange recovery notice](https://forven.app/docs/troubleshooting#trading-halted-startup-exchange-recovery-active). Read its reason under **Risk**. Leave exchange keys unset for the bundled backtest.

| Symptom | Where to check |
|---|---|
| Startup stops at preflight | On Windows run `.\.venv\Scripts\python.exe -m forven.preflight` from the checkout. On macOS or Linux run `python -m forven.preflight` in the activated environment. Do not delete databases to repair Python packages. |
| Dashboard dependency check fails | With the services stopped, run `npm.cmd ci --prefix .\frontend` in PowerShell or `(cd frontend && npm ci)` in Bash from the repository root. Retry after the install succeeds. |
| Windows exits immediately after **Stop Forven** | The stop persists. Review the [upgrade instructions](UPGRADE.md#4-install-and-start-the-selected-revision) before using **Start Forven** in the desktop launcher. |
| Dashboard cannot connect | Check the backend URL, port and health first. For a protected server, configure both `FORVEN_API_KEY` and `FORVEN_OPERATOR_KEY` on the server, then restart and sign in. |
| Data or jobs look missing | Verify `FORVEN_HOME`, `FORVEN_DATA_DIR` and `FORVEN_REPO_RESULTS_DIR`. Review **Diagnostics** and **Operations → Processes**. |
| A launcher exits | Inspect `.tmp/logs/unified_backend.log` and `.tmp/logs/unified_frontend.log`. On Windows also check the corresponding `.err.log` files. Keep logs private. |

`python -m forven` opens the CLI. For development commands and release checks, see the [repository guide](../AGENTS.md) and [release guide](RELEASING.md).
