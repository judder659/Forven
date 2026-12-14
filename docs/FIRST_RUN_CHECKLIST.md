# First-Run Checklist

Use this checklist for a new local profile. If you have used Forven on this machine before, read the [upgrade notes](UPGRADE.md) first. A new checkout can still open your existing profile.

## 1. Install prerequisites

- [ ] Python 3.11.5+ is installed
- [ ] Node.js 20.19+ (20.x), 22.12+ (22.x) or 24+ is installed
- [ ] Git is installed
- [ ] You have repository access and can clone successfully

## 2. Clone the repo

- [ ] `git clone https://github.com/judder659/Forven.git`
- [ ] `cd Forven`

## 3. Choose a bootstrap path

### Windows

- [ ] Set safe startup defaults in the current shell:

```powershell
$env:START_BOT = '0'
$env:START_DAEMON = '0'
```

- [ ] Start the stack:

```powershell
powershell -ExecutionPolicy Bypass -File .\start_all.ps1
```

Notes:

- `start_all.ps1` creates `.venv`, installs missing packages, initializes the DB, and starts backend/frontend services.
- `start_all.ps1` reads environment variables from the current shell. It does not automatically load `.env`.

### macOS / Linux

- [ ] Create and activate a virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

- [ ] Install backend dependencies:

```bash
python -m pip install --upgrade pip
python -m pip install -e .
python -m forven.preflight
```

- [ ] Install frontend dependencies:

```bash
(cd frontend && npm ci)
```

- [ ] Copy the environment template if you want repo-local env settings:

```bash
cp .env.example .env
```

- [ ] Start the stack:

```bash
START_BOT=0 START_DAEMON=0 bash start_all.sh
```

Notes:

- `start_all.sh` loads `.env` automatically if it exists.

## 4. Confirm the stack is healthy

- [ ] Frontend opens at `http://127.0.0.1:5173`
- [ ] Backend health returns `ok` at `http://127.0.0.1:8003/api/health`
- [ ] The dashboard loads at `/`
- [ ] `/settings` loads without API errors

## 5. Save your first backtest without an AI provider

A backtest replays historical prices. Paper trading simulates fills as new prices arrive. This example needs no exchange keys and submits no orders.

1. In setup choose **Get started**, then **Continue with Paper Trading**. On the AI step choose **Skip for now**. Continue past starter data and select **Run a Manual Backtest**. If you already closed setup, open `/backtest/new?example=1`.
2. Read the risk notice if prompted. Check the built-in strategy, BTC/USDT, 1h candles and three-month date range. Record the dates, fees and slippage so you can repeat the run.
3. If you see **Needs data**, open it and follow the download link. Check the market and interval, select **Review**, then start the download. It may include extra history. Check progress at `/data/jobs`. If offline, keep the tab open and resume after reconnecting. Check for an existing job before starting another.
4. Select **Return to backtest** on the download page. Verify the original inputs and check coverage again. When the data is available, select **Run backtest** once.
5. When the job finishes, select **Open full report**. Review trade count, costs, out-of-sample dates and any data warnings. Missing funding can leave costs incomplete. The scored period can be shorter than the full input window.
6. Confirm the saved result appears in **All Backtests** at `/lab/backtests` after reload. If the submission timed out, check the job and history before retrying.

## 6. Review optional connections and safety settings

- [ ] Review `.env.example`
- [ ] Keep `FORVEN_EXECUTION_MODE=paper`
- [ ] Set `FORVEN_ENCRYPTION_KEY` if you want portable encrypted secrets
- [ ] Set `FORVEN_API_KEY` and `FORVEN_OPERATOR_KEY` if the API will be used beyond localhost
- [ ] Log in to AI providers as needed:

```powershell
python -m forven configure
python -m forven auth login openai
python -m forven auth login minimax
python -m forven auth status
```

- [ ] In the UI, review Settings for provider auth, exchange settings, API keys, notifications, and pipeline settings

### Verify the trading mode before starting

- [ ] Keep execution in paper mode with automatic entry and automatic graduation off. Enabling automatic entry also enables size steps. Enabled actions can happen without another confirmation.
- [ ] Check the strategy page for the home market, verified trades, required days, target size and blocking reasons. The separate 20-trade, 30-day sequential assessment does not set probation entry requirements.
- [ ] Treat probation as live trading from the first order. Defaults require five matching home-market trades with no minimum days, or two over 21 days below three backtest trades per month, plus a nonnegative net result and the remaining checks.
- [ ] Confirm the configured ladder. Defaults target 25% at entry, 50% after five measured live trades and graduation review after ten. Reconcile unresolved trades before increasing size.
- [ ] Before upgrading, follow the [full backup and recovery steps](UPGRADE.md). Review any missing or stale live authorization against recorded approvals. Keep new entries blocked during review and preserve management of existing positions. Never reconstruct approval from a live stage alone.

## 7. Run local quality checks (contributors only)

Use a separate test checkout and profile. Install the test dependencies there with `python -m pip install -e '.[test]'`.

- [ ] Backend tests:

```powershell
python -m pytest tests -q
```

- [ ] Backend lint:

```powershell
python -m ruff check forven tests
```

- [ ] Frontend tests and checks:

```powershell
cd frontend
npm test
npm run check
```

## 8. Know where to look if startup fails

- [ ] Windows logs: `.tmp\logs\unified_backend.log` and `.tmp\logs\unified_frontend.log`
- [ ] Unix logs: `.tmp/logs/unified_backend.log` and `.tmp/logs/unified_frontend.log`
- [ ] Runtime state path: `~/.forven` unless `FORVEN_HOME` is set
- [ ] Remember that `python -m forven` opens the CLI; backend-only startup uses `python -m uvicorn --app-dir . forven.api:app`
