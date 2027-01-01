# Forward evidence and paper experiments

The operator view is under **Trading desk → Portfolio → Forward evidence → Load review**. Loading the review reads the local ledger and saved reports. It does not request an account login, contact a venue, change a strategy, allocate money or submit work to the gauntlet. The current backend and frontend must be running the updated code. A process already running an earlier revision will keep its existing behavior.

## Review order

1. Review active probation records with open exposure first. Verify the actual exchange position and protection through the normal operator workflow. The open count is a local observation. The probation rung and the retained shared-capital grant are separate records. A smaller historical rung can coexist with a full-size grant. Neither shows actual current exposure.
2. Compare historical home closes against the original pool. The date range ends before the transition, excluding lifecycle closes at the boundary. An absent home return is unknown. Sensitivity removes all flagged legs from the original pool. It cannot establish an alternative fill. Check the original admission, current contract, active position and stop evidence individually. A historical exception gives no permission to regrade, demote, restore or promote.
3. For each suspect paper stop or target, match strategy, trade ID, asset, venue, direction, stop changes and timestamps. Check the asset's contemporaneous price path, including gaps. Extreme exit/entry ratios outside 0.5–2 and favorable crossings of an adverse static stop on late multi-asset legs are review flags. A trailing stop, a genuine gap or incomplete records can require investigation. The screen is intentionally symmetric. It keeps suspect results out of measured net reporting, attribution and matched paper samples without editing fills or disabling protective exits. Older decisions remain on record.
4. Review measured live closes, estimates and unknowns separately. The fills view includes up to 5,000 recent records and warns on truncation. The attribution summary has its own timestamp, observation period, cost requirements and binding checks. Only a comparable entry-bound sample can inform research. Family decay requires at least 80% baseline coverage across complete and incomplete closes, in addition to existing minimum counts.
5. In the wallet section, supply an independent version 1 statement with exactly one UTC day of opening and closing balances, unrealized changes, funding, fees, realized activity and transfers. Check every wallet alias, completeness and tolerance. The residual stays unknown without the statement. The backend does not store uploads. A synthetic example demonstrates the format.
6. A funding retry loads local history for one closed, explicitly incomplete paper interval. It checks asset, venue when known, sizing and execution terms where available. A proposal includes the original digest and print digest. Inspect the original confirmation, venue, settlement units and revision history independently. An aggregate or legacy record may lack original print timestamps. A late observation cannot prove that it was available at the close. There is no apply action.

## Disputed paper exits and size holds

A late fill with a recalculated stop or target stays under the post-fill monitor. A historical breach on the fill bar cannot supply its price. The candle monitor skips the partial entry bar and still processes later signal and time exits. The separate protective monitoring path stays active. A trailing-only position without replacement levels retains its kernel exit.

A stop or target recorded at or before a late paper entry is disputed. Both gains and losses lose measurement credit. Reports retain the activity count and original trade ID. A partial sum appears only as a measured subtotal. Missing evidence prevents promotion. Keep independent loss checks and any unrelated failures in force.

For a pooled admission with missing, disputed or nonpositive home evidence, the ordinary ladder refuses increases and graduation. Retained shared-capital grants cannot open new exposure for these strategies. The check also runs during the final order recheck. Existing positions keep their protective stops, exits and reconciliation. Reductions remain available on the ordinary ladder. A new engine approval, later live gains or a deletion scenario cannot clear this finding. Use the normal operator-controlled return to paper and a new admission with fresh matching home evidence. Do not force a transition or request another held-back run for this review.

Archived drawdown reviews compare the saved reason with weighted UTC-day returns reconstructed from the paper stay. The alternative excludes disputed exits and has no lifecycle authority. If the original value cannot be reproduced or the remaining history is insufficient, the result stays unresolved. Review other failures separately. Archives are never automatically reopened.

## Private recalculation

The read-only command includes the affected strategies' full paper histories grouped by market, attribution for the selected window, and the performance inputs to research feedback. It leaves budgets, trading records, approvals and saved notes unchanged. The normal scheduled refresh produces version 3 feedback after the new code loads. Older caches cannot steer research. Run the export with the corresponding local profile to verify account-bound cost receipts. Unavailable receipts leave results unmeasured.

```sh
umask 077
python -m forven.forward_audit --database /path/to/forven.db --days 90 --recalculate > forward-audit.json
```

The audit requires a current schema and existing database. Keep this file outside source control. Historical decisions, settings and account balances are never rewritten.

## Research and selection

- New declarations retain an economic lineage independent of title, plus inputs, parent, comparison, markets, timeframe, expected horizon or unknown, direction and disproof. Parent identity takes precedence. Existing trial and preview accounting stays in force. The union of original family and linked lineage governs sibling and held-back usage. No new draw is made by this review. Unlinked legacy strategies retain their original family rules.
- Selection previews with dated trades store signed entries and occupied UTC hours. The screen compares up to 201 recent previews on identical markets, intervals and windows. It flags pairs with at least 80% Jaccard overlap in both dimensions. Similarity does not imply an independent trial or a risk cap. Previews without dated trades remain unclassified.
- Candidate readiness checks the local selection window, with a default 90-bar warmup and five 100-bar coverage slices. At least 80% of the rolling windows in each slice must be usable. This is a data check. The ordinary walk-forward and validation gates still apply. Fixed event screens report frequency, derivative coverage and an extended observation plan for sparse events. Arbitrary code cannot be screened for event frequency before the rule exists.
- At ordinary readiness checks the shadow ledger freezes the first qualifying sample opportunity or day 30, including non-selections. The three rules are the current gate, the gate plus a 0.90 Deflated Sharpe floor, and the gate plus 10 closes (5 over 30 days for slow strategies), 30 confirmation trades and a 1.10 profit factor. Missing scores remain unknown. Decisions cannot start probation. The next 30 days use subsequent home-asset paper entries at unit initial stop risk. A departure, unresolved close or missing risk prevents a measured outcome. Only common scored observations contribute to policy comparisons. Changes in the rules profile suppress combined outcome totals.
- Research yield counts profitable first measured lineages per timed generation task hour for tasks at least 30 days old, including time spent on unsuccessful ideas. The rate is withheld if timing or outcomes are unavailable. Task time is elapsed worker time. Correlated mechanisms, missed observations and early departures can still bias comparisons.

## Fixed paper studies

The selection panel uses only the shared generation calendar. The separate forward cohort begins with the first new eligible four-hour Binance paper scan after rollout. The first captured observation wins for each asset and bar. Simulations, forced tests and live scans are excluded. No historical scanner bars are imported. Forward entry waits for an open still in the future at observation time. The study uses a six-bar hold, an additional one-bar delay sensitivity, per-side execution costs frozen at the first observation and covered holding funding. The daily attribution job refreshes the cohort for a fixed 180-day window. A missing asset, bar or settlement stays missing. Rolling features need several weeks of observations. The universe reflects scanned assets, including earlier observations of departed names.

| Study | Comparator and limits |
| --- | --- |
| Forced selling | Prior downside shock, low taker ratio, falling open interest and completed basis recovery versus rising open interest and unfiltered shocks. Match earlier controls on the same asset, clock, volatility, relative shock, BTC move and liquidity. |
| Rotation | Seven-day residual from lagged BTC and ETH coefficients with peer breadth versus BTC relative strength and simple trend. A separate sector filter requires point-in-time sector labels and at least two peers. No inferred sector history. |
| Capacity | Replay with and without a four-basis-point spread and displayed top-size filter. Delays, missed winners and refusals stay in the paths. A top quote cannot establish deeper depth. |
| Crowding | Common eight-hour open-interest changes, premium and prior funding against single-venue and carry controls. Only locally available settled venue history is eligible. Liquidation confirmation requires a covered history. |
| Volatility | Existing BTC/ETH implied volatility versus a realized-volatility filter. No outside data subscription. |

The study means are paired event diagnostics. Review delay, missing pairs, leave-one-asset-out totals, the strongest week and doubled costs. An apparent advantage driven by one asset or week, removed by delay or costs, or supported by too few independent observations is insufficient. These diagnostics do not establish portfolio profitability.

## Portfolio contribution

Run the following offline on an authorized, validated Forven Replay JSON input. Use a frozen prospective trial, complete raw triggers and the intended common budget for a forward comparison.

```sh
python -m forven.portfolio.contribution /path/to/replay.json > contribution.json
```

The simulator recomputes the full path, each omitted family and the capacity filter using the same allocation and exit engine. The primary outcome is incremental daily portfolio net return relative to common starting equity. The adjusted lower bound is in dollars per day. The analysis includes idle days, fee stress, turnover, funding, mean positive and negative days, hit rate, drawdown, five-percent expected shortfall, worst seven-day period and return per dollar of initial risk. Peak simultaneous stop exposure is grouped by asset, side and cluster. BTC exposure uses up to 30 prior days with at least 20 matched observations. Downside correlation needs at least five observations in the worst BTC decile. Missing factor estimates remain visible.

Retain the standard registered trial scorecard and operator review. A missing schedule, gaps, safety incidents, remaining positions, short blocks, inadequate sample, unsuccessful stress test or adjusted lower bound including zero prevent a conclusion. No result from these tools authorizes execution or a larger risk allocation.

The separate momentum book uses completed bars, observed stop touches, adverse gap opens and reentry costs. Missing marks, ambiguous first-bar touches, incomplete hourly observations and missing paths can leave a rebalance pending. Actual historical settlements take precedence. Complete indicated-rate snapshots are labeled estimates. Uncapped price sensitivity remains separate from the stopped path. Preserve pending state until the missing interval can be verified.
