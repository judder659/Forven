# Propr paper challenge desk

Forven can follow eligible source trades on a Propr challenge. The mirror sends orders to the connected Propr account. A local paper strategy alone does **not** guarantee a paper destination. Check the account type, account suffix and challenge before each change.

## Start with the mirror off

1. Use the [first-run checklist](FIRST_RUN_CHECKLIST.md) for installation. For an existing profile, follow the [upgrade guide](UPGRADE.md) before starting a new version. A restart can resume scheduled jobs in that profile.
2. Use a non-beta installation. Set these variables in the backend launch environment, then restart the backend. Keep the integration off in installations that do not use Propr. A beta build always hides this integration.

   | Variable | Paper setup |
   | --- | --- |
   | `FORVEN_PROPR_ENABLED` | `1` |
   | `FORVEN_EXECUTION_MODE` | `paper` |
   | `FORVEN_ALLOW_PROPR_LIVE` | `0` |
   | `FORVEN_ALLOW_MAINNET` | `0` |

3. Open **Trading → Propr** or load `/propr` directly. Sign in to Forven as an operator if prompted. Keep the Forven access keys separate from the Propr API key.
4. In **Connection**, save a key for the intended paper account. The backend encrypts the saved key. An existing `FORVEN_PROPR_API_KEY` takes precedence and must be managed in the backend environment. Keep keys out of URLs, screenshots and logs.
5. Choose **Test connection**. The four read-only checks cover the key, challenge list, account and positions. Verify **Paper account**, the expected account suffix, an active challenge, positive equity and the entry and exit permissions. Review **Positions & orders** before enabling any automation.

If the account is funded, its type cannot be verified or the challenge has ended, leave new entries off. Existing positions can still require action. Reduce-only closes and cancellations have separate permission checks.

## Select and size trades

- Use **Strategy mirror → Manual picks** to choose eligible strategies. **Review roster** shows the effect of a change before you save it. **Track record** derives the roster from forward evidence and the current gates. An empty selection is valid.
- Open **Risk settings** to inspect **Risk per mirrored trade**. The desk splits challenge equity equally across all roster members. For example, $6,000 across six strategies gives each $1,000. At 2%, the base risk at the stop is $20 per trade before fees and slippage. Removing a member increases the others' shares. The mirror also checks existing stop risk, challenge limits and recovery sizing.
- Verify the daily loss and drawdown directly at Propr. Opening the page only previews the rules. The first mirror observation of a UTC day can miss earlier losses if no prior balance was recorded. The desk flags an incomplete daily reading.
- **Enable mirror** permits eligible new entries. A source must have opened after that strategy joined the roster and have a usable stop. Simulated test signals and unsettled orders are excluded. The mirror checks exits before considering entries. An entry hold can coexist with working exits.

## Run and supervise

| Control | Effect |
| --- | --- |
| **Run now** | Runs a complete pass immediately. It can place orders. Review the result counts and any holds. |
| **Check exits only** | Runs one reconciliation pass. It can close existing copies, repair protection and clean up retired orders. It cannot open positions or change the automatic schedule. This is also available with the mirror off if there is outstanding work on the reviewed account. |
| **Remove all manual picks** | An enabled mirror with an empty manual roster continues managing existing copies and starts no new ones. |
| **Disable mirror** | Stops automated entries, exits and stop checks. Existing orders and positions remain at Propr. |
| **Close position** | Submits a reduce-only close for the displayed venue position. A net position can include several copies. Check the confirmed quantity and any residual. |
| **Cancel order** | Cancels one reviewed order. Cancelling a stop can leave exposure unprotected. Check the remaining orders at Propr. |

**Manual mode is the default on a new installation.** It pauses automatic entries, exits and stop checks. Use the reviewed controls in **Strategy mirror**. Review **Settings → Automation → System mode** before enabling autonomous work. A mode change affects other scheduled jobs too.

When automatic work is permitted, the scheduler normally checks every minute. **Strategy mirror** shows worker status and the last completed run separately. An overdue job, a missing heartbeat or a control-plane-only server means automatic execution is unverified. Check **Operations** and review orders directly at Propr. Refreshing the page only reads data.

## Resolve a warning

| Message or symptom | What to do |
| --- | --- |
| Connection unverified | Recheck the key and permissions. Retry the failed section. A failed read is not proof that the account is flat. |
| Different challenge | Reconnect the original account. Reconcile its positions and protective orders before switching. Disable the old mirror, review the new account and enable it explicitly. The new challenge starts with fresh roster join times and separate history. |
| Account review after a key change | Older profiles can have an enabled roster without a saved account. Verify the account and existing orders, then choose **Strategy mirror → Review account**. Only new source trades can enter after confirmation. |
| Entry or exit unconfirmed | Check the order ID, fills and remaining size at Propr before taking action. A timeout can occur after acceptance. Avoid duplicate submissions. The mirror checks exact order evidence on later passes. |
| Stop or cancellation unverified | Check each remaining order and its size at Propr. Forven holds new entries when it cannot verify protection. Use **Check exits only** to recheck without adding exposure. |
| Positions outside the mirror | Verify ownership directly. The mirror does not automatically adopt or flatten unfamiliar positions. |
| Invalid ledger | Keep automation off, reconcile directly and restore a verified [profile backup](UPGRADE.md). Preserve the database, sidecars and encryption key together. Never erase the ledger to clear a warning. |
| Incomplete performance | Retry **Performance**. Compare the local record with venue history. Fills and orders arrive in separate windows, and a long offline period can leave gaps. |

**Performance** uses locally accumulated venue fills, including fees on open positions. A flat position with missing closing evidence is excluded from measured results. Matched returns compare only pairs with both source and venue results. One R is the amount at risk at the original stop. Where strategies share a net position, Forven allocates its result by filled quantity. Unmatched fills are shown separately. Recent mirror activity is an operational log and can show estimates before fees.

## Verify changes without a venue key

In an isolated test checkout with the test dependencies installed, run the following from the repository root. The paper journey uses a disposable local HTTP venue, synthetic prices and the real Forven API and Propr adapter. Browser tests intercept Propr requests.

```bash
python -m pytest tests/test_propr*.py -q
(cd frontend && npm run check && npm test -- src/tests/propr)
(cd frontend && npm run test:e2e -- e2e/propr.spec.ts --project=chromium)
```
