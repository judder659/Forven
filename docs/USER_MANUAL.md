# Forven 1.0.0 user manual

Forven runs on your computer. Use it to test a trading rule, inspect the evidence, then follow the rule in paper trading. **Paper is the default and the only supported execution mode.** A profitable historical result gives no assurance of future returns.

## Start here

- **First installation** — Follow the [first-run checklist](FIRST_RUN_CHECKLIST.md). You can complete the offline example without an AI provider, exchange credentials or a market download.
- **Existing installation** — Read the [upgrade guide](UPGRADE.md) before starting a new version. A second checkout can open the same profile and resume work.
- **Returning operator** — Open the launcher’s address. The source defaults are [Dashboard](http://127.0.0.1:5173) and [API health](http://127.0.0.1:8003/api/health). Confirm the version, mode, account and freshness of the data. If asked to sign in, check the destination before entering the server access keys for this tab. Keep provider and exchange secrets out of this form.

Use the navigation search to jump to secondary pages. On a narrow screen, open the navigation drawer first. In the paths below, replace bracketed names such as `[id]` with the identifier from a saved link.

## Find your way around

| Area | Pages | What to do there |
|---|---|---|
| Dashboard | `/` | Review mode, account, recent activity and panels that need attention. |
| Research | Data `/data`, Strategy Creator `/strategy-creator`, Manual Backtest `/backtest/new` | Check coverage, create a rule and test it. |
| Research | Backtest history `/lab/backtests`, The Forge `/lab` | Find a saved report or open a strategy’s evidence and controls. |
| Trading | Paper Trades `/paper-trades`, Live Trades `/live-trades`, All Trades `/all-trades`, Risk `/risk` | Review positions, fills, history and exposure. [Propr `/propr`](PROPR.md) appears only when enabled. |
| Automation | Bot Factory `/bot-factory`, Agents `/agents`, Brain `/brain` | Replay bots, manage tasks, review approvals and inspect decisions. |
| System | Operations `/pipeline?tab=pipeline`, Diagnostics `/diagnostics`, Integrations `/integrations` | Follow work, investigate failures and connect external tools. |
| Settings | `/settings` | Review risk, strategy requirements, exchange configuration and updates. |

## Run a backtest

1. For a guided first report, choose **Try an example** (`/backtest/new?example=1`). Select **Use bundled BTC history** if offered, check the dates and choose **Run backtest**. An **Offline example** stays readable in history. It cannot be pinned or used to advance a strategy.
2. For an ordinary run, open **Data**. Use **Data presets** (`/data/setup`) or **Data catalog** (`/data/catalog`) to select a market, source and interval. Use **Get data** (`/data/get`) or **Import file** (`/data/import`). Check **Data jobs** (`/data/jobs`) before requesting the same download again.
3. Open **Data coverage** (`/data/coverage`). Inspect the series (`/data/series/[symbol]/[timeframe]`), missing intervals and any extra streams the strategy needs, such as funding or open interest. Use **Data log** (`/data/log`) for failures and **Storage** (`/data/storage`) to check files. Preserve existing data if a series is unreadable.
4. Start with a built-in strategy or save a rule in **Strategy Creator**. In **Manual Backtest**, confirm the strategy, dates, direction, capital, fees and slippage. Check the requested interval against the available history. The draft stays in the current tab while you visit data or jobs.
5. Submit once. If the request times out, check **Operations → Processes** and **Backtest history** before trying again. Open the report and compare the scored dates, trade count, net return and drawdown. Warmup candles supply indicator history. A funding warning means measured costs may be incomplete.

A pinned run uses the data available at its snapshot time. Later imports may add older candles to the current series without changing the original snapshot. If Forven cannot reconstruct the inputs after a correction or interrupted run, keep the old report and its evidence. Review the data and start a separate comparison on a new date if needed. Do not spend another held-back test to resolve a missing report.

### Retrieve a specific result

Search and sort in **Backtest history**. Missing measurements appear as dashes and sort last. Check the engine version before comparing two runs. Open a report, then use Back to return to your filters and page.

A strategy link (`/lab/strategy/[id]`) can include `resultId` and a local `returnTo`. Opening a report leaves the pinned baseline unchanged. Use a successful ordinary backtest as the baseline. A what-if run can help you prepare another draft. Examples, experiments, validation runs and coverage diagnostics cannot stand in for qualifying evidence. An example can be visible even when the strategy has zero evidence runs.

## Understand a strategy’s progress

Open **Operations → Strategies** (`/pipeline?tab=strategies`) for stage counts, waiting work and worker activity. Select the strategy in **The Forge** to see the current result, the requirement and the next action. A stale or unavailable worker sample cannot tell you how many workers are active now.

| Stage or outcome | How to read it |
|---|---|
| Quick Screen | Checks the candidate, its backtest, the quality of the sample and the active research criteria. Correct missing inputs before rerunning. |
| Gauntlet | Runs validation such as walk-forward testing, small parameter changes, cost stress, Monte Carlo and regime splits. Review required tests, confidence and market breadth. For missing evidence, check which steps are due for retry. |
| Paper | Simulates new trades. Admission may wait for capacity, a cooldown or operator approval. Use **Approvals** (`/agents#decisions`) if a decision is pending. |
| Probation | Uses reduced-size exchange orders. Review the mandatory checks under **Probation** on the strategy. A paused or demoting strategy may still have positions. |
| Graduated live | Full-size eligibility remains subject to account, execution and risk checks. |
| Rejected | Read the measured failure and threshold before revising the strategy. |
| Archived | Inspect the reason. `untestable:<code>` identifies a testability problem. Resolve that problem before resubmitting. |

Missing evidence, pending work and infrastructure failures do not count as merit strikes. If a held-back result requires operator review, inspect the existing result. Do not spend another held-back sample to work around the review.

**Settings → Strategy pipeline** controls the active requirements. Relaxed, Default, Strict and Custom can differ. Throughput controls how quickly work runs. A testing mode can defer some research checks. It does not authorize exchange execution. For automation, see the [agent guide](../forven/agent/README.md) for readiness, queue status and `gate-report`.

## Review exchange risk

**Paper** simulates orders. **Testnet** submits orders to a test exchange. **Mainnet** risks real funds from the first order, including probation. Keep the exchange path disabled for normal use. Never treat a cached balance, failed read or missing position as proof of an empty account.

- Review **Settings → Exchange → Credentials & network** and **Risk** before considering any exchange workflow. If the wallet, subaccount or network changes during a review, discard the review and check the new account. Wait for a current balance and matching account details across pages.
- Hard limits cap drawdown and daily loss at 20% and 6% on mainnet, and 25% and 8% on testnet. Lower saved limits still apply. Check the effective values after an upgrade or account change.
- In **Shared Pool** mode, new admissions use a [first live execution check](ALPHA_PIPELINE.md#confirming-a-shared-pool-trial). Refresh and review the current offer after a conflict. Retained strategies use normal pool sizing subject to current approvals and risk limits. A historical probation percentage does not set the pool allocation.
- After an engine upgrade, go to **Operations → Strategies → Live engine review**. Forven automatically replays retained shared-pool strategies with their saved settings and dates. Review reports and warnings, then type `RENEW LIVE` to approve the matched group once. This can resume real orders. Changed or incomplete results stay held. See [engine reviews](ALPHA_PIPELINE.md#review-a-shared-pool-engine-upgrade).
- For a **Live costs need review** alert, open the named strategy and select **Check netted costs**. The check matches closed trades to account fills, fees and funding. Acknowledging a reminder leaves the costs unresolved. The hourly check clears the alert after verification.
- With the default slot allocator, standard probation needs five matching paper trades on the strategy’s home market. A slow strategy with fewer than three backtest trades per month needs two matching trades **and** 21 days in paper. These counts alone cannot qualify a strategy. Review net performance, costs, validation, held-back evidence when required and all other checks on the strategy.
- The default slot-based probation size starts at 25%. The next step is 50% after five qualifying closed exchange trades. Graduation review starts after ten. A size increase can be blocked by unresolved positions, a risk trigger or a missing check. Manual entry requires `PROBATION` and graduation requires `GO LIVE`. Neither phrase can override a failed or pending check.
- Automatic entry, size increases, graduation and demotion are off by default. Verify your saved automation settings. A recommendation alone cannot authorize graduation. Keep risk reductions and monitoring available while resolving a hold.
- If an order or close is uncertain, check open orders, fills, quantities, balances and positions against the venue. Preserve the request details. **Do not repeat an uncertain request.** A stopped process or a local rollback cannot cancel an external order.

**Optional Hyperliquid referral.** If you use [Forven’s referral link](https://app.hyperliquid.xyz/join/FORVEN), Forven earns a share of your trading fees. [Hyperliquid’s referral terms](https://hyperliquid.gitbook.io/hyperliquid-docs/referrals) give you 4% off fees on your first $25M in volume, excluding vaults and subaccounts. You can skip the referral without affecting setup or trading permissions.

## Test a bot and compare replays

1. Choose **Bot Factory → New bot** (`/bot-factory/editor`). For a first test without provider costs, choose a rule bot. Grid, DCA and signal followers run on paper only. Save the market, cadence, position limits and risk settings.
2. Open the bot (`/bot-factory/[id]`) and replay its saved configuration over available history. An AI replay can use paid provider calls. Check candle coverage, fees and slippage. Replay returns use the bot’s fixed daily funding rate and exclude AI provider charges. Replays stop before the research holdout. Signal replays that omit an AI approval step cannot demonstrate the full decision process.
3. Open **Bot Arena** (`/bot-factory/arena`) and compare like periods and markets. Read the reason for an unranked result. Missing scores are unknown. Changed settings can invalidate a prior replay.
4. Use **Memory** on the bot to search its observations by words. This is SQLite FTS5 keyword search scoped to the bot. If older notes are missing or memory is unavailable, keep the bot stopped and follow the [bot memory guide](BOT_MEMORY.md).
5. Before editing an exchange-enabled bot, confirm it has returned to paper and resolve any open positions. Review the outcome for each bot after a stop request, including pending and failed closures. Saving a configuration or running a replay never grants exchange approval.

## Manage agents and integrations

- **Agents → Setup → Providers** (`/agents?tab=providers`) connects optional AI providers. Review **Shortlist** (`/agents?tab=models`), **Agent models** (`/agents?tab=routing`) and **Agent toolsets** (`/agents/toolsets`) before starting work. Check a provider’s destination before entering a new credential. Changing destinations may require a replacement key.
- **Agent runs** (`/agents?tab=tasks`) and **Schedules** (`/agents?tab=schedules`) show current and recurring work. Open a run at `/tasks/[id]`. Older `/tasks` and `/approval` bookmarks lead to the corresponding Agents views. Under **Waiting for your decision**, inspect the specific action and current evidence before approving or declining it.
- **Brain** keeps **Working notes** (`/brain?tab=memory`) separate from per-bot memory. Use **Decision history** (`/brain?tab=decisions`) to trace a decision to linked tasks. A preview may show only an excerpt. Check pending runs separately after pausing automated work.
- Check the task history before retrying an interrupted agent action. A confirmed write may already be present, and an uncertain result can require operator review. A local model can still request paid work through a tool. Review the provider budget for those calls.
- **Integrations** connects AI clients and **MCP servers** (`/integrations/mcp`). Review the command, arguments and destination before enabling a server. Use the explicit credential controls to replace or remove a saved value. A masked value is not the secret. See the [MCP guide](mcp-server.md).

## Store backups and older results on another drive

Open **Settings → Data → Storage & archives** (`/settings#data/group-data-archive`). **Refresh usage** measures local space for the saved backup route. The working databases for Forven, Lab and bot memory stay on this computer. A database backup protects only the main database. Keep a [separate full-profile backup](UPGRADE.md).

1. Mount the drive on the backend computer. On Windows, map it under the same account that runs Forven. Create a private folder. Open Settings through localhost and select **Browse…** beside **Archive folder**. Choose the folder in the system dialog, then select **Test folder**. The dialog opens on the computer running Forven. On a remote or headless installation, enter its full mounted path instead. Choosing a folder only fills the field. Cancelling keeps the previous entry. Forven rejects URLs, direct UNC addresses, links and missing folders. Each connection gets its own folder.
2. Use localhost or HTTPS. Choose a recovery passphrase of at least 14 characters and keep it separately. **Connect archive** saves the policy. No existing files move on connection.
3. Choose scheduled backups, completed results or both. The default 90-day minimum applies to the result record and its files. Only results from archived or rejected strategies qualify. Pinned, active, recent, ambiguous and pending evidence stays local.
4. Select **Preview transfer** to see file counts and size before compression. Select **Review transfer** to confirm within 30 minutes. Changed and new files need a new preview. Forven reads back each compressed, encrypted copy and verifies its contents against a SHA-256 digest.
5. Test a restore before enabling removal of local originals. Removal requires a separate drive. Automatic transfers and removal both start off. Save your choices and check the displayed backup route.

**Direct backups.** Enable **Scheduled backups**, **Run automatically on the backup schedule** and **Remove eligible local originals after verification** together to send new scheduled and pre-upgrade backups straight to the connected server. Forven streams a consistent SQLite snapshot, including committed writes in the write-ahead log, into a compressed, encrypted file. It reads the entire file back before publishing it as a `.fva`. The local disk still needs room for the working database and its write log. There is no local snapshot or cache for this route. The status shows the last verified filename and time separately from the latest attempt.

If the drive, key, write-log reserve or verification fails, the backup fails and a pending upgrade stops before changing the schema. Check the mount, permissions, server space and profile key before retrying. Forven never silently switches a failed direct attempt to local storage. Keep the server backed up independently and monitor its free space. Local retention limits do not prune remote files.

An automatic run transfers eligible results only after a successful scheduled backup. Older local backups stay in place until a manual preview and confirmed transfer. A confirmed move on the direct route leaves no new cache. Other routes still create a local database snapshot. With manual transfers and local removal, Forven keeps the newest scheduled backup in `backups/archive-cache` as an encrypted copy. Manual snapshots and operator-selected backup destinations keep their existing behavior.

If the drive is unavailable, reconnect it and preview again. **Disconnect archive** stops future transfers and preserves existing copies. Back up the private `storage-archive/catalog.jsonl` in your profile. It maps original result names to encrypted files. Archived details require manual restoration.

To restore one file, substitute its actual path and a new local directory. Enter the recovery passphrase only at the prompt.

```sh
python -m forven storage restore "/mounted/Forven-example/file.fva" --to "/local/new-recovery-folder"
```

Check the restored file before using it. A verified copy preserves the original bytes, including any existing database defects. Follow the [upgrade guide](UPGRADE.md) before restoring a database.

## Recover from an interruption

| Symptom | Next step |
|---|---|
| Dashboard shows old data | Check the connection indicator and API health. Retry the affected panel and compare timestamps. If health is degraded, inspect the reported issues in **Diagnostics**. |
| A task seems stuck | Inspect **Operations → Processes → Active Processes** and the linked task or strategy. Confirm whether a worker owns it before resubmitting. |
| A strategy needs code review | Open **Operations → Code Review** (`/pipeline?tab=code-review`). Review the findings before changing source. A triage request does not dispatch an automatic repair. |
| The requested trade or strategy is missing | Verify the identifier, profile, desk and filters. Do not substitute another strategy or wallet for a pending action. |
| An update failed or the version is unexpected | Stop the rollout. Preserve both snapshots and follow the [upgrade and rollback instructions](UPGRADE.md). |

Keep logs, profile files and backups private. For startup commands and local development, see the [repository guide](../AGENTS.md).
