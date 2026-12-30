# Existing accounts and shared capital

Run the compatibility check from the candidate package before changing the running allocator, stopping the previous owner or closing any trade. Use a private terminal. Confirm the profile and network first.

```bash
python -m forven.portfolio.pool_upgrade --database "$PROFILE_DB" --network mainnet
```

The command reads the named existing SQLite file in a read-only transaction. It never initializes the database, loads a signing key, changes allocation settings or starts the daemon. The default check makes no venue request. Use `--observe` to read the selected main wallet through the Hyperliquid information endpoint. Add `--markets` to check the current mode and leverage of up to 20 native markets. This is a diagnostic rate limit for one request batch. A missing or partial observation leaves exposure unresolved.

An exit status of 2 means that the check returned restrictions. Status 1 means inspection was unavailable. In either case keep the current owner and its protections in place. A preview cannot arm the sender. Review the full [pilot handoff](EXECUTION_POOL_LIVE.md) independently before any change of control. An account with another owner, an unsupported mode, a route mismatch or an incomplete handoff can continue to use its existing installation.

## Unconfirmed maker closes

Forven records a claim on a mainnet trade before submitting a maker order or a direct immediate-or-cancel (IOC) exit. Direct testnet IOC exits also record a claim. The claim covers manual reductions, queued exits and shared-wallet trades. It records the original lot, account, network, book, quantity and client order ID. Preserve any later venue order ID and the protective orders. A flat position, cancellation request or timeout alone cannot prove which order filled.

1. Stop duplicate attempts. Keep the current owner monitoring the position. If the venue or wallet has changed, have the operator verify the original route and reconcile there. Never clear the local hold or move the lot to another owner to retry.
2. Check the original order and fills. A normal exit is reduce-only. Closing a strategy offset by another strategy on the same wallet can move the shared position through zero. Such an IOC records `reduce_only=false`. Match this flag as well as the ID, asset, direction, original size and terminal remaining size. Require an execution price or distinct matching fills for all executed units. A cancellation response still needs final fill evidence. Only the operator should resolve a resting order at the original venue.
3. With the default schedule running, reconciliation checks eligible holds every 15 minutes after a minimum age of 30 minutes. It looks up the recorded order. A confirmed partial closes one child lot and keeps the exact remainder protected. Unverified costs stay unknown. Shared net protection remains with its owner. If the status remains ambiguous, escalate with the private order history and leave the hold in place.

The hold lives in the open trade's `signal_data.pending_maker_close` and `pending_close_reconcile` fields. A phase of `ioc` can identify a direct order or the remainder of an earlier maker order. Use the saved legs to distinguish them. If the wallet changes after a fill, verify any remaining protective orders on the original wallet. Never cancel a matching number on another account.

While an order is unresolved, do not use the netting actions `close_books` or `trade_to_books` to clear the discrepancy. A short-lived netting lock can expire while the durable claim still protects a trade. A missing response to a manual account adjustment also requires reviewing the original order history before another action.

If a shared position needs to cross zero, the portion beyond flat requires fresh permission to increase exposure. A halt can leave only the reduction available. Check the resulting wallet position before any further action. Only a confirmed rate-limit refusal permits an automatic retry, with fresh checks for that leg.

An older profile can contain a small outstanding balance (carry) without a recorded wallet. The automatic sweep leaves that balance on hold, including when the selected wallet is flat. Preserve the original profile and pending request. A verified receipt for an outstanding adjustment can establish the original owner. Otherwise escalate for reconciliation with the original account records. Changing wallets or deleting the balance cannot establish ownership.

The account-wide emergency flatten remains available independently. If an emergency starts while an ordinary order is outstanding, reconcile both orders. The ordinary reply cannot clear the emergency hold. A confirmed emergency exit uses its own price and fees. Earlier order evidence stays with `last_maker_close`. Back up the database and its sidecars together. Keep emergency monitoring available throughout recovery. Do not start an older writer that cannot recognize a pending claim.

## What survives

After the schema upgrade, use the same command with `--existing --details` to read the actual migration boundary and privately export the per-strategy records. This requires the original scanner history, accepted contracts, strategy sources, wallet routing and trade history. Store any redirect in a protected local directory. Reports contain private strategy and account information. Do not publish them.

- The last complete scanner record before the migration must match the selected single wallet. An incomplete last record, changed network, missing receipt or stale roster is a review item. Later scans cannot supply missing pre-upgrade proof.
- Check each operator admission, probation history, verified execution baseline and the current strategy implementation. Compare the original Gauntlet contract and the original held-back result. Reuse matching historical research only in its original scope. Keep the prior engine version, losses, trial ceiling and lower dollar caps. A closed legacy trade never supplies a new engine fill.
- Only unchanged, previously admitted trials can supply a `prior-v1.` revision. Bind the exact gate revision and held result into the signed candidate. The original tier is the sole permission unless the new study and mandate both include a specific trial change. Keep new accounts, new strategies, changed versions and incomplete records on their normal admission or review path.
- No import flips an eligibility result, grants a larger tier, consumes a new held-back test or replaces signed review. The registered forward comparison measures the new execution process across the account. It is separate from the strategy's previous research verdict.

## Screening an existing trial

Use **Inspect original research and paper results** under **Exchange details** to review the original cost stress, parameter jitter, Monte Carlo and walk-forward outcomes. Include the regime split when the original workflow required it. Missing or unrecognized workflow requirements prevent automatic reuse. Check each recorded verdict even if a workflow step finished successfully. An automated workflow cleanup after a recorded paper admission is accepted only if its event, actor, reason, time and exact confirmation match. A manual cancellation does not qualify.

The private `--existing --details` report also returns `historical_tests`. Each row keeps the original engine and distinguishes failed tests, incomplete records and changed contracts. The paper count includes only the original home market, approved direction and result, ending at the operator's admission. A positive result alone cannot establish a current approval. Check earlier engine versions separately. A new execution baseline certifies only the scope recorded with that baseline.

On the dedicated, credential-free scanner from the [pilot guide](EXECUTION_POOL_LIVE.md), use the following command for the existing cohort. Use a consistent, independently verified research snapshot containing the original public wallet settings, immutable migration history, operator receipts, ledgers, research files and strategy sources. Keep private keys, tokens and live processes out of that profile. Never point this scanner at the operational database.

```bash
pilot screen --trust "$TRUST" --root "$SCANNER" --profile-db "$PAPER_DB" --existing --strategy "$STRATEGY"
```

The scanner looks up the account and previous trial itself. No operator-supplied history report can substitute for that read. A match can reuse the original paper period and its single held-back result. Historical tests stay at their original version. Current execution freshness, required validation, positive matched returns, sample counts, data checks, costs, liquidity, risk, Deflated Sharpe and independent prospective evidence still apply. No draw, optimization, promotion, admission write, account edit or order is requested. A missing or incompatible record yields a hold. Never spend a second held-back test to resolve a version difference.

Use the returned review, held result and `existing_revisions` entry in the separately reviewed application. The observer checks the receipt, source, original test records and loss ledger on every profile read. Changed results, new holds or differences in the account, approved terms or strategy stop new exposure. Existing protection retains its own checks.

### Reviewing an increase

Use `--existing --details --observe` on the intended local account. The JSON is private. Each `proposed_trial_reviews` row is an unsigned input for the corresponding application. The list excludes size locks, prior demotions, unmatched or changed contracts, failed or incomplete original tests, and missing, unresolved or nonpositive matched paper results. It also checks the number of matched closes and elapsed days against the active policy, using the pace of the exact bound confirmation. The desk shows the sample requirements separately from the archived verdict. Only the original pre-admission window counts. An unavailable confirmation or a short sample withholds the proposal. Later live trades cannot fill in missing paper results. Additional exclusions can result from current validation, margin, exposure and size checks. An isolated replay is diagnostic until the current gate verifies the required records.

1. Keep the original tier only, or include that strategy's exact proposal as `Application.trial_review`. Set `authorized_tiers` and `terms.tiers` to the same increasing fractions. For a prior 25% approval, the choices for a change are 25/50% or 25/50/75%. Keep all lower dollar limits. Never round up to an exchange minimum.
2. Bind the full design to the study and the operator and reviewer signatures. The proposed default keeps `verified_graduation`, `normal_allowed` and `graduation_allowed` false. A separately reviewed graduation policy must explicitly enable all three and the release's automatic graduation. The initial state stays at selection. A continued trial cannot skip to full size using an exception.
3. Check that the normal order fits on its own, then select the smallest validated trial that can enter, exit and withstand stress. Pin it at first use. A changed balance cannot repin it or resize an open leg. Only verified closes can count toward graduation, and any later increase applies to a new independent signal.
4. Re-read the live limits before the send. Reject changes to leverage, the current source, historical ledger, market, account, registration or review. A signed amendment never repairs a failed control or permits a retry of a stale signal.

Use the ordinary paper screen for new strategies and accounts. It cannot consume a continuation review. Neither screen can authorize a trade. Follow the signed account handoff and protection checks separately.

## What to inspect

In **Live trades → Exchange details**, check **Existing account review** and expand **Check margin mode and leverage**. An operator can inspect the tested leverage and actual wallet settings without submitting a change. The exchange settings read expires after two minutes. Historical minimum checks use the current flat account balance, the old decision price and the approved tier. They measure the entry floor only. They do not establish present capacity, exit feasibility, fresh signals or profit.

On [Unified accounts](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/account-abstraction-modes), the desk uses the single idle USDC total when holds are zero and the available balance agrees. Never sum spot and derivatives values. The signer additionally requires the [independent account and market proofs](EXECUTION_POOL_LIVE.md#account-and-market-checks). An upgrade must leave the user's account mode, leverage, collateral and strategy settings unchanged.

When the application is already on the disarmed account view, preserve the halt and existing settings until the signed handoff is verified. Check the current build again after any source change. Reconcile the actual venue, every active book and the local ledger before any separate action to arm or resume.
