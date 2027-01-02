# Portfolio Manager implementation plan

**Reviewed design · 22 December 2026 · baseline `4781bd38` · no live authorization**

**Local implementation update · 23 December 2026 UTC** · See the [operator guide, verification results and remaining release gates](portfolio-manager-implementation.md) and [reproducible synthetic report](portfolio-manager-rehearsal.json). The plan below preserves the original review and baseline findings. The proposed allocator and asset targets remain isolated from live execution.

[Open the interactive desk prototype](portfolio-manager-preview.html) locally. It uses synthetic fixtures, has no connection to Forven and cannot send an order. The proposed modules, contracts, controls and release gates below are planning decisions. The prototype has no execution authority. A service started from this working tree can load uncommitted application code.

**Reading guide** · [How we judge performance](#how-we-judge-performance) · [Execution inventory](#execution-inventory) · [Sizing](#a2-allocate-dollars-at-risk) · [Recovery](#a4-persist-and-execute-safely) · [Operator screens](#operator-experience) · [Delivery sequence](#build-sequence-and-acceptance-gates) · [Acceptance examples](#acceptance-examples)

**Recommendation.** Begin with the strict sizing tests and capture of every candidate. The historical size increases are confirmed. The redesigned allocation policy still needs evidence that it can trade at meaningful frequency within the approved risk limits. Neither a smaller slot count nor a change to the capital reference has been validated. Keep the proposed allocator offline until it can enforce the final order price, account for all writers to the same wallet and replay signals without future data.

## Decision and scope

Make a single account-level allocator responsible for the risk of **new exposure**. Strategies supply eligible signals, validated sizing constraints and exit rules. The allocator compares competing signals against the same account snapshot, explains each decision and reserves capacity before execution. The kernel retains order authority and existing safety checks. The operator can always identify what is real, what was proposed and why they differ.

Deliver in two releases. **A** introduces strict sizing, portfolio decisions, replay, visual inspection and eventually controlled execution of individually attributed orders. **B** may consolidate execution by asset after proving attribution and recovery. A can ship without B. Combining orders introduces a distinct risk of losing information about fills, costs and stop ownership.

- Keep paper as the supported default. New installations start with no live allocation authority. Upgrades never opt an installation into a new live policy. No change to approvals, validation thresholds, held-back tests, account checks, authentication, manual confirmations, kill switches or reconciliation ownership.
- Preserve existing positions, order identifiers, protective orders, stops, targets, carry and historical results. No retroactive resizing, automatic liquidation, promotion, demotion or fabricated fill. A lower limit affects future risk increases. If current exposure exceeds it, hold additions and explain the overage.
- Separate the number of strategies being evaluated from permission to open and the size actually available. Idle strategies consume no risk. A skipped signal earns no probation credit. Shadow results cannot advance the ladder or alter real-money evidence.
- Scope A initially to the main shared wallet. Keep separate direction books isolated by account. Require equivalent coverage before enabling them. Treat unintegrated entry paths as unsupported in managed mode. Never redirect an unsupported request to another wallet or the legacy allocator. If another profile, host or third-party trader can spend from the same wallet, local SQLite cannot serialize those writers. Require exclusive execution ownership and continuous reconciliation for the pilot. Hold additions on unexpected venue activity.
- No autonomous model or research agent can change a risk limit, authorize an entry, send an order or repair a discrepancy. All rules are deterministic and versioned.

## Why the design changes

The December 1–22 UTC ledger review through the screenshot included 126 filled live entries across 62 strategies. All 126 had a minimum-order increase and 85 exceeded their calculated full-size quantity. Mean estimated initial stop loss was about $0.118 at the requested probation quantity and $0.581 at the filled quantity, using identical entry fills and initial stops. These are potential price losses per entry, before costs. They do not measure realized P&L, simultaneous exposure or all candidate signals. Under the same sizing inputs strict enforcement alone would have skipped every one of these entries. Historical coverage must therefore be measured before deployment.

**Reproduction scope.** Read-only check of `trades` with `execution_type='live'`, status OPEN or CLOSED, and `2026-12-01 00:00 ≤ opened_at < 2026-12-22 21:22 UTC`. All 126 had a recorded fill, 25% stage, pre-increase `probation.probation_units` and matching recorded and filled size. Count increases from `probation.raised_to_minimum_usd`, independently test pre-increase units × `sizing_reference_price` against $10, and compare filled units with pre-increase units divided by 0.25. Compute both means as units × absolute distance from `fill_entry_price` to `sizing_stop_price`. Future partial closes can change row size. Preserve the original filled quantity in a sanitized fixture. Flag missing inputs separately.

| Current owner | Finding | Change to plan for |
| --- | --- | --- |
| [Slot planner](../forven/netting_shadow.py#L149) and [capacity](../forven/live_netting.py#L1985) | Capital cap uses equity, leverage and smallest probation fraction. Actual strategy deployment can be much smaller. Slot consumption follows the badge. | Preserve historical occupancy for comparison. Remove slot count from the new capital base. Keep every existing admission check until its replacement is explicitly reviewed. |
| [Sizing](../forven/strategies/sizing.py#L261) and [scanner](../forven/scanner.py#L6746) | Risk per stop already exists for fraction and ATR modes. The batch allocator works within one strategy. | Preserve execution profiles. Add a second, portfolio-wide decision across strategies. |
| [Minimum rule](../forven/probation_rules.py#L367) and scanner [legacy](../forven/scanner.py#L5703) / [kernel](../forven/scanner.py#L8294) | A per-trade account limit permits increasing a smaller probation request. | Make every bound monotonic. A minimum can make a proposed entry infeasible. It can never increase units. |
| [Exposure](../forven/exchange/risk.py#L1052) and [correlation](../forven/portfolio_correlation.py#L139) | The portfolio already has stop, notional, group and rolling correlation checks. A failed trade read can look empty. Signed exposures can cancel. | Retain checks, make unavailable evidence explicit, add gross and stressed loss views and count pending risk. |
| [Live netting](../forven/live_netting.py#L867) and [existing shadow](../forven/netting_shadow.py#L489) | Individual orders are netted on the venue. Strategy stops run locally. Existing shadow reads paper trades. | Reuse reconciliation and protection. Capture candidates before any live selection. Give the new simulator a separate ledger. |
| [Probation](../forven/probation.py#L227) and [admission](../forven/exchange/risk.py#L1702) | The allocation hook currently returns no refusal when shared netting is enabled. It cannot certify executable size. | Keep all evidence gates. At a size review, check that the candidate has an authorized policy envelope. Re-evaluate actual constraints on each entry. A lack of capacity never changes the stage by itself. |

## How we judge performance

**Success means more net dollars from a repeatable source of returns at the same approved risk, with reliable exits and explainable results.** Keep three questions separate. Did the signals have value before execution costs? Did allocation improve the mix of exposures? Did the execution engine preserve that value? A change can help one and harm another. A period of positive wallet P&L alone cannot identify which part worked.

### First establish the accounting baseline

On 22 December 2026 the rolling 30-day [fleet calculation](../forven/api_domains/live_fleet.py#L582) and [attribution report](../forven/live_attribution.py#L413) covered the same 142 closed live trades. A read-only comparison used 22 November 22:19:55 through 22 December 22:19:55 UTC. This close-date population differs from the earlier 126-entry sizing review.

| Evidence for each close | Closes | Positive on desk | Desk net | Net with matched venue costs |
| --- | ---: | ---: | ---: | ---: |
| Matched receipt | 20 | 1 | −$6.56 | −$6.54 |
| No stored receipt | 114 | 45 | +$15.85 | Unknown |
| Receipt no longer matches the evidence | 6 | 0 | −$2.73 | Unknown |
| Unsettled carry flagged | 2 | 1 | +$0.37 | Unknown |
| Total | 142 | 47 | +$6.93 | Incomplete |

The matched set covers 14.1% of closes and omits 46 of the desk's 47 winners. It cannot represent the whole population. The small difference on matched trades does not establish accuracy elsewhere. Treat neither total as the wallet's reconciled return. The fleet uses [ledger-based costs](../forven/trade_accounting.py#L4). The stricter report rechecks [stored receipts](../forven/probation_costs.py#L151). The existing [cost sweep](../forven/probation_costs.py#L405) selects active or paused probation strategies. A performance audit needs all closed trades, including those of demoted, graduated and archived strategies. Investigate missing history and changed evidence separately. Never restore a receipt solely because an older copy existed.

**P0 deliverable.** Build a read-only reconciliation report by network, wallet, trade and UTC window. Compare starting and ending marked wallet equity, net external cash flows, realized fills, change in unrealized P&L, fees, rebates, funding, settlements and other explicitly identified adjustments. Use the same cutoff, include carry and open positions, deduplicate fills, and eliminate transfers between wallets inside the same scope. Track the unexplained residual to documented venue precision. Report coverage by trade count, notional, risk, strategy family, stage at the time and apparent winners versus losers. Keep unknown, modeled and verified costs separate. Account-level reconciliation and per-strategy attribution must each pass their own checks.

Historical gaps may be irrecoverable. Freeze a prospective measurement window with complete capture rather than silently excluding missing observations or indefinitely blocking offline research. For the pilot evidence window require every closed trade to have a documented outcome, every cash movement to reconcile and all costs used for ranking to be verified. Hold affected decisions when those conditions fail. Never let a portfolio report mutate the probation record.

### Measure execution against a decision that could actually have been traded

P2 must capture the first actionable quote and time when a signal is known, the decision and order-arrival quotes, bid/ask and available depth, submission, acknowledgement, fill events, cancels, exit trigger, exit fill and time to verified protection. Preserve event time, local receive time, monotonic duration, clock uncertainty and quote age. A bar close before the signal was available is a diagnostic reference. An order's worst permitted price is a risk bound. Neither is the price the system should assume was available for execution.

Use [implementation shortfall](https://www.cfainstitute.org/insights/professional-learning/refresher-readings/2026/trade-strategy-execution) to compare an approved decision with its execution. For a linear instrument, let s be +1 for a buy or −1 for a sell, D the decision mid, A the arrival mid and H the predeclared end-of-execution benchmark. Use actual fill prices F and sizes q. Positive amounts are costs.

```text
delay cost        = s × filled_units × (A − D)
fill cost         = s × sum(q × (F − A))
unfilled cost     = s × (approved_units − filled_units) × (H − D)
order shortfall   = delay cost + fill cost + unfilled cost + fees less rebates
```

Evaluate buys, sells and exits separately. Report dollars and basis points of approved decision notional, including zero-fill decisions. Show allocation skips separately from unfilled approved orders. Mark missing benchmarks unknown. Funding belongs in holding economics. Actual fill P&L already contains spread and slippage, so never deduct shortfall again. Report post-fill signed price changes at predeclared horizons to detect adverse selection, queue delay, rejection rate, and median and tail execution times by asset, volatility, side, order size and exit urgency.

**Execution fixture.** Buy 10 at a decision mid of $100. Arrival mid is $100.10. Six fill at $100.20, four remain unfilled at a $100.50 benchmark, and fees are $0.30. Delay costs $0.60, fills cost $0.60, missed quantity costs $2.00 and total shortfall is $3.50 or 35 basis points. Reverse side and price changes to test sign symmetry. A favorable missed move must produce a negative opportunity cost.

### Decide which improvements earn deployment

| Controlled comparison | Hold fixed | Measure |
| --- | --- | --- |
| Signal quality | Same causal universe, horizon, reference risk and realistic tradability | Gross and net expectancy, break-even cost in basis points, uncertainty and dependence on a few instruments or days. Include a no-trade alternative. |
| Allocation quality | Identical candidate stream and execution model, same account and loss ceilings | Net daily P&L difference against strict sizing and simple equal risk, downside tails, drawdown, concentration, skipped opportunities and time invested. Confirm again with independent position paths. |
| Execution quality | Same approved intents, units, decision timestamps, expiry and risk | All-in shortfall and net dollars for immediate execution versus tighter protected IOC limits or eligible passive entries. Account for missed fills and adverse selection. Never slow or weaken protective exits to improve fee statistics. |
| Operational reliability | Same injected failures and market shocks | Duplicate sends, unexpected exposure, loss of protection, stale-data decisions, recovery duration and unresolved account differences. Safety failures veto deployment regardless of returns. |

Start with the existing [paper maker comparison](../forven/maker_shadow.py#L156) only as an exploratory screen. A candle crossing a limit cannot establish queue position, partial fill probability or a cancellation race. Require timestamped quote and trade replay, conservative fill assumptions and forward shadow calibration before judging a new execution policy. Use observed account [fees](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees) and actual [order semantics](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/order-types). Compare benefits in dollars at this wallet's actual order sizes before building more complex routing.

**P5 decision rule.** Predeclare one primary challenger and the simplest feasible benchmark, evaluation window, minimum useful improvement after incremental operating costs, adverse-cost scenarios and acceptable risk limits. Use paired daily net results with identical external flows and starting capital, including flat days. Resample contiguous blocks long enough to preserve overlapping holdings and clustered signals. Report effective independent observations. A proposed research standard is a one-sided 95% lower confidence bound above the minimum useful improvement, positive net expectancy against cash, all safety gates passed and no breach of the predeclared risk tolerances. Adjust for repeated comparisons, retain failed trials and reserve fresh forward evidence after any redesign. [Selection bias can inflate backtest performance](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2460551). A short, concentrated or inconclusive sample stays in shadow. An incumbent that loses less than another losing system is insufficient.

**P7 decision rule.** Simulation may justify an explicitly approved, limited pilot. Shadow cannot prove real queue priority, market impact or fill quality. Freeze pilot limits, stop conditions, minimum observation coverage, review dates and the rollback owner first. Compare actual fills with predictions and report model error. Stop additions for unexplained account differences, protection loss, missing evidence or predeclared degradation. Retain exit management. Require a new review before expanding capital. Claim external leadership only with independently reproducible comparisons on equivalent mandates, venues, order sizes, time periods and constraints.

## Execution inventory

Use this inventory for P0. Enforce ownership **before the first venue side effect**, including leverage changes. A guard only inside the scanner cannot cover the wallet. Exercise each row through its public entry point with a recording fake venue.

| Source and boundary | Required behavior for A | Negative test |
| --- | --- | --- |
| [Live dispatch](../forven/scanner.py#L10077), [kernel open](../forven/scanner.py#L8003), [legacy sizing](../forven/scanner.py#L5411) | Collect a typed intent before sizing and preserve exit processing. In managed mode either supported path must consume the same reservation at dispatch. | A declined or unsupported kernel entry cannot fall through to legacy execution. |
| [Structured intent](../forven/scanner.py#L1268), [registered position check](../forven/scanner.py#L1162) and [direct send](../forven/scanner.py#L4166) | Resolve the original decision from durable state. A registered position or mirror-sizing flag alone does not authorize a send. | Replay a trade ID with altered units, side, stop, account or authorization. No leverage call or order. |
| [Manual open](../forven/api_domains/paper_control.py#L889), [flip](../forven/api_domains/paper_control.py#L1481), [protective edit](../forven/api_domains/paper_control.py#L1270) | Manual opens send directly. Require a stable request ID and unchanged confirmed terms. Preflight a flip before closing, retain the original risk through close confirmation and run fresh authorization for the new leg. A wider stop requires incremental capacity before replacing protection. | If reversal preflight fails, do not close. If terms change after confirmed close, remain flat and explain. Never silently resize a manual request. |
| [Bot orders](../forven/bot_factory/live_exec.py#L338) | Bind to the approved bot mandate, wall-clock expiry and the same wallet ledger. Hold new bot orders until this path is integrated. | Parallel bot and scanner attempts cannot spend the same available amount. Existing bot exits still work. |
| [Order smoke](../forven/trading_smoke.py#L405), [testnet harness](../forven/testnet_harness.py#L259), [lab dispatch](../forven/lab_intent_dispatch.py#L307) | Block active mainnet smoke on a managed account. Assert the resolved network for harnesses. Lab dispatch here writes paper rows. Keep it isolated. | A requested testnet flag resolving to mainnet cannot place an order through a diagnostic. |
| [Mark exits](../forven/mark_watcher.py#L250), [netting closes](../forven/live_netting.py#L1017), [carry](../forven/live_netting.py#L1671) and [operator repair](../forven/live_netting.py#L1814) | Preserve dedicated close authority. A valid exit can cross zero on the venue when opposing legs offset. Verify against the closing leg and surviving exposure. Keep explicit operator repair separate and invalidate pending plans on any repair. | A technical entry hold cannot trap a protected exit. No new strategy exposure may be smuggled into a close or automatic mismatch repair. |

Inventory imports and direct adapter calls again before P7, including additional venues, mirror and CLI paths. An unclassified writer on the managed wallet blocks activation. Keep paper-only and separate-venue tests isolated.

## Invariants that block release

1. Every risk-increasing order has one authorized account, one unexpired decision and one durable reservation. All three bind to the same intent, policy revision, approved execution contract and allowed maximum quantity. The same intent cannot spend twice across workers or restarts.
2. For the same snapshot, each sizing step can maintain or reduce permitted units. Apply the probation multiplier once. The final rounded quantity is at most the authorized quantity. A venue rejection cannot authorize a larger retry.
3. A valid empty book has a successful read and zero positions. A failed, incomplete, stale or inconsistent book has unknown capacity. Hold new exposure, retain existing protective actions, expose the exact cause and require fresh reconciliation.
4. Reserve risk and margin for working orders, pending acknowledgements, uncertain fills and residual carry. Count a pending trade and the reservation for that same order once. An unconfirmed exit frees no capacity.
5. Exits, cancellations, stop maintenance, emergency halt and reconciliation continue independently of the entry queue, UI, analytics, replay and allocator availability. Preserve existing authorization and safeguards on each. A flip has separate exit and new-entry decisions. A stop adjustment that increases risk needs a fresh bound.
6. Strategy intent, simulated execution, actual venue fills and attributed P&L remain distinct. Only reconciled live evidence flows to existing probation rules. Unavailable costs stay unknown.
7. Keep two exposure views. Gross strategy loss to stops measures overlapping obligations. Signed exchange exposure includes actual holdings, carry and orders. A net-flat coin can still carry strategy risk. Never credit the same offset twice.

## A. Decision model

```text
 Eligible scanner signals       Confirmed manual / bot requests
             └──────────────┬─────────────────────┘
                     Frozen account view ← fills, carry, pending, policy
                            ↓
                Risk bounds and competition ────→ Skip or hold + reason
                            ↓
                 Immutable decision record ────→ Desk / Risk / audit
                   ↙                 ↘
       Shadow & replay           Authorized live owner only
       Isolated simulator        Reserve → recheck → kernel → venue
                 ↓                                 ↓
       Comparison report         Reconcile → adjust exposure → receipt

 Existing protection, exits and emergency controls run independently.
```

### A1. Collect and freeze a complete batch

Proposed package `forven/portfolio/` contains typed immutable models, pure calculations and small persistence adapters. Use absolute imports and typed signatures. Call the same decision function from tests, replay, paper experiments, shadow and managed execution.

| Model | Required content |
| --- | --- |
| `PortfolioSnapshot` | Account/network/book identity, UTC event and observation times, equity, start-of-day equity, high-water mark, daily halt, effective limits, freshness per source, marks, precision, reserved capacity, open legs, exchange positions, carry, pending operations, reconciliation and protection evidence. |
| `EntryIntent` | Stable source event ID, strategy and approved result revision, asset, interval, bar close and first-known time, direction, order type, entry reference, stop, target, size mode, requested full units, leverage, stage permission, evidence cutoff, expiry, account and source lane. |
| `PolicySnapshot` | Immutable revision, effective time, currency, scope, validated capital basis, risk budgets, cost model, correlation window and fallback, concentration groups, ranking rule, freshness limits, drawdown rule and operator approval record. |
| `AllocationDecision` | Intent, batch and snapshot IDs, mode, requested full and stage units, cost and risk breakdown, caps before and after, rank and competing IDs, reason codes, approved units, target and expected delta, expiry, policy and engine versions. |

1. Split signal preparation from entry side effects. The [live lane](../forven/scanner.py#L10508) dispatches [serially](../forven/scanner.py#L9872). It already obtains a [slot slice](../forven/scanner.py#L8899) before opening. Extract a side-effect-free intent builder from the kernel and legacy paths. Record raw signal, frozen profile, original stop geometry, sizing inputs and gate result before any allocation-dependent filter. Compute the incumbent result separately. A post-trade log or a list of existing paper positions misses declined signals.
2. For each live scan pass, freeze the expected roster for the wallet and bar-close epoch. Each member reports one of candidates, no signal, ineligible with reason, or evaluation failure. Execute due exits and protection immediately. Seal one batch when all members report or the deadline expires. Missing members or computation failures hold affected additions, while an explicit no-signal is complete. Never wait for unrelated pooled paper work. Expire late intents and never backfill a missed live entry.
3. Snapshot open trades, confirmed fills, pending orders, settings and roster at a consistent revision. Check independent exchange observation timestamps and sequence. A change to risk, protection, account, policy or contract invalidates the plan. Manual and bot requests use the same reservation coordinator and cannot jump capacity limits. Recompute the existing same-strategy and multi-leg upper bound using each experiment's approved capital reference.
4. Use a deterministic order independent of worker completion. Keep stable source IDs across retry. A replacement policy may re-evaluate an unsubmitted intent but cannot create a second execution identity.

**Transition contract.** In strict mode leave incumbent sizing and [slot admission](../forven/exchange/risk.py#L2409) intact and remove increases. In shadow, record the incumbent slot result as a comparator. Only after an authorized integration change may managed mode replace the slot capital base. Keep slot admission as an additional veto for the first pilot, report its binding skips separately and include it in the replay arm representing that pilot. Preserve the coin mismatch check, duplicate guard and all other `can_open` checks. Retiring the slot veto requires a separate parity test and operator decision. Never label a slot-constrained pilot as unrestricted.

### A2. Allocate dollars at risk

Define a per-strategy full-size capital reference in the proposed policy, independent of active slot count. Derive full units using the approved execution profile on that reference. Preserve fixed-dollar, fractional, ATR, Kelly, full, leverage and multi-leg semantics. A missing approved reference blocks live use. Changing the reference or execution assumptions requires normal revalidation and approval. Do not silently substitute total wallet equity. During observation, capture the original reference alongside the proposed one.

For the first replay, compare the existing reference with a fixed policy envelope per strategy tier. Express the latter as the lower of a reviewed dollar ceiling and a reviewed fraction of reconciled wallet equity. Calibrate those inputs on development data only. For a 1% fractional-risk contract, a hypothetical $320 reference implies at most $3.20 full stop risk before costs, then $0.80 at quarter size. This is a computational reference, never a cash reservation. Commit actual risk and margin only after portfolio competition. Never derive the envelope by working backwards from a venue minimum. If independent evaluation cannot support an executable policy, keep that strategy in paper or hold new entries.

Use dollar amounts internally for budgets and explicit normalized fractions for percentages. Convert input percentages once. Use decimal venue increments for executable quantities. Store source precision and round risk conservatively. For linear contracts, an initial implementation is

```text
loss_per_unit = abs(worst_entry_price - rounded_protective_stop)
              + conservative_entry_and_exit_cost_per_unit
              + exit_slippage_allowance_per_unit + funding_allowance_per_unit
stage_units_cap = validated_full_units × authorized_stage_fraction
stage_risk_cap  = approved_full_trade_risk_usd × authorized_stage_fraction
risk_allowance  = min(stage_risk_cap, per_order_room, total_room, stage_pool_room,
                      asset_room, direction_room, cluster_room, stress_room,
                      remaining_daily_room, remaining_drawdown_room)
raw_units = min(stage_units_cap, risk_allowance / loss_per_unit,
                strategy_ceiling_units, margin_units, liquidity_units)
units = floor_to_venue_step(raw_units)
```

- Apply the same stage fraction to independent full-size bounds. Never multiply an already reduced result again. A 25% stage can spend at most one quarter of the approved full-size risk **and** units. Never increase a small request to use available budget.
- **Bind the price used for sizing to the actual order.** The [current adapter](../forven/exchange/hyperliquid.py#L1575) reads a fresh mid, rounds quantity down and constructs an immediate-or-cancel (IOC) order with a tick-rounded limit at 1.02 × mid for buys or 0.98 × mid for sells. That is a local implementation choice. A cost estimate at the earlier scanner mark cannot enforce the risk bound. Record the approved worst entry price, side, maximum quantity, metadata revision and expiry. At the final send boundary require the serialized buy limit to be no higher, or the sell limit no lower, than approved. Otherwise abort before submission and replan. An unmodified adapter that cannot enforce the bound blocks managed execution.
- Round the protective price before sizing. Check positive, finite values, valid stop side and liquidation geometry at current and adverse prices. Use the effective shared-coin leverage, including earlier legs. Account for the adverse entry move once. Model remaining fees, exit slippage and funding separately. Reprice nonlinear costs, tick and margin at final quantity. Refuse unknown or stale precision in managed mode, even if a legacy [static fallback](../forven/exchange/hyperliquid.py#L1367) exists.
- Check minimum notional using the serialized order and applicable venue rules. Compute the smallest qualifying lot by rounding the minimum quantity **up for explanation only**. Floor approved quantities. Compare against exposure and margin limits using the conservative upper valuation for shorts as well as longs. A sell limit below the mid bounds adverse stop loss but does not cap favorable fill notional. Reserve a separately approved valuation buffer and handle any actual overage as an incident. Keep reduce-only exits on the existing close and carry path. See the venue's [order errors](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/error-responses) and [precision rules](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/tick-and-lot-size).
- For a new policy, compute account headroom from the effective loss thresholds and current marked equity. Subtract outstanding adverse **mark-to-stop** loss, pending loss and cost reserves once. Do not subtract already marked losses again. Preserve the independent existing entry-to-stop budget. Treat locked profits conservatively. Daily reset and high-water semantics come from the risk owner. A halt always wins.
- Cap gross same-direction and correlated loss as well as signed notional. Re-evaluate the entire candidate set after rounding, including a scenario where offsets exit first. Measure gap-through-stop, degraded local watcher and venue disaster-stop scenarios separately. A stop estimate never guarantees a fill price.
- Missing or stale correlations use a reviewed gross bound with no offset credit or hold the addition. Assuming correlation +1 can understate risk when directions oppose. Apply all existing account, leverage, liquidity, group and strategy ceilings at order time.

**Worked fixture A17.** A short at a $2.00 mid with a $2.18 stop and $0.004 per unit in other costs looks like $0.184 risk per unit at the mid. The adverse sell limit is $1.96. At that price the modeled loss becomes $0.224 per unit. The $3.20 full risk allowance at 25% gives $0.80. With a 0.1 lot step, the ceiling is 3.5 units, or $6.86 at the limit. A $10 minimum at that limit requires 5.2 units, implying $1.1648 of risk. Skip with `below_minimum` and create no reservation. The $8.60 mid-only estimate is a diagnostic comparison.

**Headroom arithmetic.** Let E be current marked equity, D the effective daily equity floor and H the drawdown equity floor from the same risk revision. For each open leg, adverse loss from now is `max(0, side × (mark − stop)) × units` with long +1 and short −1. Include remaining costs once. A breached stop with a pending exit requires an execution bound or a hold. Sum these losses, uncertain residuals and pending-entry loss as R. Daily room is `max(0, E − D − R)`, drawdown room is `max(0, E − H − R)`. Intersect both with the existing entry-to-stop budget. Never add the two rooms or deduct marked losses twice. Every limit is checked before display rounding.

### A3. Decide which signals compete

Start with a reproducible equal-risk baseline. Group synchronized signals by account, direction and asset, then by shared strategy family and correlated exposure. Cap each group before distributing remainder. Exact duplicate source events are idempotent. Distinct strategies remain traceable even when their economic exposure is similar.

- Compute an individual ceiling for each intent before competition. Remove standalone infeasible requests first. For the remaining intents increase allocated dollars equally until a request hits its ceiling or a pool fills. For each pool divide residual dollars by the count of still-active members. Advance by the smallest of these increments and the remaining individual ceilings. Freeze satisfied requests and all members of saturated pools. A candidate consumes each applicable pool simultaneously, once per pool.
- Convert provisional dollars to legal lots and reprice. If a split makes several members of a shared pool too small, remove the lowest-priority infeasible member in that pool and rerun from the original unspent snapshot. Resolve simultaneous conflicts by stable pool ID and record every exclusion. Never raise a quantity to the minimum. Leave rounding dust unspent for the first version. Recheck nonlinear, signed and stress constraints after rounding. If a violation remains, remove the lowest-priority contributing candidate and recompute, or hold when attribution is ambiguous. Bound removals by cohort size.
- No order may rely on another pending fill to offset it. Check every possible subset of fills conservatively. For each signed linear exposure, test existing exposure plus all positive contributions and existing exposure plus all negative contributions separately. Include working orders. Test long-only and short-only execution, partial fills and removal of a hedge. Hold on unbounded nonlinear cases. Store the binding scenario.
- Baseline tie order uses earliest eligible event time then stable intent ID. Measure starvation by strategy, asset and stop width. Never allow thread scheduling or arrival latency to choose winners.
- Evaluate a separate challenger using point-in-time, cost-adjusted evidence, uncertainty and incremental diversification. Record feature contributions, missing values, evidence age and competitor IDs. Require a frozen rule and independent evaluation before it can replace the baseline. Avoid prioritizing candidates purely by recent winners or treating unverified samples as zero returns.
- Test optional drawdown scaling with hysteresis and gradual recovery in simulation. Drawdown can only reduce available budget. Recompute from confirmed account state after restarts. Never let a multiplier reopen a halted account.
- Keep budget percentages, capital references, cluster definitions, ranking weights and timeouts as versioned research inputs until approved. The mockup values are examples. No implied live defaults.

### A4. Persist and execute safely

Register an additive, idempotent SQLite migration in [migrations.py](../forven/migrations.py) through the existing [db.py](../forven/db.py) startup path. Keep policy, decisions and operational state separate from strategy configuration. Scope all identifiers by profile, network, account and mode. Never put credentials or raw wallet identifiers into receipts.

| Table | Purpose and access |
| --- | --- |
| `portfolio_policies` | Append-only policy revisions, parent revision, validated parameters, operator action, effective time and rollback compatibility. |
| `portfolio_batches` | Snapshot revision, policy, data timestamps, expected/received count, input manifest, status and computation time. Index by scope and decision time. |
| `portfolio_inputs` | Immutable normalized snapshots and intents, exact price/lot inputs, contract and cost versions, roster and missingness. Preserve what was observed even when a strategy later changes. A manifest pointing at mutable rows is insufficient for replay. |
| `portfolio_decisions` | One immutable evaluation per batch and intent, structured reason and bounds, links to comparison decision and evidence. Index by strategy, asset, outcome and cursor. |
| `portfolio_reservations` | Stable execution identity, state version, risk, margin, quantity, expiry, assigned trade and client order IDs. Enforce one active claim and durable submitted identity across policy changes. |
| `portfolio_events` | Append-only state transitions, deduplicated venue fills, cost revisions, operator changes and reconciliation events. Store separate simulation references. No FK deletion cascade into live trades. |

**One authority for each fact.** The existing trade ledger owns actual fills, [registration](../forven/exchange/risk.py#L2459) projects positions for existing gates, and the new reservations cover work not yet represented by confirmed fills. Keep these linked by immutable trade and intent IDs. Never add the full provisional OPEN row to its own reservation. Import existing OPEN trades as incumbent exposure, with unknown authorization linked to a review hold. Do not invent a reservation or rescale them.

1. **Claim capacity.** Build the proposal outside the lock. Under a short `BEGIN IMMEDIATE`, compare the account generation, decision expiry, policy and affected trade/claim versions. Include all other reservations, persist decisions and atomically claim the approved quantities. Increment the generation. A racing writer must replan or hold. Never call a venue, wait on a worker or run the full optimizer under a write lock.
2. **Bind the trade.** [Trade insertion](../forven/scanner.py#L4893) and registration currently obtain separate connections. Introduce connection-aware internal writers to link the provisional trade, risk registration and reservation in one transaction, keeping public wrappers for existing callers. Preserve trade ID allocation, duplicate protection, registration locking order and [queued intent claims](../tests/test_live_entry_retries.py). A crash between capacity claim and trade binding leaves an unsent reservation only. A legacy unmatched pending row is uncertain until reconciled.
3. **Fence dispatch.** Store an incrementing owner generation. Only the current owner may atomically transition a still-authorized reservation to sending. Persist the trade ID, client order ID, exact payload bounds and send attempt before I/O. Recheck after leverage changes and at the final send boundary. A lease timeout cannot transfer the right to resend. A stale worker must be quiescent before owner takeover. With ambiguous ownership, hold entries.
4. **Account for each result.** Deduplicate fill events using venue, network, account and fill identity, including multiple fills for the same order. Apply cumulative filled units and release only a proven unfilled remainder in one local transaction. Check the updated generation before the next send. Batch siblings may proceed after their own expected reservations if all limits still pass. Unrelated state changes invalidate remaining plans.

Use a stable business identity across live policy changes, repeated scans, restarts and strict-to-managed switches. For scanner orders use wallet, strategy, asset, side, timeframe, source bar and stable leg/event ordinal. A changed contract invalidates permission without creating a fresh event. For manual and bot requests bind a durable request ID to the payload. Reject ID reuse with changed terms. Enforce uniqueness in SQLite for the live execution identity across all live modes, trade bindings and client IDs. Shadow runs are keyed separately by run ID and cannot claim live capacity.

```text
evaluated → skipped | held | proposed
proposed → reserved → bound → sending → acknowledged | partial | filled | refused
reserved / bound → expired or cancelled only when provably unsent
sending / acknowledged / partial → unknown → reconciliation
partial → further fill | verified remainder cancellation | unknown
verified filled quantity → open exposure → protected → managed by exit owner
```

- Shadow terminates at a proposal, skip or hold. Simulated fills live in a different namespace with no order client. An entry without the matching reservation is refused in managed mode.
- Immediately before sending, recheck current account, policy, gate permission, clock, price, protection and risk. If invalid, release only a provably unsent claim. Revalidate protective and risk bounds on actual fills. Move filled quantity into exposure and keep the unfilled remainder reserved while working. Ensure no transient gap or double debit.
- Reuse [receipt parsing](../forven/execution_results.py#L101) and [entry confirmation](../forven/trade_state.py#L79). Direct fills can arrive without an intermediate acknowledgement. A timeout, missing ID, partial response, or [unknown order status](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint) retains unaccounted capacity. Absence from open orders or a flat net position alone cannot prove no fill. Match by account, client and venue order identifiers, fills and expected position. Never automatically resend on ambiguous evidence. An IOC partial fill needs terminal evidence for the unfilled remainder. Recover unresolved claims before permitting new exposure after restart.
- An overfill, excess slippage, missing stop receipt or unexplained position raises an incident. Keep real exposure visible, inhibit further risk and invoke existing protection/reconciliation procedures. Never send an unapproved correction.
- Retain unresolved events and the full chain supporting open positions and lifecycle decisions. Bound optional analytics retention separately. Profile disk growth and query time. A write failure must not silently enable fallback trading.

## B. Execution by asset, contingent on a separate review

Release A computes the proposed signed target per wallet and coin for explanation and stress testing. It continues to submit attributable, individually feasible orders using existing protections. No batching to manufacture minimum-size eligibility. Compare the venue position with the **current confirmed book** via [expected_position](../forven/live_netting.py#L602), including carry and already executed closes exactly once. A difference from a future target is normal. Only unexplained differences from current exchange truth trigger reconciliation. Never automatically trade a mismatch.

Release B must first demonstrate the following in a simulation using the existing [netting](live-netting.md) and [accounting](../forven/trade_accounting.py) semantics.

1. Establish the reconciled starting position from signed strategy units, outstanding carry and confirmed fills. Match venue position within the actual lot tolerance. Derive target from surviving legs plus approved changes. Account for working quantities exactly once. Do not reopen an exited leg from a stale target.
2. Partition reductions, flattening, reversals and increases. Process urgent exits immediately. Revalidate any new opening remainder after a zero crossing. Keep the mark watcher, scanner exit fallback, emergency paths and replacement-before-cancel disaster stop intact.
3. Predeclare the allocation rule for same-side partial fills, including deterministic lot remainders. Conserve signed units, price-weighted value, fees and funding. Every venue fill ID is consumed once. Internal opposing offsets cannot generate fictional trades, verified returns or probation credit. If unresolved, retain individually attributed execution.
4. Exercise one leg stopping out while another remains, opposing legs with zero net venue size, a close below minimum, carry settlement, disconnect during reversal, stop firing during replacement and operator reconciliation. Rebuild the same balances and trade IDs from events after restart.
5. Require separate execution-contract review, cost evidence compatibility, realistic replay and explicit activation. Keep B off if the venue or ledger cannot demonstrate attribution. No automatic conversion of open A positions.

## Operator experience

### One answer to each question

| Operator question | Surface and implementation | Required content |
| --- | --- | --- |
| Can I trust the result? | Risk → Portfolio → Performance | Wallet P&L after external flows, ledger P&L, verified subset, excluded count, unexplained residual and evidence age. Select a gap to open the affected trades. Separate signal, allocation and execution effects. Display shortfall, fill coverage and downside with uncertainty. Suppress ranking when evidence is incomplete. |
| Can new exposure open? | [Live trades desk](../frontend/src/lib/components/trading/desk/TradingDesk.svelte), beside `DeskStatusLine` | Paper, observing, shadow, managed or entries held. Name the actual execution owner and wallet. Show reconciliation, data age and binding constraint. Keep emergency controls visible. |
| How much risk is committed? | `DeskAccountStrip` and new `PortfolioBudgetStrip.svelte` | Open plus reserved against limit, remaining headroom and binding sublimit. Show probation separately as a subset. Explain gross, net, margin and stop risk. Preserve existing equity, daily loss and drawdown metrics. |
| Why did a signal trade or skip? | `DeskWhyPanel` and linked `AllocationReceipt.svelte` | Time, strategy, stage at entry, requested and approved units, full risk, stage risk, binding rule, minimum executable amount, rank, final state and trade/fill link. Distinguish waiting for a signal, a safety hold, a measured rejection and pending acknowledgement. |
| Are we concentrated? | [Risk page](../frontend/src/routes/risk/+page.svelte) and `ExposureBreakdown.svelte` | Bars for long and short risk by asset, cluster, direction and stage. Select a row for strategy legs, net venue units, carry, coverage, stale marks, disaster stop and adverse scenarios. Never stack net notional on top of gross risk. |
| What changed since the last batch? | `DecisionFeed.svelte` linked from `DeskAttention` and Risk | Decision time, source, outcome counts, binding rule, changed policy and previous decision link. Filter by mode, wallet, stage, coin, family, reason and time. Preserve filters and selection in the URL. |
| Can this strategy use its entitlement? | `DeskProbation`, `ProbationPanel` and strategy detail | Entitlement, full reference, executable risk, actual last fill, skipped count, cost verification and next permitted action. A temporary capital skip is separate from a failed strategy. |
| Does the proposal improve anything? | Risk → Portfolio → Replay and shadow | Compare identical windows and eligible universes. Show risk, fills, skips, turnover, cost, concentration and drawdown with denominators, missing intervals and sensitivity. Link each aggregate back to individual decisions. |
| What happens if I change a limit? | Risk → Portfolio → Policy review | Read-only active revision and a separate hypothetical draft. Show old/new units and affected signals, over-budget positions, expected skips, unchanged protections and authority. No activation control in the prototype. |

**Layout.** Keep the desk focused on monitoring. Put the owner and freshness first, then one compact budget strip and priority incidents. In managed mode replace the primary slot graphic with risk allocation. While the incumbent still enforces slots, label and show that constraint. Keep slot history accessible in diagnostics. Keep [LiveNettingPanel](../frontend/src/lib/components/risk/LiveNettingPanel.svelte) for shared-coin protections and reconciliation. Collapse long strategy lists below incidents. Use an inspector on desktop and a full-width detail sheet with return focus on small screens.

**Visual language.** Display dollar risk and percentage of equity with the denominator named. Use signed units for direction, USD for notional, UTC plus local time in receipts, absolute times on hover and explicit as-of ages. Use separate scales for different units. Label even small bars. Pair status color with text or symbols. Show unresolved values as “Unknown” with a reason. Stale screens retain a dated last-good snapshot, visually suppress current headroom, disable actions based on it and show whether exits are verified. A disconnected UI reports unknown backend state, never an invented halt.

**Interaction contract.** Selecting a constraint filters the decision list. Selecting a decision opens the matching immutable receipt, including why a higher-priority signal won. An open position links to its originating receipt and current protection status. The receipt must remain pinned when a refresh arrives. Explain which data changed, and offer refresh without stealing focus. Never expose order placement in a chart. Keyboard navigation, a table equivalent for every graphic, screen-reader status messages, reduced motion, touch targets, light/dark contrast, narrow screens and 200% zoom are acceptance criteria.

**Failure fixtures.** Cover first run, no signals, all below minimum, partial scan, pending fill, cost unknown, no executable lot, empty reconciled book, stale book, active halt, protective mismatch, legacy position over new limit, shadow-only proposal, missing policy, mixed backend versions and reconnect. An all-skipped interval is visible even when there are no positions.

**Display contract.** Model execution owner, decision mode, data quality, entry permission and exit health as independent fields. In particular, a shadow proposal never changes the actual committed total. Show today's marked loss, open adverse risk and pending risk on separate lines. Label both measurement origin and denominator. In the inspector compare reference price, adverse order limit, rounded units, estimated loss, observed fill and reserved remainder. Make a stale source suppress actionable room, even if old figures look healthy. A recoverable timeout can show a known reservation and unknown fill simultaneously. Distinguish a confirmed backend hold from a disconnected browser. Use the same immutable decision ID after reconnect.

### Data and API contract

Proposed thin operator-protected [FastAPI](../forven/api.py) router `forven/routers/portfolio.py` backed by `forven/portfolio/read_model.py`. Add typed calls in `frontend/src/lib/api/portfolio.ts` and a scoped store in `frontend/src/lib/stores/`. Use the existing authenticated client. Reads have no trading, replay or cache-warming side effects. Reuse [portfolio_status.py](../forven/portfolio_status.py) and the effective risk owners so dashboard, desk, agents and diagnostics agree.

| Proposed contract | Semantics |
| --- | --- |
| `GET /api/portfolio/snapshot` | Mode, execution owner, scope, revision, source timestamps, availability, holds, effective budgets, reservations, grouped exposure and last complete batch. |
| `GET /api/portfolio/decisions` | Cursor-paginated list with scope, batch, as-of cutoff and filters. Total counts include skipped and held signals. |
| `GET /api/portfolio/decisions/{id}` | Immutable inputs, decision trace, binding and secondary constraints, comparator IDs, linked state transitions, fills, costs and reconciliation. |
| `GET /api/portfolio/comparisons/{run_id}` | Baseline, challenger, window, coverage, missingness, metrics, uncertainty, policy versions and drill-down cursors. |
| `POST /api/portfolio/previews` | Authenticated hypothetical evaluation against a named snapshot. Stale base revision returns conflict. No live reservation, settings write or activation. |
| `POST /api/portfolio/replays` | Isolated job with immutable inputs, existing job status and cancellation controls. No venue credentials or live trade writes. |

**P7 control boundary.** P0–P6 expose no policy activation endpoint. For a pilot, introduce a separate operator-only review and apply action through the existing confirmation flow. Bind the preview to account, network, roster scope, reviewed revision, expiry and expected current revision. Revalidate on apply, reject stale previews with a conflict, audit the old and new revisions and return the effective owner. Repeated identical requests return the original result. Reject a changed payload under the same request ID. A rollback is a new audited revision with the same checks. Do not add an activation action to agent tools or imply that preview authorizes dispatch.

Use additive versioned fields. Include `schema_version`, `snapshot_id`, `policy_revision`, `as_of`, `mode`, `scope`, `available`, `reasons[]` and explicit USD, fraction or quantity units. Return monetary and lot values as exact decimal strings for display. Provide server-derived utilization and state. The frontend formats data without recalculating eligibility. Never combine different snapshot revisions. Reuse existing refresh and websocket invalidation with bounded polling fallback. Keep execution receipts append-only. Redact account identifiers from notifications and logs.

| Example reason | Operator treatment |
| --- | --- |
| `below_minimum`, `zero_after_rounding` | Skipped for size. Show requested, rounded and minimum values. No merit failure. |
| `cluster_full`, `stage_pool_full`, `ranked_out` | Capacity skip. Show competing decisions and available budget at selection. |
| `book_unavailable`, `protection_unknown`, `policy_changed`, `batch_incomplete` | Hold with source and recovery condition. Do not show zero exposure. |
| `submission_unknown`, `partial_fill`, `costs_pending` | Pending with reserved and filled amounts, next verification step and evidence status. |
| Existing gate or operator hold | Preserve the original structured reason and owner. Link to the corresponding gate or review. |

No new navigation route is required for A. Use existing Risk and Live trades paths with scoped query parameters, and existing strategy deep links. Verify direct loads, back/forward navigation, packaged links and permission failures. Maintain a compact legacy display when the new endpoint is unavailable, with managed capacity marked unknown.

## Build sequence and acceptance gates

Each row is a separately reviewable unit. Files under `forven/portfolio/` and new components are proposed. Continue to use isolated profiles and synthetic venues for development. No implementation step here authorizes a live switch.

**Critical path** · P0 → P1a and P2 → P3 → P4 → P5 → P6 → P7. P1b joins at P6. UI work can begin on typed fixtures at P2. P8 is a separate experiment. Reading the new API, opening a screen, or finishing a phase never selects the next execution mode.

| ID | Depends on | Deliverable | Exit test |
| --- | --- | --- | --- |
| P0 | — | Baseline fixtures, entry/exit inventory, glossary, source timestamps and deterministic decision IDs. Map scanner, [manual and flip](../forven/api_domains/paper_control.py), [bots](../forven/bot_factory/live_exec.py), retries, pending entries, direct calls and any live-capable lab/CLI path. | Every reachable new-risk path has an owner and test. Classify maintenance, reductions, smoke and mirror paths separately. Reproduce one historical increase from sanitized numbers. |
| P1a | P0 | Strict sizing outside exchange code. Shared decimal sizing helper, unavailable evidence holds, recorded reasons on both scanner paths, impact report and migration notice. | No minimum increases in sizing fixtures. A valid empty book is distinct from a failed read. Existing exits continue. |
| P1b | P1a and authorized exchange integration | Final payload guard, unavailable exposure propagation, slot integration and checks on every new-risk path. | With a fake venue, refresh the quote after sizing and reject a limit outside the approved bound. A read failure never submits an entry. Protective exits still work. |
| P2 | P0 | `models.py`, `snapshot.py`, `ledger.py` and additive database migration. Instrument preselection and receipts. Add a read-only observation mode. | Rerunning migration is safe. Duplicate events are idempotent. Observing cannot change the incumbent order stream. Restart reconstructs identical state. |
| P3 | P1a and P2 | `policy.py`, `sizing.py`, `allocation.py`, `scenarios.py` and pure replay harness. Compare equal risk, constrained allocation, ranking and optional drawdown response. | Exact fixture math, order invariance, all bounds, no evidence leakage, explainability and cost sensitivity pass. |
| P4 | P2–P3 | Snapshot and receipt APIs, typed store, desk strip, Why view, Risk exposure and probation explanations. Build against fixtures while P3 progresses. | UI totals match server snapshots, unknown never appears as zero, all-skipped and stale states visible, keyboard/mobile/deep links covered. |
| P5 | P3–P4 | Independent paper and shadow adapters, job reporting and comparison UI. Capture all eligible and declined candidates. | Independent shadow state advances through simulated exits. No broker access or writes to live evidence. Publish the economic scorecard and uncertainty. Inconclusive results cannot progress to an active pilot. |
| P6 | P1b and P3–P5 | `reservations.py`, `dispatch.py` and recovery with fake exchange, production code path disabled. Route all supported entries through a single boundary. | Race two same-budget requests, kill process around every send phase, inject duplicate and delayed fills. No orphan, duplicate order, released unknown claim or blocked protective exit. |
| P7 | P4–P6 | Integration review, policy audit, simulation report, rollout and rollback rehearsal, release documentation and explicit operator review. | No silent policy change. Switch rehearsal and downgrade recovery pass with open positions, stale state and uncertain fills. Live remains off pending authorization. |
| P8 | P7 plus separate approval | Asset target execution experiment in isolation. | Conservation and restart tests in section B pass. Separate decision to adopt or retain A. |

**Repository boundary.** Changes under [forven/exchange](../forven/exchange/) require explicit authorization under the repository guide. This plan makes no such edit. P2–P5 may proceed in isolation on P1a and a fake venue. P1b is mandatory before claiming end-to-end safety or activating real execution. Keep existing gates active. Do not bypass `can_open`, pretend a slot is free, or enable a partial migration to get a positive test.

### Migration and operational controls

- **Observe.** Record incumbent sizing and the proposed strict result separately. Identify existing increases, classify gaps and estimate lost coverage. Announce that strict-only sizing can leave no eligible orders. Treat observed unsafe conditions as operator issues immediately.
- **Strict.** Release the safety fix through normal review independently of portfolio optimization. Existing positions remain managed. Never use legacy order inflation as a rollback mechanism. Do not keep a risky path active just to gather comparison data.
- **Paper and shadow.** Run identical code on separate simulated state. Present proposals beside real execution, always naming the authoritative owner. Capture input gaps. Never transmit a shadow order, launch live workers from replay, or treat shadow decisions as pilot authorization.
- **Managed pilot.** Only after recorded approval of an exact policy and account scope, with a supported installation and no unknown orders. First restrict scope to a reviewed set and hold additions outside it on that wallet. Count all incumbent exposures. Use one order owner and preserve existing manual confirmations. No automated expansion.
- **Rollback.** Hold new exposure first, cancel only through existing authorized controls, reconcile outstanding orders, protect open trades and retain the ledger. Resume only a reviewed compatible strict policy after verification. With no compatible policy, remain in management-only mode. An older binary unable to honor pending claims cannot own the account. Follow [upgrade and rollback](UPGRADE.md) for backups, sidecars and profile recovery.
- **Observability.** Track decision latency, oldest snapshot age, queue backlog, missing candidates, skipped reasons, risk before and after rounding, pending risk age, discrepancies and recovery duration. Deduplicate alerts by incident and resolve them on verified recovery. Keep an operator-visible audit of effective changes. UI disconnects cannot change trading state.

## Verification and decision to proceed

**Evidence available at this revision.** Against an isolated copy of `4781bd38`, 563 existing targeted tests passed. The 374 sizing, netting, correlation, admission, fill and portfolio cases and 186 manual, retry, status, exit and reconciliation cases cover current behavior. Three [minimum-order tests](../tests/test_probation.py#L72) explicitly exercise upward sizing. Keep those as historical comparisons in replay and change the active contract tests to forbid inflation when P1a lands. These results establish the starting point only. The future allocator, migration, execution integration and profitability are unverified.

<details>
<summary>Reproduce the baseline in an isolated test checkout</summary>

Use the test extra on Python 3.12 and a clean source snapshot. Keep the profile, results, custom strategy directory and market data disposable, with no credentials, secrets or live workers. The test suite's [isolation fixtures](../tests/conftest.py#L16) also redirect profile reads during collection. Run these three groups independently from the isolated repository root.

```bash
python -m pytest -q tests/test_live_netting.py tests/test_live_portfolio_budget.py \
  tests/test_live_entry_finalization.py tests/test_portfolio_correlation.py \
  tests/test_live_admission.py tests/test_live_risk_clamp.py tests/test_live_capital_slice.py \
  tests/test_netting_shadow.py tests/test_sizing_handoff.py tests/test_bot_live_open_integrity.py \
  tests/test_kernel_live_parity.py
python -m pytest -q tests/test_manual_entry_reservation.py tests/test_manual_close_reconciliation.py \
  tests/test_live_strategy_intent.py tests/test_live_entry_retries.py tests/test_mark_watcher_exit_timing.py \
  tests/test_manual_fill_freshness.py tests/test_risk_reconciliation.py tests/test_paper_control.py \
  tests/test_probation_automation_race.py tests/test_portfolio_status_snapshot.py
python -m pytest -q tests/test_probation.py -k min_order_rule
```

</details>

### Acceptance examples

Use exact decimal inputs in shared backend and UI fixtures. Values below are synthetic. A proposed order creates no live reservation. Tests for the managed path should also assert venue call counts, trade state, persisted reasons and UI scope.

| ID | Inputs or fault | Expected result |
| --- | --- | --- |
| A17 | $0.80 allowance, $1.96 sell limit, $2.18 stop, $0.004 other costs, step 0.1 | 3.5 units permitted. Minimum 5.2 units needs $1.1648. Skip, zero sends. |
| A23 / A31 | Two 25% shorts, $4 full risk each, $0.098 limit, $0.105 stop, $0.0002 costs, step 1 and $0.90 shared room | Each minimum is 103 units costing $0.7416 of risk. Both cannot fit. Earlier A23 receives 125 units at $0.90 risk. A31 links to A23. Reverse worker order and expect the same answer. |
| B04 | Graduated long, $2,040 buy limit, $1,950 stop, $4 costs per unit, $1.88 risk, step 0.001 | 0.020 units and $40.80 at the limit. With A23 the proposed incremental risk is $2.78. Existing $8 committed stays unchanged in shadow. |
| Boundary | Approved limit $2.00, floor $10, step 0.1, other limits clear | 5 units pass minimum. 4.999 rounds to 4.9 and skips. A fresh sell limit below the approved bound invalidates the old proposal. |
| Daily | Current equity $985, daily floor $970, drawdown floor $960, additional open loss $8, pending loss $2 inclusive of remaining costs | $5 daily and $15 drawdown room. At most $5 before other constraints. A halt makes room unusable. |
| Pending | 100 units reserved at $0.008 risk each, 40 confirmed, remainder unknown | $0.32 open plus $0.48 still reserved. Duplicate fill and restart change neither value. Confirmed cancellation releases only $0.48. Do not retry on timeout. |
| Concurrency | Two senders each claim $0.80 with $1 of room, or submit the same event across policy changes | At most one full claim. The other must re-evaluate or hold. No double send or negative room. |
| Offsets | Existing signed exposure +$90, cap $100, pending changes +$20 and −$20 | Final net would fit. The buy alone breaches the limit. A simultaneous sell cannot authorize it. |
| Unknown | Trade read failure, missing precision, unknown wallet, or missing protection | Block additions. Keep status unknown with a reason. A legitimate stop exit still reaches its normal guarded path. |
| Replay | Append future candles, revise a later policy and reorder input delivery within the same sealed batch | No change to any earlier order decision, risk amount or explanation. Missing historical evidence appears as a coverage gap. |

### Replay design

**Keep the replay clock independent.** [The live return series](../forven/portfolio_correlation.py#L75) reads the latest file tail. The in-process cache is keyed by asset and window with wall-clock expiry. Direct reuse leaks future observations into historical decisions. Construct a replay-specific data provider using only completed candles with close time and first available time at or before the decision cutoff. Apply the cutoff before taking a trailing window. Include data revision, cutoff, timeframe, pair and window in the replay cache key. Do the same for cost, regime, eligibility and funding inputs. Appending future candles or a later model revision must leave all earlier decisions byte-identical.

1. Build an immutable UTC event stream of candidates, arrival times, then-known eligibility, contract revisions, marks, exchange metadata, funding, costs and exits. Capture preselection intents going forward. Filled trades alone support a sizing audit only. If rebuilding historical candidates, mark reconstructed intervals and exclude unprovable inputs from claims about missed trades. Include inactive and demoted strategies as eligible at the time.
2. Use separate development and evaluation windows with frozen parameters. Do not access reserved strategy holdouts. Run the historical policy for comparison in an isolated simulator, strict existing sizing, changed capital basis alone, equal-risk allocation, constraints, ranking and drawdown variants one change at a time. Reset state identically, then let each arm evolve its own equity, fills, capacity and exits. Match the pilot slot veto in the candidate arm. Distinguish fixed-intent comparisons from full-path replays. Once positions diverge, regenerate position-dependent signals, occupied margin and exits for each arm. Never score the same simulated fill as live evidence.
3. Model entry latency, spread, partial fills, rejected lots, fee tiers, funding, adverse gaps, carry, minimums, margin and simultaneous exits. Stress clusters moving together, stale data, unavailable correlation, balance changes, high water resets and watcher outages. Never assume execution at a stop is guaranteed.
4. Report eligible signals, approved, attempted, filled, skipped and held counts with explicit denominators. Include time in market, turnover, net outcomes, drawdown, downside tails, gross and signed exposure, budget breaches, stop-risk dispersion, starvation by family, attribution gaps and costs. Use matched time windows and block-based uncertainty. Flag insufficient evidence and windows with zero trades. A lower drawdown from never trading cannot win by itself.
5. Freeze the scorecard and evidence requirements before inspecting comparison outcomes. Set thresholds for data coverage, useful participation, tail loss, execution cost, latency and minimum independent market conditions with the operator. Record values and rationale in a policy revision. Results remain exploratory until those criteria are defined and satisfied. No universal profitability target is assumed.

### Test matrix

| Area | Cases and existing regression anchors |
| --- | --- |
| Sizing and proof of entitlement | Below, exactly at and above minimum, lot/tick rounding, fixed/ATR/Kelly/full, zero or NaN, gap, costs, leverage, tighter ceiling, probation change, partial fills. Extend [probation](../tests/test_probation.py), [sizing handoff](../tests/test_sizing_handoff.py), [kernel parity](../tests/test_kernel_live_parity.py), [risk clamp](../tests/test_live_risk_clamp.py) and [capital slice](../tests/test_live_capital_slice.py). Explicitly replace expectations that require inflation once the policy changes. |
| Allocation and evidence | Permute identical batches, vary budgets, require conservative rounding, prevent double stage scaling and leakage. Recheck pending approvals, paused strategy, admission, graduation and demotion. Extend [live admission](../tests/test_live_admission.py), [probation evidence](../tests/test_probation_current_evidence.py), [correlation](../tests/test_portfolio_correlation.py) and [budget](../tests/test_live_portfolio_budget.py). |
| Exposure and order recovery | Unknown versus empty, malformed row, cross-wallet isolation, duplicate client ID, lock contention, stale policy, restart after send, lost response, partial cancel, late fills, flip, carry and disaster stop. Extend [entry finalization](../tests/test_live_entry_finalization.py), [netting](../tests/test_live_netting.py), [bot orders](../tests/test_bot_live_open_integrity.py) and [reconciliation](../tests/test_risk_reconciliation.py). |
| Authority and isolation | API key/operator protection, unsupported lanes, order-confirmation retention, read-only routes, no live writes in shadow, no simulated evidence in ladder, agent and UI snapshot parity, no secrets in export. Extend [status snapshot](../tests/test_portfolio_status_snapshot.py) and [netting shadow](../tests/test_netting_shadow.py). |
| UX and packaging | Typed client contract, mixed revisions, empty, unavailable, stale, held, all-skipped, reconnect, screen reader and mobile. Extend [desk safety](../frontend/src/tests/deskSafety.test.ts), [probation panel](../frontend/src/tests/probationPanel.test.ts), [desk reconciliation](../frontend/e2e/desk-reconciliation.spec.ts) and [operator safety](../frontend/e2e/operatorSafety.spec.ts). |

Before running future implementation tests, set up a fresh test profile, separate market, result and custom-strategy paths, disposable SQLite state and credentials-free fake venues as described in [AGENTS.md](../AGENTS.md). Never start the backend on a live profile to test this plan. Run targeted cases, then Ruff, the full pytest suite, frontend check, unit and end-to-end suites and [packaged release checks](RELEASING.md).

**Hard release gates.** Require zero unauthorized risk increases, duplicate submissions, invented fills, shadow-to-live writes and unexplained accounting differences beyond documented venue precision in deterministic tests. Every accepted entry must trace to valid authority, capacity and protection. Every hold must explain its owner and recovery condition. Missing required observations, unreviewed policy thresholds, stale data or an unrehearsed rollback block live activation. No planned test authorizes a real order.

**First implementation slice.** Start with P0 and P1a. Demonstrate A17, an exact-minimum pass, an unavailable book hold and an unaffected protective exit in isolation. Show all four outcomes through the same receipt component before enabling any new order path.
