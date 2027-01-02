# Portfolio manager implementation and operator guide

**Local working tree · 23 December 2026 UTC · paper remains the default**

Read this alongside the [original plan](portfolio-manager-plan.md) and the [deterministic rehearsal](portfolio-manager-rehearsal.json). The previous plan records the starting behavior at `4781bd38`. This work has no deployment approval. No profile conversion, real wallet read, account operation or order is required to run the example.

## Decision

**Keep the new allocator in simulation.** The local changes correct an increase in order size that could exceed a strategy's allowance. Strict sizing can remove most or all orders from a small portfolio. A missing minimum-sized opportunity is an explicit result. It never authorizes a larger order. Changing a stage, risk setting or reference capital to restore trading frequency would require its own evidence and review.

The [earlier historical review](portfolio-manager-plan.md#why-the-design-changes) found 126 of 126 filled entries had been enlarged to reach a minimum and 85 exceeded calculated full size. Estimated mean initial stop loss rose from about $0.118 to $0.581 per entry. At the recorded inputs strict sizing would have skipped all 126. This is a selected sample of filled trades. It cannot establish the rate of feasible signals or the profit that would have been earned under a different portfolio. The separate 30-day cost audit found only 20 of 142 closes with matching receipts. Forty-six of the 47 apparent winners lacked matching evidence. These are findings from the baseline review. The implementation tests use synthetic data.

The local code has three distinct owners.

| Operation | Owner | Effect |
| --- | --- | --- |
| Existing strategy, manual and bot entries after an approved install | Existing execution kernel with strict limits | The proposed size can be reduced or refused. Every supported mainnet increase must pass the final order checks. Existing slot and strategy gates still apply. |
| Observation, receipts and performance review | Read-only operator views and best-effort scanner capture | Records what happened under the incumbent. A missing report is an evidence gap. It never grants permission. |
| Portfolio allocation, policy comparisons, owner changes and asset targets | Isolated models, simulated books and recording fakes | No live activation route. A simulation, successful test, policy preview or trial result cannot transfer authority. |

Existing positions keep their identifiers, stops and exit owners. A newly discovered problem holds additions. A protective close or verified reduction does not depend on the allocation queue. The code introduces no action that increases a position to bring it up to a minimum or a portfolio target.

## What the operator sees

The desk and Risk read the same server projection. Portfolio amounts use exact decimal strings on the API. A displayed value is rounded for readability. An unknown amount stays unknown. A slot count describes the incumbent's concurrency rule. It cannot establish how many dollars a trade is allowed to lose.

1. **Live trades** shows committed and pending risk beside the incumbent status. Select **Why** on a strategy for its decisions. Probation explains the stage ceiling. An unfilled signal earns no graduation credit.
2. **Risk → Exposure** (`/risk?scope=live&portfolio=exposure#portfolio`) shows open stop loss, reserved risk, forward loss from current marks, daily and drawdown room, wallet margin, concentration, positions, carry and protection. Check timestamps and holds first. A missing or stale component can make room unavailable. A wallet's margin room, a stop-loss budget and permission to enter answer different questions.
3. **Decisions** separates actual observations from simulated proposals. Filter by source evidence such as strategy, side, outcome or reason. Open a receipt for the original signal, stage, prices, quantities, competing decisions, market evidence and later order events. The minimum breakdown counts all matching observations across pages, including repeated signal checks. It separates full-size, stage and other limits from unchecked requests. Select a cause to inspect the lots and additional price risk that the minimum would have required. A later fill does not rewrite the sealed input. A missing or changed scope cannot silently open another portfolio's receipt.
4. **Performance** compares ledger P&L with the verified subset over one UTC interval. Review modeled and missing costs, apparent winners, historical sizing, coverage, order timing and price moves. The wallet audit accepts a separate sanitized statement. Check the residual and attribution independently. An exact account total can coexist with poor strategy attribution.
5. **Replay and shadow** accepts a synthetic example or a reviewed JSON input, runs a cancellable local job and retains completed comparisons. Examine participation, fees, daily returns, losses, incidents and paired differences. The selected method separates raw triggers, signals after position rules, proposed entries, submissions, fills and exit triggers. Select a reason and then its receipt to see the decision and event times. A forward comparison can be registered before evaluation.
6. **Policy review** shows a simulation-only change against a recorded input. **Recovery rehearsal** runs a partial fill, rollback, restart and direction change in memory. Neither screen changes operator settings, starts a live worker or signs an order.

A stale screen or scope change is a reason to refresh the evidence. The browser owns no risk calculation or permission. The risk view is deliberately conservative. A visible positive dollar amount remains subject to the execution kernel's other checks.

## How an entry is bounded

For a linear position, initial price risk is quantity times the adverse distance from the entry to the stop. The simulator includes its stated per-unit costs and gap assumptions. The incumbent's initial price-risk figure alone cannot predict realized losses. A stop can fill at a worse price, fees and funding consume equity and a locally managed stop depends on the watcher.

- The [sizing helper](../forven/portfolio/sizing.py) floors permissible units to a valid lot. It computes minimum units separately by rounding up the venue minimum divided by the relevant conservative price. The minimum only tests feasibility. Fixed manual quantities must fit exactly. Risk-budgeted tickets use the rounded stop and adverse entry price.
- [Scanner capture](../forven/portfolio/observation.py) records preselection signals and reasons from both entry engines. The [incumbent](../forven/scanner.py) continues serial execution. The initial snapshot and per-candidate timestamps distinguish a scan from a simultaneous allocation. An unreported member, unknown quote or failed evaluation cannot be treated as a verified no-signal.
- [Trade binding](../forven/portfolio/binding.py) couples an intended open with its registered position. [Strict context](../forven/exchange/entry_guard.py) binds the side, trade, account, size, collar, stop, precision, idempotency identity and expiry. [Final checks](../forven/exchange/risk.py) reconstruct the terms, re-read the actual permissions, capacity, wallet, route and halt state and reject a changed generation. The [exchange adapter](../forven/exchange/hyperliquid.py) verifies the outgoing order and a fresh two-sided quote before sending. An unbound mainnet increase or standalone leverage change cannot use a convenience API to bypass those checks.
- Raw wallet balances and margin must be available and consistent with the same aggregate snapshot. Compatibility values filled in for display cannot establish zero usage. Each book uses the larger of venue margin and the margin implied by local commitments. Reserve capital cannot be spent as a separate book. Missing or mismatched wallets hold additions. Mainnet needs a successful reconciliation for the current route within 20 minutes and a price worker tick within 120 seconds. A dashboard position refresh cannot renew the reconciliation. A failed or partial attempt revokes the previous evidence. Protective orders and reductions have their own checks. Mainnet safety ceilings remain in force even if saved settings are looser. Tighter settings still bind.
- Reconciliation of a mainnet wallet checks working orders even when the net position is flat. The adapter requests the detailed `frontend_open_orders` data. Every order and child must be explicitly reduce-only. A missing field, string value, conflicting flags or possible increase holds additions. Ambiguous orders are never cancelled as if they were proven protective orders. Netting table initialization and the routing cache follow the database file identity. A newly restored database cannot inherit another profile's cached switch.
- A pending intent counts while it can still fill. The unique scanner event, manual request key or bot request identity persists across retries. Mainnet manual requests require an `Idempotency-Key`. Reuse the same identity for the same user action. A changed request or uncertain result cannot be handled by choosing a new key. A flip preflights its replacement before the close and rechecks the new order afterward. It is possible to end flat.
- The [submission journal](../forven/portfolio/confirmation.py) preserves leverage, submission and acknowledgement separately. A typed rate-limit rejection can retry within the original validity period after rechecking the order. Silence, a timeout or a contradictory fill stays unresolved. Reconciliation requires matching scope, order and position evidence. An acknowledgement alone is insufficient proof of a protected position.
- [Protection checks](../forven/portfolio/protection.py) compare post-fill quantities, stop geometry, watcher freshness and the relevant resting order. [Stop edits](../forven/portfolio/stop_change.py) check the old version, new risk and account again before recording a change. Shared-wallet disaster stops and strategy stops have different jobs. Carry adjustments and verified reductions retain separate ownership. Missing carry or protection evidence is visible.

### From signal to proposed portfolio

[Typed immutable inputs](../forven/portfolio/models.py) bind a policy, account scope, prices, roster and information cutoffs. [Snapshot checks](../forven/portfolio/snapshot.py) validate the whole cohort. The [allocator](../forven/portfolio/allocation.py) compares executable lots within the remaining stage, strategy, order, margin, concentration, account, daily, drawdown and [scenario](../forven/portfolio/scenarios.py) constraints. An opposing pending order cannot supply capacity on the assumption both orders will fill. Deterministic tie-breaking removes worker arrival order as a decision input. Infeasible candidates leave capacity for other eligible requests.

| Acceptance input | Expected result |
| --- | --- |
| A17 has $0.80 of room and $0.224 of loss per unit. The step is 0.1 | 3.5 units fit. A minimum of 5.2 would cost $1.1648. Skip. |
| A23 and A31 compete for $0.90 on DOGE | A23 receives 125 units for $0.90. A31 references the winner. Reversing arrival order preserves the result. |
| B04 has $1.88 of risk at $94 per unit | Propose 0.020 units. Its risk plus A23's is $2.78. No real balance changes. |
| 5 units at a $2 limit with a $10 minimum and 0.1 step | Exactly 5 passes the minimum. 4.999 floors to 4.9 and skips. |
| $985 equity, $970 daily floor, $960 drawdown floor and $10 additional loss already committed | Daily room is $5 and drawdown room is $15 before other constraints. |
| $0.80 reserved, 40 of 100 units confirmed | $0.32 open and $0.48 reserved. Only terminal evidence releases the unfilled balance. |

## Evidence and comparison

The [local rehearsal](portfolio-manager-rehearsal.json) covers 4 synthetic UTC days, 12 scans and 16 candidates per method. Each path starts independently. The operating expense in the paired comparison is $0.01 per day. Higher fees rerun each path so changed costs can affect later decisions. The table shows path net before that separate incremental expense.

| Method | Entry fills | Closes | Turnover | Net at 4.5 bps | Net at 9 bps |
| --- | ---: | ---: | ---: | ---: | ---: |
| Strict | 4 | 4 | $127.9936 | −$0.07039712 | −$0.12799424 |
| Alternative reference | 8 | 8 | $410.693541 | −$0.33635309345 | −$0.5211651869 |
| Equal risk | 8 | 8 | $410.693541 | −$0.33635309345 | −$0.5211651869 |
| Constrained | 8 | 8 | $410.693541 | −$0.33635309345 | −$0.5211651869 |
| Ranked | 8 | 8 | $410.693541 | −$0.33635309345 | −$0.5211651869 |
| Drawdown response | 8 | 8 | $410.693541 | −$0.33635309345 | −$0.5211651869 |

The constrained path fell behind strict on all four days after incremental expense. Mean daily difference was −$0.07649 and worsened to −$0.10829 under higher fees. Excluding the best day gave −$0.08911. All five alternative paths had identical economics in this example. It exercises a change in participation and cost, with no demonstrated advantage from ranking or optimization. The result is **inconclusive**. The example has too few independent blocks and regimes, fails the cost and cash comparisons and uses exploratory data. It cannot establish a production return, capacity, latency advantage or an industry ranking.

### What the old minimum changed

The [retired rule audit](../forven/portfolio/retired.py) replays the former 5% buffer and upward lot rounding at the recorded sizing price, subject to the original price-risk cap. It checks first observations of probation signals independently of the portfolio methods. Supply the original full quantity in `legacy_units` and a `retired_minima` record with the same intent ID, sizing price and per-trade dollar cap. Unmatched records are rejected. Missing inputs and reconstructed frames count as unknown.

In this example 4 of 12 distinct probation requests would have been enlarged. All four belong to A17. At $2.00 the original probation quantity was 4 units. The old $10.50 threshold rounded up to 5.3 units. At the same $2.18 stop, estimated loss rose from $0.720 to $0.954 per request. This isolates the old minimum effect. The proposed policy's adverse-limit calculation of 3.5 units above uses a different capital reference and includes costs.

The audit reports dollars and coverage only. It cannot create an intent, claim a slot, enter the list of eligible methods or assert that an order would have filled. Full historical portfolio returns for the retired policy remain unknown. Removing the audit data preserves every method's order and outcome.

### Designing a usable trial

1. Decide the primary comparison and minimum economic improvement before seeing the evaluation interval. Record the rationale, operating cost, fees, adverse assumptions, maximum shortfall and latency, drawdown and tail limits, participation floor, minimum regimes, block length and number of comparisons. Keep development separate from prospective observations. Keep a protected holdout out of this workflow.
2. Register the [trial](../forven/portfolio/trials.py) with simulation scope, the exact policy and versioned profiles, evaluation dates and expected scans. The schedule includes quiet periods. Freeze the horizon after decision, markout after arrival and permissible delay. The server binds a qualifying trial to its first input digest, including a cancelled or failed job. A modified submission cannot silently replace that input.
3. Supply a complete, sanitized [event history](../forven/portfolio/history.py) with both observation and availability times. A screenshot, list of fills or incumbent trade history cannot supply the missed opportunities or counterfactual exits. Imported data require independent provenance review. A prospective flag records a claim about the input. This installation can verify its own registration time and content hashes only.
4. [Independent path simulation](../forven/portfolio/replay.py) maintains each account's equity, positions, costs, funding, partial executions, exits and sizing state. It accepts raw market triggers and declared [position rules](../forven/portfolio/profiles.py). A file with only preselected trades, recorded candidates or incomplete rules cannot earn the research result. Observed receipts alone cannot backfill a sealed simulation.
5. Inspect cash, strict and equal-risk comparisons, including adverse fees, participation and performance after removing the best day. [Scoring](../forven/portfolio/scorecard.py) uses paired UTC days and a deterministic block resampling lower bound adjusted for the declared comparisons. Check the block length against the longest holding period. Unpaired, reconstructed, missing, unsafe, underpowered, zero-fill or still-open paths cannot earn the research result. Even `research_threshold_met` returns `activation_allowed=false`.

### Replaying different position histories

Supply the same raw market triggers to each method, including opportunities suppressed while the original method held a position. Declare `position_rules` for each strategy revision before evaluation. Each strategy and asset pair owns one leg. A fill creates that leg. A signal, approval or unfilled order does not. The example below allows a day of cooling off after a full exit and a two-day maximum hold. These values illustrate the format.

```json
{
  "cooldown_ms": 86400000,
  "max_holding_ms": 172800000,
  "exit_on_opposite": true,
  "reenter_on_exit": false
}
```

- A time limit starts at the first recorded fill and is checked at the next supplied observation. Use `null` to omit it. A target, stop, opposite trigger or explicit exit can close a leg earlier. The opening revision owns its exit rules. Use `exit_legs` for specific pairs and `exit_strategies` for a strategy-wide exit. Repeated observations of a partially closed position preserve the remaining units.
- The cooldown starts when the last unit closes. A same-scan entry also requires explicit permission. Each suppressed trigger has a receipt, including the prior open or close time and any cooldown deadline. It is held before sizing and excluded from eligible orders. The strict path recomputes the profile against its own history within its recorded ceilings.
- To reproduce a divergence, download the example JSON under **Import a local simulation**, change just A23's `position_rules.cooldown_ms` to `86400000`, then run the file. The constrained method generates 14 entry signals from 16 triggers. Two A23 triggers are held after a close. A31 wins the freed DOGE opportunity. The strict method never filled A23, so it has no such cooldown. The result stays synthetic.
- These rules cover flat-start strategies with independent market triggers and the stated position logic. They cannot reconstruct arbitrary private signal code, intrabar events absent from the tape, existing positions or pre-window cooldowns. For other state machines, obtain a validated causal generator before interpreting a comparison. No uploaded strategy code is executed.

### Separating price, costs and cash

- [Execution evidence](../forven/portfolio/execution.py) keeps the first actionable, decision and arrival quotes distinct. A price collar bounds risk. A measured fill establishes the execution price. Signed delay and fill-price costs use the side of the order. For unfilled quantity an opportunity cost requires a valid predeclared benchmark. Missing quotes, horizons or timestamps cannot be substituted with the bar close or counted as zero cost.
- [Order quality](../forven/portfolio/quality.py) reports measured subsets, notional-weighted costs and latency percentiles by source, side, wallet and asset. Local confirmation time and time until protection is independently verified are separate. Neither proves the exchange's internal matching latency. Collection uses available market evidence. A missing or late feed reduces coverage.
- [Accounting](../forven/portfolio/accounting.py) measures a half-open UTC window. Keep opening and closing marked equity, external flows, realized P&L, change in unrealized P&L and carry, signed fees, rebates, funding and identified adjustments aligned to one network and wallet set. Deduplicate movements and match internal transfers. [Statement review](../forven/portfolio/statements.py) requires explicit precision and its source. Check the residual against that precision. A partial statement, unexplained adjustment or unmatched wallet stays unresolved. A simulated statement cannot verify a real ledger.
- Receipts from a different wallet, stale evidence and missing historical costs stay separate. Neither a replay nor the reconciliation report changes a trade, probation outcome or a stored cost receipt. Coverage by trade count, winners, notional and original risk matters before making comparisons.

### Local interfaces

The [router](../forven/routers/portfolio.py) requires operator access. Paths below are relative to `/api/portfolio`. Use the [typed client](../frontend/src/lib/api/portfolio.ts) and existing authentication. Never include a signing key, operator token, wallet address or raw exchange response in a sample file.

| Method and path | Purpose |
| --- | --- |
| GET `/snapshot`, `/decisions`, `/decisions/{decision_id}` | Current incumbent, stable cursor and scope filters, original receipt and event timeline. Supply the run ID for an experiment. |
| GET `/performance` | Ledger coverage and recorded execution quality. Accepts `days` and optional exclusive `end_ms`. |
| GET `/reconciliations/example`, POST `/reconciliations` | Example and read-only statement check. |
| POST `/previews` | Recalculate an isolated decision with proposed constraints. |
| GET `/trials/example`, `/trials`, `/trials/{trial_id}`, POST `/trials` | Review or persist the terms of a future simulation. |
| GET `/replays/example`, POST `/replays` | Submit either the example or one validated replay. HTTP 202 records a job. Use the existing jobs interface for progress and cancellation. |
| GET `/comparisons`, `/comparisons/{run_id}` | Read published outcomes. Cancellation before publication leaves no partial result. |
| POST `/rehearsals` with `{"example":"safety"}` | Run the deterministic isolated exercise. The CLI produces the same JSON. |


## Installation, incident response and rollback

**This is a review checklist for a future separately authorized installation.** The development exercise runs on disposable profiles. A process started from a source checkout can import uncommitted changes. A local branch does not isolate a running service.

**Check the running revision first.** Keep the execution service on an independently reviewed installation. A restart, new worker, lazy import or frontend refresh from an edited directory can load a partial revision. Source hashes and process start times alone cannot identify the code in memory. If the revision is uncertain, use the incident procedure below, preserve protective management and verify account state before considering new exposure. The offline results in this guide apply only to the tested files.

1. Before installing, follow [Upgrade and rollback](UPGRADE.md). Record the exact supported build, network, wallet routing, open and pending identifiers, protections, carry, known discrepancies and operator approvals. Establish one execution owner. Prevent additions with the existing controls while preserving exit coverage. Never start a second signing process against a restored database.
2. Back up the stopped profile as a unit, including SQLite sidecars, keys and referenced data. Prove restore and restart with a separate offline profile and disabled external workers. Test the candidate and prior version against different copies. Restoring an old profile cannot undo a venue fill.
3. The additive migration `2026_12_portfolio_evidence_v1` installs the [schema](../forven/portfolio/schema.py) through [normal migration handling](../forven/migrations.py). It records evidence and ownership without retroactively filling orders, converting trades, changing stage or enabling a new policy. Repeat initialization must preserve the same decision hashes and unsettled claims. `2026_12_portfolio_evidence_v2` installs missing tables and indexes on profiles that already recorded the earlier v1 migration. `2026_12_scanner_sizing_receipts` adds an operator view of final size refusals. Check both migrations and the SQLite integrity and foreign-key results on an isolated restore. Never remove a v1 migration record to force another run.
4. Allow fresh account and position evidence to replace old snapshots. Confirm wallet scope and balances, policy ceilings, effective leverage, equity baselines, quote freshness, watcher, carry and every existing protective order. Resolve missing or conflicting evidence using the established reconciliation process. Missing evidence is a hold. A valid empty book is a measured result.
5. Watch for a sharp decline in order frequency. Review candidate feasibility and costs before proposing a different policy. Never relax a limit, reissue a timed-out order, promote a strategy, remove a stop or delete a ledger row to obtain a green status. Continue managing existing positions regardless of new-entry eligibility.

| Symptom | Immediate treatment | Evidence needed to clear it |
| --- | --- | --- |
| Below minimum | Skip this event | A future independently eligible order fits every bound at its own price. |
| Equity, route or margin unknown | Hold increases on the affected scope | A fresh, consistent account and position snapshot, validated per-wallet totals and current settings. |
| Submission without terminal evidence | Retain the full unresolved charge and stop retries | Matching venue order, fills and reconciled position, including any residual. |
| Acknowledged partial fill | Protect the filled amount and hold the balance | Terminal cancellation, expiry or remaining fills confirmed by reconciliation. |
| Stop missing, stale watcher or unexpected carry | Keep exit ownership and surface the incident | Independent confirmation of correct protection, position, direction, quantity and carry. |
| New owner or rollback | Quiesce the previous writer. Hold additions and continue protective management. | Confirm the previous writer cannot sign, reconcile outstanding effects and independently review the exact scope and revision. |
| Unreviewed settings or insufficient economic evidence | Keep proposals in simulation | Reviewed limits, reconciled accounting, forward evidence, recovery tests and explicit operator approval. |

**Rollback with positions open.** Freeze increases before changing software. Keep the supported manager responsible for stops, reductions and reconciliation. Cancel only known orders through approved controls. Preserve the order and receipt journal. Do not let a version that ignores outstanding claims take over. If a compatible owner is unavailable, remain in management-only operation. Re-establish actual venue state before restoring authority. Never reintroduce minimum-size increases as a fallback.

**Scope of the rehearsal.** [Reservations](../forven/portfolio/reservations.py), [dispatch](../forven/portfolio/dispatch.py), [settlement](../forven/portfolio/settlement.py) and [rollout](../forven/portfolio/rollout.py) restrict the proposed owner to simulation. An epoch fences old writers, the generation identifies the book and a scoped review binds a policy change. The fake sender can die between steps. A partial fill remains charged at $0.32 open plus $0.48 uncertain through rollback and restart. An exact duplicate contributes nothing. Confirmed cancellation releases $0.48, then the protected exit releases $0.32. This validates local transitions. SQLite cannot prevent a separate account, profile, host or outside trader from submitting a real order.

**Asset targets remain a separate experiment.** The [target book](../forven/portfolio/targets.py) conserves signed strategy units, carry, fill value, fees and funding across reductions, partial executions and restart. An internal move to carry creates no exchange fill or fictitious return. A direction change from +6 to −4 first removes the six long units. A disconnect leaves the book flat with −4 still unapproved. No production adapter accepts a target-book request.

### Verifying a running revision

Compare the API and execution service startup fingerprints against the working files in the live portfolio panel. Unknown or mismatched fingerprints call for a deployment review. These fingerprints cover selected source files at startup. They cannot prove what each process has loaded. Confirm the installed dependency set and the [backup route](USER_MANUAL.md#store-backups-and-older-results-on-another-drive) separately.

Live scanner displays use final sizing receipts when available. The raw evaluation and the immutable decision payload remain available for audit. Historical rows without an evaluation identifier are paired only with a unique evaluation of the same strategy and asset in the preceding minute. A refusal without an unambiguous match remains visible independently. Older receipts can support a minimum-size explanation from recorded decimal quantities. Missing quantities and missing execution benchmarks remain unknown. Repeated checks do not establish a fill or a missed profit.

A failed netting read holds additions that depend on the affected exposure evidence until a fresh successful sweep. Check actual positions, open orders, protection and reconciliation before considering any change in exposure. A retry of an isolated strategy calculation cannot resubmit an order.

## Implementation trace

| Phase | Local evidence | Remaining release decision |
| --- | --- | --- |
| P0 | [Accounting and statement tests](../tests/test_portfolio_accounting.py), historical minimum comparison and the [entry inventory](portfolio-manager-plan.md#execution-inventory) | Obtain complete prospective source evidence. Historical gaps remain explicit. |
| P1a | [Probation](../tests/test_probation.py) and [sizing handoff](../tests/test_sizing_handoff.py) | Review the likely loss of participation before a strict release. |
| P1b | [Boundary, wallet, identity and protection tests](../tests/test_portfolio_order_bounds.py) with recording fakes | Verify actual venue semantics and the supported configuration under separate authorization. |
| P2 | [Capture, scope, ledger and migration tests](../tests/test_portfolio_observation.py) | Measure missing signals, clock quality and retention with a prospective source. |
| P3 | [Allocation invariants](../tests/test_portfolio_allocation.py) and scenario constraints | Review the capital basis and cost model for any candidate policy. |
| P4 | [API](../tests/test_portfolio_api.py), [frontend](../frontend/src/tests/portfolio.test.ts) and [browser](../frontend/e2e/portfolio.spec.ts) checks | Operator review of workflow and terminology. |
| P5 | [Causal replay](../tests/test_portfolio_replay.py), six independent paths and higher-cost reruns | Complete a valid forward comparison. No automatic production selection. |
| P6 | [Contention, interruption, proof and settlement tests](../tests/test_portfolio_reservations.py) | Production dispatch for the proposed manager stays unavailable. |
| P7 | [Local rehearsal](../forven/portfolio/rehearse.py), recovery and compatibility checks | Exact policy, installation, exclusive account ownership and explicit review are outstanding. |
| P8 | [Attribution and recovery tests](../tests/test_portfolio_targets.py) in isolation | Separate review before any adoption of consolidated execution. |


## Local verification

Use an isolated source copy with the Python test extra, frontend dependencies, a disposable home, separate data and results, no personal strategy files and no credentials. Set `FORVEN_ALLOW_MAINNET=0`. The exchange tests exercise mock clients and recorded responses. Keep unrelated applications and real profile paths out of the test environment. See [the repository guide](../AGENTS.md) and [packaged release checks](RELEASING.md).

### Reproduce the offline evidence

```sh
python -m forven.portfolio.rehearse
python -m forven.portfolio.benchmark
python scripts/benchmark_portfolio_history.py
python -m scripts.verify_portfolio_bounds
python scripts/release_recovery.py --working-tree --base v0.6.0
python scripts/release_recovery.py --working-tree --base v0.7.0
```

- Compare the first command's JSON with [the saved exercise](portfolio-manager-rehearsal.json). The pure model and installed wheel must produce the same result. Receipts include allocation quantities, modeled costs, timing and evidence gaps. A simulated fill has its own status. For example, A23 fills 80 of 125 DOGE on the first day. A known zero fill, a skipped entry and an unverified execution have different meanings. No order should be inferred from a missing report.
- The [independent allocation audit](../scripts/verify_portfolio_bounds.py) uses seed `20261223` and generates 3,000 batches across constrained, sequential and equal allocation. Each batch is checked both flat and with an existing ETH position and a pending order. It independently recomputes lot size, rounded stops, price risk, liquidity, stage limits, overlapping pools, signed exposure, margin, slots, daily room, drawdown room and stress limits. Each book is checked after shuffling arrival order. All 72,372 candidate decisions matched. The flat scenarios proposed 5,319 entries. With commitments, 1,624 were proposed and 24,339 were held. The fixtures deliberately include already breached limits. These counts are test coverage only.
- The [recovery check](../scripts/release_recovery.py) needs local history for the two older releases. By default the candidate is the committed revision. The optional `--working-tree` switch takes local package source and templates, excluding personal strategies, and runs them in temporary directories. This exercise used both starting versions. Each passed original, upgrade, independent restore, rollback and forward recovery. A restored candidate preserved 5,002 backtest results, four exact portfolio receipts and one unresolved synthetic claim with $100 reserved. The earlier application retained 5,001 backtest results on the prior snapshot. No second execution owner appeared.
- A separate four-minute exercise ran 29 iterations of the repository's simulation, history and SQLite checks alongside repeated portfolio rehearsals and idempotent receipt writes. The first and final restore checks passed. This cannot certify the uninterrupted 24-hour release test on an exact committed build.

### Local timing

The [allocator benchmark](../forven/portfolio/benchmark.py) starts after signals and inputs have been sealed. It includes evaluation, receipt preparation and a synchronous SQLite WAL commit. It excludes signal generation, market data acquisition, signing, transport, venue acknowledgement and protection. Each workload uses 32 batches of 68 signals. All 4,352 decisions matched after reopening the database and recomputing them.

| Synthetic workload | Proposed / evaluated | Median to commit | p95 to commit | Longest | Median write and commit | p95 write and commit |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Mixed assets | 736 / 2,176 | 42.862 ms | 59.855 ms | 70.555 ms | 3.993 ms | 14.472 ms |
| All competing for DOGE | 32 / 2,176 | 44.502 ms | 57.937 ms | 66.687 ms | 3.627 ms | 15.915 ms |

The [history benchmark](../scripts/benchmark_portfolio_history.py) uses 2,520 synthetic scans, 68 observations each and 20 rows per page. Each scan commits its own counts in the same transaction as its receipts. For the common filters the server adds those counts over the requested window and reads only the batches needed for that page. An older scan without counts triggers the original detail query. Strategy-specific lookups continue using the strategy index. All five result sets and their pagination tokens agreed.

| Median local query time over five reads | Individual receipts | With scan summaries |
| --- | ---: | ---: |
| First page of 171,360 observations | 1,132.719 ms | 15.643 ms |
| Second page | 1,095.594 ms | 15.888 ms |
| Filter by minimum cause | 1,011.895 ms | 14.474 ms |
| Latest day | 333.309 ms | 4.551 ms |
| One strategy | 14.061 ms | 14.302 ms |

These measurements describe one development machine. The temporary history database occupied about 325 MB with synthetic padding. Actual growth depends on activity, quote coverage and retention. Measure storage and write contention at the intended scan frequency before an installation. Never remove unresolved orders or the evidence required to reconstruct them to reduce database size.


### Regression and packaging results

These checks ran on Linux using Python 3.12.3 and Node.js 24.24.0 in local copies with disposable profiles. No live account, venue order or deployment was involved.

| Area | Result |
| --- | --- |
| Python suite | 14,033 passed, 10 skipped, three warnings in 571.86 seconds with three workers. |
| Static checks | Ruff passed for the backend, tests and affected verification scripts. Svelte reported zero errors and zero warnings. |
| Order contention and recovery | 31 selected cases passed in five separate processes with different Python hash seeds. The selection included duplicate submissions, leverage races, rate limits, signer contention, abrupt process death, stop updates and competing reservations. |
| Frontend tests | 1,514 tests passed across 143 files. |
| Chromium | All 60 source journeys and 61 packaged journeys passed. These totals include the same portfolio scenarios in both environments. The packaged suite also checks protected access. |
| Installed wheel | Resource, dependency and JSON checks passed. The wheel and source copy produced byte-identical synthetic reports. The temporary environment used existing local dependencies without downloading or updating packages. |
| Existing strategy parity | The bar and vectorized SMA paths agreed on all 492 windows across 196,253 fixture rows and 10,926 closed trades. The bundled data contain 72 gaps. This checks the existing backtest engine separately from portfolio execution. |
| Packaged startup and restart | 230 files and 35 pages served, five supported dynamic paths accepted and three unknown paths rejected. Both passes retained the same rehearsal identity. SQLite integrity and foreign keys passed. |

Three private strategy modules were absent by design. Six tests require PowerShell and one requires Windows junctions. Three workers each reported the same Discord dependency warning about Python's deprecated `audioop` module. An earlier run encountered one intermittent error in [concurrent archive status reading](../tests/test_archive_transfer.py). All 27 archive tests passed on the immediate rerun and both subsequent completed full suites passed. The archive reader was outside the portfolio changes and remains unchanged. A passing rerun cannot rule out recurrence.

An additional 40,000 synthetic lot calculations were checked against exact fractional arithmetic with seed 42. These included minimum and one-lot-below cases, stage scaling and competing unit, price-risk and notional limits. This was a supplemental local check. The repeatable end-to-end allocation exercise is described above.

The [installation check](../scripts/verify_release_install.py) used the control plane alone. It reported degraded health because the scheduler heartbeat was missing and the task-worker heartbeat was stale. Neither worker was started. The unverified book had no usable headroom. The rehearsal wrote no owners, reservations, strict intents, decisions or runs to the installed profile. An intentional independent workspace edit and database probe survived restart.

To review the real components in an isolated, disposable development copy, run `FORVEN_E2E_CAPTURE=1 npm run test:e2e -- portfolio.spec.ts` from `frontend` with the repository's test environment and Chromium available. The [browser tests](../frontend/e2e/portfolio.spec.ts) save local screenshots in Playwright's result directories. The screen dates and prices in the replay belong to a synthetic clock. The settings, quote and order examples do not describe a connected account.

