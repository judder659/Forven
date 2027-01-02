# Hyperliquid reporting receipts

The built-in collector reads the configured public master wallet and explicit network from the selected profile. It calls only Hyperliquid's public info endpoint. It keeps signing keys, trading controls, live admission, probation decisions and the trade ledger out of the write path. Paper mode is unchanged.

## Capture and recovery

Forven checks for new evidence in the background while the backend runs. Collection starts automatically for a profile with a configured Hyperliquid master wallet, an explicit network and real live netted trades. The first capture starts at midnight UTC on the earliest qualifying entry date. Later checks run about every ten minutes. All workers share the same profile lock and capture cursor. The public history requests run off the event loop. A failed request leaves the last completed evidence available and the collector retries on a later check.

To extend the history or replay a date range manually, run from the checkout with the profile path and a UTC start date early enough to include the first entry and overlapping positions. The example uses the default Linux profile.

```bash
FORVEN_HOME="$HOME/.forven" .venv/bin/python -B -m forven.receipt_sync --profile "$HOME/.forven" --since 2026-11-27
```

Subsequent runs omit `--since`. Each run repeats six hours for late postings and catches up from the last successful capture. An earlier start date extends the archive. Incomplete requests, duplicate events, conflicts, or a wallet or network change stop the capture. Check the service log and retry after resolving the cause. The collector pins the first wallet and network. Use separate profiles for separate accounts.

Hyperliquid exposes [recent fills](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint#retrieve-a-users-fills-by-time) and [funding postings](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint/perpetuals#retrieve-a-users-funding-history-or-non-funding-ledger-updates). The exchange limits historical fills to the latest 10,000. Older funding postings can be aggregated. The archive retains individual fills and hourly postings when available. Aggregates are preserved as evidence and never divided into estimated payments.

## Optional Linux user timer

The example units expect the checkout at `~/Projects/forven`, its Python interpreter in `.venv`, and the profile at `~/.forven`. Adapt the service paths before installation for other setups. Initialize the archive first.

```bash
mkdir -p "$HOME/.config/systemd/user"
install -m 0600 packaging/linux/forven-receipts.{service,timer} "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now forven-receipts.timer
systemctl --user list-timers forven-receipts.timer
journalctl --user -u forven-receipts.service -n 10
```

The user timer runs every ten minutes while the user manager is active. It also runs while the Forven app is closed. To stop captures while Forven is closed, run `systemctl --user disable --now forven-receipts.timer`. This leaves the existing archive intact.

## Reading the results

The private file `exchange-receipts.sqlite3` sits beside `forven.db`. Include it in profile backups using SQLite's backup API or a stopped collector. Keep it out of version control. The `events` table contains exchange history. The `matches` table is rebuilt from that evidence and the current trade book. Entry and exit fees are recorded separately when the exact order, side, quantity, price and time agree. A candidate matched on time, price and quantity alone cannot verify a net result. The original ledger and its order IDs remain unchanged.

Reports prefer existing valid receipts and use archived receipts only after rechecking wallet, checksum, trade and overlapping exposures. The timer summary counts archive matches only, so it can overlap with existing receipts. A missing or mismatched receipt leaves net P&L unavailable. Day details show complete costs in USD, with negative costs indicating rebates or funding credits. The reporting changes take effect when the backend next loads the updated code.

For older trades missing the entry wallet, the collector can use the recorded closing wallet for reporting when both recorded order IDs uniquely match fills on that wallet. This applies only to a single reduction or a trade through zero. Full funding and overlapping exposure checks still apply. The collector leaves the ledger and probation evidence unchanged.

The trading desk separates verified net P&L from gross price movements on other closes with recorded entry and exit fills. Gross figures exclude fees and funding. A close without reliable fill evidence contributes to neither subtotal. A partial subtotal cannot establish total net P&L, win rate, profit factor or drawdown for the whole sample.

For older single-fill trades that lack an exit ID, the collector checks the exact entry order and client ID, side, size, prices, order ownership, exchange position before each fill and the recorded close time. A complete daily funding total can belong to a single isolated position only when the wallet opens from flat, closes to flat, has no other fills on any affected UTC day and the signed size and sample count agree for every day. An intrahour trade outside the settlement window needs no funding allocation. Old manual closes with a recorded wallet require continuous wallet fills and the standard hourly reconciliation. Verified reports never split a daily total between strategies.

## Reconstructed P&L

**Live Trades → Strategies** shows available results directly in each row and its strategy details. A ≈ symbol marks estimates. Counts under the strategy name distinguish verified, estimated and missing closes. Partial rows show the number included out of all closes. Missing closes contribute nothing to the sample and can change every result.

Total P&L and drawdown include the current open P&L. Win rate and profit factor use the included closes. Reconstructed exits use exchange fill time for the curve. **Fills** shows the attributed execution and estimated costs alongside the original record.

The collector builds the disposable `desk_estimates` table from the same free history as the receipt archive. Estimates require a matching entry order and client ID, a continuous exchange position history and funding coverage. A unique exit can be matched by price, size, direction and time. A shared exit needs an identified order or wallet flatten and matching total quantity. Its fee is shared by size. An inferred later settlement needs a unique unclaimed execution within 24 hours, with no intervening fill on the asset. These are assumptions about order ownership.

Daily funding credits are weighted across settlement hours by absolute wallet size. Each estimated trade gets its signed fraction of the wallet position at each hour. This assumes uniform daily credit per unit of absolute exposure and can differ from actual hourly payments. Flat intervals contribute zero. No reconstructed amount enters verified receipts, account totals, the trade ledger, live controls or probation decisions. Conflicting evidence can remove an estimate on the next refresh.
