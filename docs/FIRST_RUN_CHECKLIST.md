# First run with Forven 1.0.0

This walkthrough uses a fresh local profile and paper mode. You can save a first report without an AI provider, exchange account or market download. Installing the software and dependencies usually requires a connection.

**Used Forven here before?** A new checkout can reopen an existing `FORVEN_HOME` and resume workers. Follow the [upgrade guide](UPGRADE.md) before launching. For a separate test installation, use a new profile, separate data and results locations, and unused ports. Keep the test environment free of credentials.

## 1. Prepare the source installation

- [ ] Install Git, Python 3.11.5 or later and Node.js 20.19+ on 20.x, 22.12+ on 22.x, or 24+.
- [ ] Confirm which revision you intend to run. The default branch can change between releases.
- [ ] Start in the repository root. For a new checkout, use the commands below.

```bash
git clone https://github.com/judder659/Forven.git
cd Forven
```

Choose one launcher for your operating system. Use the default ports below only if they are free.

### Windows PowerShell

```powershell
$env:FORVEN_BIND_HOST = '127.0.0.1'
$env:FORVEN_EXECUTION_MODE = 'paper'
$env:START_BOT = '0'
$env:START_DAEMON = '0'
powershell -ExecutionPolicy Bypass -File .\start_all.ps1
```

The launcher reads the current process environment, prepares `.venv`, checks dependencies and starts the services. Set the values above in the same shell you launch from.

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

The Bash launcher sources `.env` from the repository if present. Review it before starting so it cannot override the intended settings. A fresh setup needs no secrets. If preflight reports `orjson` or incompatible dependencies, recreate the virtual environment and leave the profile intact.

`START_BOT=0` skips the separate Discord process. `START_DAEMON=0` skips the separate daemon process. The API can still run scheduled tasks, monitor bots and recover work.

## 2. Check the connection

- [ ] Open [the dashboard](http://127.0.0.1:5173) for a source install. In a packaged install use the address shown by the launcher.
- [ ] Check [API health](http://127.0.0.1:8003/api/health). A response means the API is reachable. If `status` is `degraded`, inspect `issues` and **System → Diagnostics** before relying on background work.
- [ ] If **Sign in to Forven** appears, verify the destination first. Enter the server access keys requested for this tab. Never enter an exchange private key or model provider key here.
- [ ] Verify the dashboard is in paper mode. A configured testnet connection does not turn a simulated fill into an exchange order.

## 3. Run the offline example

1. Choose **Get started** and **Continue with Paper Trading**. On the AI step select **Skip for now**. On the data step choose **Continue** without downloading anything.
2. Choose **Run a Manual Backtest**. If setup is already closed, search the navigation for **Try an example** or open [the example](http://127.0.0.1:5173/backtest/new?example=1).
3. Check the built-in strategy, BTC/USDT, one-hour candles and dates shown. If offered, select **Use bundled BTC history**. This installs local candles only when that market and interval are empty. If existing history is unreadable or too short, use **Check data** to inspect it. Preserve any existing files.
4. Review the initial capital, fees and slippage. Select **Run backtest** once. If the request times out, check **Operations → Processes** and **Backtest history** before submitting again.
5. Select **Open full report**. Look for **Offline example**. Compare the input dates with the scored dates and check the number of trades, fees and funding coverage. Warmup history is for indicator calculations. Missing funding can leave costs incomplete.
6. Open **Research → Backtest history** (`/lab/backtests`), search for the result and reopen it. Use Back to check that your filters and page were retained.

An example is a saved demonstration. You cannot pin it as a baseline or use it to satisfy promotion checks. The strategy’s count of evidence runs can still be zero.

## 4. Try a regular backtest

1. Open **Research → Manual Backtest** (`/backtest/new`) without the example query. Choose a saved or built-in strategy, market, interval and research window.
2. If coverage is missing, follow the data link and review the source, interval, dates and any additional streams. Check `/data/jobs` before starting another download for the same market. If offline, resume when connected.
3. Return to the draft in the same tab and check coverage again. Run once and open the report. Review warnings before using a result. Experiments with changed parameters and costs may be marked as what-if runs.
4. Open **System → Operations → Strategies** to inspect progression, pending checks and next actions. An ordinary manual run alone does not start exchange trading.

## 5. Connect optional services later

- [ ] Open **Agents → Setup → Providers** (`/agents?tab=providers`) to connect a provider. Check the selected model in **Agent models** before starting paid work.
- [ ] For exchange configuration, review **Settings → Exchange → Credentials & network**. Paper mode needs no exchange credentials. Keep automatic probation entry and graduation disabled during setup.
- [ ] Read the [user manual](USER_MANUAL.md) before changing risk settings or enabling any automation. Probation is exchange execution and can risk real funds on mainnet from the first order.

## Troubleshooting

| Symptom | Where to check |
|---|---|
| Startup stops at preflight | On Windows run `.\.venv\Scripts\python.exe -m forven.preflight` from the checkout. On macOS or Linux run `python -m forven.preflight` in the activated environment. Do not delete databases to repair Python packages. |
| Dashboard dependency check fails | With the services stopped, run `npm.cmd ci --prefix .\frontend` in PowerShell or `(cd frontend && npm ci)` in Bash from the repository root. Retry after the install succeeds. |
| Windows exits immediately after **Stop Forven** | The stop persists. Review the [upgrade instructions](UPGRADE.md#4-install-and-start-the-selected-revision) before using **Start Forven** in the desktop launcher. |
| Dashboard cannot connect | Check the backend URL, port and health first. For a protected server, configure both `FORVEN_API_KEY` and `FORVEN_OPERATOR_KEY` on the server, then restart and sign in. |
| Data or jobs look missing | Verify `FORVEN_HOME`, `FORVEN_DATA_DIR` and `FORVEN_REPO_RESULTS_DIR`. Review **Diagnostics** and **Operations → Processes**. |
| A launcher exits | Inspect `.tmp/logs/unified_backend.log` and `.tmp/logs/unified_frontend.log`. On Windows also check the corresponding `.err.log` files. Keep logs private. |

`python -m forven` opens the CLI. For development commands and release checks, see the [repository guide](../AGENTS.md) and [release guide](RELEASING.md).
