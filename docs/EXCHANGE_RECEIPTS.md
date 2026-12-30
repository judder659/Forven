# Hyperliquid reporting receipts

The optional collector reads the configured public master wallet and explicit network from the selected profile. It calls only Hyperliquid's public info endpoint. It keeps signing keys, trading controls, live admission, probation decisions and the trade ledger out of the write path. Paper mode is unchanged.

## Capture and recovery

Run from the checkout with the profile path and a UTC start date early enough to include the first entry and overlapping positions. The example uses the default Linux profile.

```bash
FORVEN_HOME="$HOME/.forven" .venv/bin/python -B -m forven.receipt_sync --profile "$HOME/.forven" --since 2026-11-27
```

Subsequent runs omit `--since`. Each run repeats six hours for late postings and catches up from the last successful capture. An earlier start date extends the archive. Incomplete requests, duplicate events, conflicts, or a wallet or network change stop the capture. Check the service log and retry after resolving the cause. The collector pins the first wallet and network. Use separate profiles for separate accounts.

Hyperliquid exposes [recent fills](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint#retrieve-a-users-fills-by-time) and [funding postings](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint/perpetuals#retrieve-a-users-funding-history-or-non-funding-ledger-updates). The exchange limits historical fills to the latest 10,000. Older funding postings can be aggregated. The archive retains individual fills and hourly postings when available. Aggregates are preserved as evidence and never divided into estimated payments.

## Linux user timer

The example units expect the checkout at `~/Projects/forven`, its Python interpreter in `.venv`, and the profile at `~/.forven`. Adapt the service paths before installation for other setups. Initialize the archive first.

```bash
mkdir -p "$HOME/.config/systemd/user"
install -m 0600 packaging/linux/forven-receipts.{service,timer} "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now forven-receipts.timer
systemctl --user list-timers forven-receipts.timer
journalctl --user -u forven-receipts.service -n 10
```

The user timer runs every ten minutes while the user manager is active. It also runs while the Forven app is closed. To stop future captures, run `systemctl --user disable --now forven-receipts.timer`. This leaves the existing archive intact.

## Reading the results

The private file `exchange-receipts.sqlite3` sits beside `forven.db`. Include it in profile backups using SQLite's backup API or a stopped collector. Keep it out of version control. The `events` table contains exchange history. The `matches` table is rebuilt from that evidence and the current trade book. Entry and exit fees are recorded separately when the exact order, side, quantity, price and time agree. A unique candidate exit is a review hint only. It never fills in a missing order ID.

Reports prefer existing valid receipts and use archived receipts only after rechecking wallet, checksum, trade and overlapping exposures. The timer summary counts archive matches only, so it can overlap with existing receipts. A missing or mismatched receipt leaves net P&L unavailable. Day details show complete costs in USD, with negative costs indicating rebates or funding credits. The reporting changes take effect when the backend next loads the updated code.
