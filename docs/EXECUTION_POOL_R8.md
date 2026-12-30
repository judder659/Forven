# Shared capital and execution · local operator guide

**Revision 8 · Offline evaluation and operator exercises**

Paper trading remains the default. The exercises on this page use a simulation owner and an in-memory recording venue without credentials or broker access. A separate, tightly scoped venue process is described in the [pilot operating guide](EXECUTION_POOL_LIVE.md). All dollar examples below use fictional prices, balances and policy values. They cannot establish trading performance.

## Inspect a decision

Open **Risk → Shared capital** in an isolated build. The direct path is `/risk?scope=live&portfolio=pool`. The upper panel reads the selected account. The sizing form, the 60-signal comparison and the interactive BTC exercise use separate synthetic data. The account can be unknown while the examples are usable. Check the account, network, timestamp and policy revision before reading a receipt.

1. Check **Equity**, **Loss at stops**, **Stop budget left** and **Protection**. Missing prices, stale reconciliation or an unverified account make the live capacity unknown. A protection warning takes priority over the weekly report.
2. In **What fits this balance?**, choose a balance, side and order fraction. Read the unrounded normal amount, legal units at each tier, required entry and exit dollars, and the binding risk limit. A larger balance can leave the sizing basis unchanged.
3. In **If 60 signals arrive together**, compare 60 markets with BTC only. The two rows are independent experiments. Never add the counts. Each winner uses capital and risk once. A strategy waiting for a signal holds nothing under the default policy.
4. Under **Signal outcomes**, use a pinned window and open the original receipt. Distinguish no triggers, missing evidence, impossible size, temporary capacity and missing input. Without a known expected schedule, the full-window rate is unknown. Repeated polls cannot create extra observations.
5. In **Two strategies, one BTC position**, run each exit sequence. Follow the position in units, the remaining margin requirement, the stop and the fee receipt. Zero venue units can coexist with two strategy legs that still need monitoring.
6. **Tune paper requirements** previews changes inside the simulation namespace. Publish and rollback create new local revisions. Reopening the same command with the same payload returns its prior receipt. A changed scope, stale version or expired preview requires a new review. Refresh a failed view before acting. A new selection clears stale controls.

A missing or mismatched receipt must remain unavailable. Never infer an order, approval or current balance from a previous snapshot, a strategy label or a different account.

## Sizing and fit

The candidate basis for scalable contracts is `min(0.90 × equity, max(125, 0.15 × equity))`. This basis is a calculation input. A fixed-dollar margin keeps its tested dollar amount and equity ceiling. Fraction and ATR preserve stop-based risk and leverage clipping. Kelly uses completed returns on the same strategy path, with leverage, fees and signed funding. A correction affects history only after its receipt. A cold start without a supported return sample may yield zero.

First evaluate the normal contract. Reject a normal order that violates its safety ceilings even if a smaller trial would fit. Apply a validated multiplier exactly once and round down in base units. Recheck the price collar, metadata, costs, minimum entry, each exit stage, the worst remaining side, margin, protection and portfolio constraints. Never raise a quantity to make it tradable. A capacity skip expires with that signal.

The example below starts flat with BTC at $100,000, a 5% stop, 1× leverage, a $12 entry floor and $10.20 planned exit floor. The modeled account stress budget is 1%. The order fraction is 20% of the basis except for the $250 example, which uses 10.4%. These are isolated test settings. Tighter limits take precedence.

| Equity | Sizing basis | Normal after lot rounding | First reduced order | Reduced orders admitted out of 60 | Normal orders admitted out of 60 |
| ---: | ---: | ---: | --- | ---: | ---: |
| $20 | $18 | $3 | None | 0 | 0 |
| $250 | $125 | $13 | None | 0 | 1 |
| $1,000 | $150 | $30 | 50% · $15 | 4 | 2 |
| $2,000 | $300 | $60 | 25% · $15 | 8 | 2 |
| $10,000 | $1,500 | $300 | 25% · $75 | 8 | 2 |

Each column simulates the whole book independently. In these examples, the account stress limit binds before spreading signals over additional markets helps. Different contracts, funding, positions, coin limits or approved policies can change the count. The $20 example produces $3.60 before lot rounding. In the $250 example, adding $10 leaves the basis at $125. Under those same assumptions the first reduced order fails at $1,025.64 and fits at $1,025.65. This is a sensitivity calculation, never a recommendation to fund an account.

**When only normal size fits**, keep the strategy in paper. The operator can wait for different conditions, review a funding estimate when it is supportable, or review the individual full-size exception. Explain that the strategy has yet to complete a reduced-size trial. An exception needs a structurally valid normal order, matching strategy version and account, current evidence, fresh authority, an explicit time-limited confirmation and a new signal. A spent or expired grant cannot be reused. Open legs never grow because of a deposit. The sandbox confirmation cannot place a live order.

## Paper, trial and graduation

The incumbent admission checks remain binding. The candidate review must read the accepted execution artifact, version and holdout identity again. It cannot grant itself a research attempt. Missing or stale evidence, pending work, a measured failure and an infrastructure incident require different next actions. An unsupported direction, trailing rule, bar-count exit, staged rule without evidence or synchronized multi-leg contract is held for a faithful implementation. No substitution is allowed.

The trial policy below is a candidate for evaluation. Each cell requires both settled matching round trips and verified monitored days. Outages do not advance the clock. Unknown or zero pace requires evidence.

| Frozen trades per month | Faster | Balanced | Stricter |
| --- | --- | --- | --- |
| At least 12 | 3 and 2 days | 5 and 3 days | 8 and 7 days |
| 3 to below 12 | 2 and 5 days | 3 and 7 days | 5 and 14 days |
| Above 0 to below 3 | 1 and 7 days | 1 and 14 days | 2 and 21 days |

A review uses one eligible complete prefix at n, 2n or 4n, never three retrospective chances. A measured failure consumes a checkpoint. Missing inexpensive prerequisites, fit or monitoring do not. A passed review awaiting a downstream check keeps its original evidence. The positive paper-return rule still applies. The fifth-percentile diagnostic does not override it.

Once explicitly allowed in a simulation mandate, the smallest valid authorized trial is pinned. Entry, graduation and demotion have separate rights. A loss can complete an execution verification. A no-fill, forced match or unresolved cost cannot. Graduation takes effect only on a fresh eligible signal. Rollback, top-ups and preset changes preserve original losses, binding and open quantity. The proposed holds of −5R from enrollment, 10R below peak or half the enrollment drawdown budget in dollars are additional test rules. No default operating threshold changed.

## Running a private exercise

In the delivered Linux lab, run these commands from its `source` directory. The sibling `isolated` launcher is specific to this machine. It uses a new network namespace and private paths for configuration, market data, results and temporary state. Never substitute an operational home directory. The portable change archive deliberately excludes dependencies and the machine-specific launcher.

```bash
../isolated python -m forven.portfolio.pool_drill
../isolated python -m pytest tests/test_live_pool.py tests/test_pool_*.py -q
../isolated python -m ruff check forven tests
../isolated bash -ec 'cd frontend && npm run check && npm test -- --maxWorkers=4'
../isolated bash -ec 'cd frontend && FORVEN_PACKAGE_BUILD=1 npm run build && FORVEN_E2E_PACKAGED=1 node_modules/.bin/playwright test e2e/pool.spec.ts --project=chromium --workers=1'
```

The drill opens 0.001 BTC long and 0.001 BTC short at $100,000. When the short exits at $90,000, the long becomes visible again at 0.001 BTC, worth $90. The last close at $110,000 settles the example. Gross P&L is $20. Fees total $0.40. Funding on the long is −$0.20 and on the short is +$0.10. Net P&L is $19.50. The fictional owner ends disarmed with no unsettled effects. In the reverse sequence the short reappears at −0.001 BTC before closing. Wallet equivalence depends on matching fills, financing and expenses.

## Ownership and operating modes

| Mode | Effect in this build |
| --- | --- |
| `slots` or unset | Preserve incumbent decisions and every existing authorization check. Paper remains the supported default. |
| `compare` | Only the incumbent may use its existing authority. Candidate comparisons consume immutable supplied inputs. Missing pool facts are recorded as gaps. |
| `pool` | Veto incumbent sending. Only an explicitly provisioned simulation owner can reach the recording sink. |
| Unknown value | Refuse authority and surface an error. No fallback. |

**Do not change the mode on a running account.** The pool veto also covers maintenance, stops, cancellation and leverage paths. An environment switch cannot transfer responsibility for existing positions. A separate durable signer, operational source wiring, independent readbacks and a certified route matrix are required before any external use. The simulation writer cannot issue a live or testnet lease.

## Recovery without a dashboard

The read-only `pool_watch` command opens the selected local SQLite file in query-only mode. Run it only against a disposable simulation database using the economic account hash from its owner receipt. It prints JSON and exits 0 for a clean observation or 2 for an alert. It cannot place, cancel or repair an order. A missing database or unreadable owner is an alert. No background monitor or paging destination was installed.

```bash
../isolated python -m forven.portfolio.pool_watch --database /profile/forven/simulation.sqlite --scope "$SIMULATION_ACCOUNT_HASH"
```

The drill itself uses an in-memory database. For a self-contained demonstration of the out-of-process check and interrupted recovery, run `../isolated python -m pytest tests/test_pool_recovery.py -q`. A separate independent operator monitor is required for actual operations.

| Signal | Immediate response in an isolated exercise | Condition before new risk |
| --- | --- | --- |
| Unknown send or lost acknowledgement | Keep the entire unconfirmed remainder reserved. Record immutable fill IDs. Query the order, trades and positions with overlapping history. | Prove the terminal quantity, fees, current net and protective readback. A timeout alone never permits a resend. |
| Stale mark, database failure, missing history or heartbeat | Stop entry. Preserve the last verified protection and pending obligations. Alert the incident owner independently of the UI. | Rebuild the journal and compare independent positions, cash, orders, fills and account identity. Require a new authorization check. |
| Missing or changed protective order | Keep the deadline from the first uncovered event. Resolve parent cancellation and each linked child separately. Use atomic replacement or proven overlap only. | Read back exact asset, side, quantity, trigger and state. A 10-second readback deadline and 60-second heartbeat alarm are outer bounds. Stricter clocks win. |
| Net flat with virtual legs | Keep both strategies under observation. A short exit may reopen the remaining long. Recheck available margin, protection and permission for any increase. | Under reduce-only authority, defer the increase and retain the due leg. A separately authorized ledger adjustment requires an exact reconciled match. |
| Small untradeable exit | Keep an open obligation, reserve coverage and alert. Combine only compatible actions already due. | Require a demonstrated venue route or compatible combined delta. No fabricated fills, automatic minimum exception or blanket cancel. |
| Forced reduction, unknown manual fill or unexplained cash | Freeze growth and reconcile actual venue facts. Keep unattributed quantities in suspense. | Explain and attribute every difference. Never rebuild an earlier target automatically or award trial credit to an emergency adjustment. |

**Recovery sequence**

1. Stop new entries and keep one authorized owner responsible for existing exits and protection. Preserve the incident, journal cursor, owner epoch, order IDs and outstanding quantities.
2. Reconcile immutable facts first. Rebuild signed units and cash from the last validated checkpoint. Inspect all virtual legs, remaining partials, carry and stops even when the venue shows zero. Resolve duplicates by identity. A conflicting payload is a separate incident.
3. Verify a backup in a clean, disconnected destination. Compare its identity, database checksum, profile manifest and recovery-key identifier. Check WAL recovery, schema migration, integrity, foreign keys and the journal. The tests exercise a remote-destination double and a local restore. No current remote copy was inspected.
4. Validate two independent snapshots at least 60 seconds apart with no unaccounted fill between them. A different owner requires no economic legs, carry, stops, working orders or uncertain effects. Fence the old owner first. A compatible existing owner may keep only proven inherited obligations.
5. Restart paused. Compare the economic account, build, policy, cohort, protection, deadlines and evidence again. Keep unfinished obligations with the compatible exit owner. If a rollback cannot manage a newly opened leg, settle under the protected owner before switching. Never reverse trades to undo software or copy an old database over newer facts.
6. Require an explicit, fresh decision to resume. Recovery of a feed or elapsed time alone cannot release a latch.

## Implementation boundaries

All paths below are relative to `forven/`. The application-facing UI lives in `frontend/src/lib/components/portfolio/` and talks to the protected API through `frontend/src/lib/api/pool.ts`.

| Phase | Main code | Responsibility |
| --- | --- | --- |
| M0 | `portfolio/ownership.py`, `portfolio/schema.py`, `migrations.py`, `exchange/entry_guard.py`, `exchange/pool_adapter.py` | Additive migration, scope, exclusive simulated writer, recorder fencing and denial at legacy boundaries. |
| M1 | `live_pool.py`, `portfolio/pool_models.py`, `portfolio/pool_risk.py` | Contract, lot floor, signed limits, survivor margin and deterministic batch competition. |
| M4 | `portfolio/evidence.py`, `portfolio/pool_eligibility.py`, `probation.py` | Classify evidence, verify the accepted binding and preserve holdout access. |
| M6 | `portfolio/pool_engine.py`, `pool_orders.py`, `pool_maintenance.py`, `pool_exits.py`, `pool_ledger.py`, `pool_health.py`, `pool_protection.py`, `pool_settle.py`, `pool_watch.py`, `pool_restore.py` | Rebuild observations, journal before sending, check the final payload, allocate actual fills, monitor and recover. |
| M5 | `portfolio/pool_paper.py`, `pool_lifecycle.py`, `pool_commands.py`, `pool_inheritance.py` | Matched monitoring, versioned access, consent, inherited ceilings, execution credit and loss history. |
| M2 | `portfolio/pool_observation.py`, `pool_study.py`, `replay.py`, `pool_campaign.py`, `trials.py`, `scorecard.py` | Collect independent frames without a candidate send, simulate paired books and prevent post-hoc benchmark selection. |
| M7 | `routers/portfolio.py`, `portfolio/pool_operator.py`, `pool_signals.py`, `pool_preview.py`, `pool_drill.py` | Authoritative snapshots, decisions, weekly search, synthetic examples and simulated revisions. |
| M3 | `portfolio/pool_rollout.py`, `pool_drill.py` | Rehearse handoff, supervision, revocation, protected exit and disarm. |
| M8 | `portfolio/pool_priority.py`, `pool_rollout.py` | Compare limited reservations with zero on identical signals. Require a new scoped review for expansion. |

When a row begins with `portfolio/`, its other unqualified module names are in the same package. New database tables use the `pool_` prefix. They store the economic owner and mandate, versioned decisions, immutable order facts, proof of protection, prospective samples, lifecycle history and observation manifests alongside the existing portfolio events. Existing trading statuses do not become grants.

### Protected HTTP interface

All paths have the prefix `/api/portfolio/pool`. Existing authentication and operator checks remain in force. Use the typed client to supply the current account and revision. No endpoint arms a real wallet or creates a signer.

| Method and path | Contract |
| --- | --- |
| `GET /snapshot` | Selected account, freshness, current mode, legs, queue, recent comparisons and simulation policy revision. |
| `GET /signals` | Pin scope, upper time and version. Supply group, optional search and bounded page size. On a version conflict refresh from the beginning. |
| `GET /decisions/{batch_id}/{intent}` | Exact historical receipt. Never fall back to the newest record. |
| `POST /preview` | Synthetic balance, side, sizing fraction and optional proposed limits or paper policy. Returns a digest and expiry. |
| `POST /evaluate` | Exact frozen simulation batch and settings. Reject other networks. No persistence or dispatch. |
| `POST /sandbox/commands` | Idempotent, version-checked local publication, rollback or normal-size example. Separate namespace from mandates. |
| `GET /replay-example` | A reproducible paired study, optionally including a reservation and displaced entries. |
| `GET /drill` | Four fills, two strategy legs and two possible exit orders. Uses a new in-memory exercise each time. |

## Acceptance and rollout

The observation hook accepts an independently frozen batch, settings and mapping from observed signals. Without these inputs the receipt reports a gap. No account capture has been connected or run. A prospective campaign needs a declaration before the first observation, a frozen primary, scope, source manifest, expected scan schedule, costs and threshold sources. It must include missed signals, gaps and still-waiting cohorts. An uploaded tape remains exploratory.

The local engineering checks require at least seven monitored days and 25 distinct eligible signals in the evidence record, correct ownership, verified restore and coverage, and no unexplained, duplicate, unauthorized or missed protection events. Simulated time exercises these checks. An economic verdict also requires the registered benchmark, independent coverage, adequate holding-length blocks, after-cost and adverse comparisons, uncertainty and risk constraints. An insufficient sample stays inconclusive. The synthetic examples deliberately have no authority.

The [pilot handoff](EXECUTION_POOL_LIVE.md#independent-evidence-and-handoff) requires separate operational sources, independent fencing, certified routes, verified recovery, a real census, prospective economics and signed time-bounded authority. The simulated proposals and approvals here have no production authority. No network, market, leverage, size tier or account is implicitly approved. The 1% test cap and ten verified cycles permit a review only. A reservation requires repeated pressure, a bounded beneficiary and expiry, a measured net benefit after displaced trades and idle cost, and explicit release authority. The default is zero.
