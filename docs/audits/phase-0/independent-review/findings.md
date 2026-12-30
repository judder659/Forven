# Phase 0 independent findings

[Decision](README.md) · [Case register](cases.csv) · [Reproduction](verification.md) · [Review probes](probes/)

These findings concern the frozen `748264ef0f9b825a` source. All accounts, trades, credentials, strategies, invoices and market histories used to test them were synthetic. Where a provider or exchange would have received an instruction, a recording double took its place. A recorded request is evidence of what the application tried to do. It cannot establish a fill, delivery to a real recipient or an actual bill.

**High** findings block the affected scope until repaired or demonstrably isolated. **Medium** findings need a defined disposition, often for legacy data, an interruption or an operator-only workflow. **Low** findings concern diagnostics or unusual migration sequences. Severity describes consequence and reachability. The [case register](cases.csv) separates the assertions from the number of findings. The proposed acceptance checks below are independent review recommendations.

## D01 Paper admission

**High · F05 · Validation.** The default paper policy marks Monte Carlo and cost stress as enforced, but its required-test list includes only walk-forward and jitter. In a synthetic workflow with execution evidence bound, neither a missing result nor an explicit failure of either check blocked admission. Examples used a Monte Carlo score of 0.05 and a cost-stressed Sharpe of 0.10 with 92.3% degradation. The status panel, policy evaluation and the ordinary approval path agreed. Each of the four cases wrote a paper stage event. No force flag or approval bypass was involved.

The explicit all-required setting blocked these cases. Fifteen controls covered missing, failing and passing evidence for walk-forward, jitter, edge after costs, peer correlation and losing-side expectancy. Independent catastrophic limits remain. The [implementation record](../implementation/README.md#decisions-and-remaining-authority) overstates default enforcement.

**Acceptance.** Resolve one requirement set across workflow creation, missing results, status, paper replay and final approval. Distinguish missing evidence from a measured failure. Retest stored snapshots and the ordinary approval transaction. Preserve valid explicit choices. Review affected historical admissions separately without automatically advancing or demoting anything.

[Door](../../../../forven/paper_door.py#L61) · [Default list](../../../../forven/policy.py#L226) · [Gate](../../../../forven/policy.py#L5269) · [Step handling](../../../../forven/gauntlet/tasks.py#L2880) · [Status](../../../../forven/gauntlet/status.py#L286) · [Transition cases](probes/door_regression.py) · [Other controls](probes/gates_regression.py)

## D02 Invalid protected cutoff

**High · F04 · Research controls.** With five existing family receipts and the limit exhausted, the settings handler accepted a blank or invalid manual date. Readback still reported `enabled=true` and `paper_mode=enforce`. The holdout engine returned `off`, the live-stage read-only gate returned no blocking reason, and the research read cutoff became absent. The valid date control preserved the constraint. New selection plans separately reject an invalid configuration, so this does not demonstrate unrestricted end-to-end promotion. No protected data was read or submitted. The five receipts remained intact.

**Acceptance.** Reject invalid dates before persistence. Treat enabled but unreadable stored policy as a configuration hold at every reader. Keep explicit disablement distinct. Verify settings, research visibility, readiness and transition together without spending a trial. Correct the [frontend fallback of three](../../../../frontend/src/lib/components/settings/ResearchSettingsPanel.svelte#L41) and wording about the default stage while preserving explicit settings and usage.

[Settings](../../../../forven/api_core.py#L2226) · [Date resolution](../../../../forven/research_holdout.py#L105) · [Engine](../../../../forven/robustness/engine.py#L3629) · [Read cutoff](../../../../forven/research_contract.py#L194) · [Selection guard](../../../../forven/gauntlet/settings.py#L117) · [Probe](probes/holdout_regression.py)

## D03 Stricter saved limits

**High · F04, F10 · Settings and risk.** Legacy settings specified $50 daily loss on $10,000 capital and a 0.25% position limit. The effective daily and per-trade values began at 0.5% and 0.25%. Running the startup defaults helper or saving an unrelated cooldown introduced modern keys that shadowed the legacy values. The effective pair became 2% and 1% for mainnet and 2% and 10% for testnet. Read-only access and explicit modern values passed.

This concerns preservation of a stricter saved value. The authorized drawdown and daily ceilings of 20% and 6% on mainnet and 25% and 8% on testnet held in the existing checks. Testnet retains a separate operator kill-switch toggle.

**Acceptance.** Resolve units and legacy precedence from the raw profile before merging defaults. Preserve the tighter applicable value through two startups, unrelated saves and readback. Compare the actual risk helper on each network. Do not rewrite a real profile as part of this test.

[Seeding](../../../../forven/api_core.py#L1310) · [Settings save](../../../../forven/api_core.py#L2320) · [Effective limits](../../../../forven/exchange/risk.py#L193) · [Probe](probes/controls_regression.py)

## D04 Exposure during a halt

**High · F14 · Execution.** In the incumbent shared-account path, an authorized operator chose `trade_to_books` with four units on the books and a flat synthetic wallet. The normal entry check denied trading. The handler still sent a four-unit non-reduce instruction to the recording SDK under each of the kill switch, daily loss halt, operator pause and startup recovery. A genuine rate-limit refusal followed by a newly active kill switch also allowed another attempt. The unrestricted case and a one-unit reduce-only correction under halt passed.

This requires enabled netting, a matching mismatch snapshot and sufficient liquidity. The fixture models an already authorized signer. It exercises the operator handler directly. An unarmed installation, normal authentication and independent stop checks can still block work.

**Acceptance.** Recheck fresh trading eligibility before every exposure-increasing leg and retry, including any leg beyond flat. Preserve verified reductions, protective orders and emergency exits. Test halt changes during the quote, immediately before dispatch and after a refusal.

[Resolve action](../../../../forven/routers/live_netting.py#L89) · [Dispatch](../../../../forven/live_netting.py#L2466) · [Risk state](../../../../forven/exchange/risk.py#L6886) · [Probe](probes/orders_regression.py#L379)

## D05 Lost exit claims

**High · F14 · Execution.** The non-netted reconciler read a trade, an immediate-or-cancel close recorded a pending claim and lost its response, then a metadata refresh saved its older copy of `signal_data`. Reconciliation reported success. The next close made a second reduce-only attempt with another client ID. Stop refresh affected strict and legacy lots. Entry refresh affected legacy lots. In a separate legacy case, a wallet update from two units to one changed the lot before its own partial receipt could settle. The equivalent partial close without the intervening refresh settled correctly.

**Acceptance.** At commit, reload the lot and merge only fields owned by the writer. Reject a conflicting version. Preserve original quantity, owner, claim and client ID until a verified outcome settles the child and residual exactly once. Exercise restart after each write and ensure stale reads cannot cancel, erase or replace newer holds.

[Entry and protection refresh](../../../../forven/exchange/risk.py#L3761) · [Metadata update](../../../../forven/exchange/risk.py#L4841) · [Lot verification](../../../../forven/scanner.py#L11554) · [Probes](probes/orders_regression.py#L152)

## D06 Wallet and receipt identity

**High, conditional · F14 · Execution.** With a strict position opened on wallet A and credentials now resolving to B, reconciliation rejected the mismatch, but the first direct kernel, force and manual helper exits routed to B. A matching synthetic fill closed A's local trade. The kernel also attempted protection cleanup on B. Normal venue settings restrict owner changes while exposure exists, and reviewed desk requests add current-position checks. This case concerns pre-existing drift, including after restart. It does not demonstrate a change through the guarded settings screen.

Two related tests supplied a replacement wallet with compatible net exposure or a deliberately contradictory ETH buy receipt for a BTC sell. Emergency settlement credited the wrong local lots. The carry sweep could also send an adjustment on the replacement account with matching exposure and no tracked stop, or clear BTC carry on the contradictory receipt. Ordinary matching controls passed. The contradictory payloads are defensive tests of adapter validation.

**Acceptance.** Bind the original account and lot before the first ordinary signature, cancellation or cleanup. Check account, instrument, direction, order, quantity and applicable order constraints at settlement. Keep emergency risk reduction possible. Leave unattributed fills and conflicting claims pending reconciliation.

[Close routing](../../../../forven/portfolio/maker_close.py#L35) · [Dispatch](../../../../forven/exchange/hyperliquid.py#L2748) · [Settings guard](../../../../forven/control_plane/venue_settings.py#L72) · [Emergency attribution](../../../../forven/exchange/risk.py#L6588) · [Carry](../../../../forven/live_netting.py#L2231) · [Probes](probes/orders_regression.py)

## D07 Ambiguous adjustments

**Medium · F14 · Execution.** Two explicit manual repair attempts with a lost response and stale positions produced two submissions in both directions. Against target four, if both attempts filled the modeled balances would be five from three or three from five. The [operating guide](../../../EXECUTION_UPGRADE.md#unconfirmed-maker-closes) already instructs the operator to check history before retrying. Separately, a carry timeout mentioning order `4290000` caused three attempts under one client ID. A real HTTP 429 refusal control behaved as expected. Neither case proves multiple fills.

**Acceptance.** Record a durable intent per account, operation and leg before dispatch. On an uncertain response, resolve by receipt or hold for review across restart and operator retry. Only classify confirmed rate-limit responses as refusals. Do not turn an order identifier in timeout text into retry authorization.

[Rate-limit classifier](../../../../forven/exchange/hyperliquid.py#L107) · [Retry](../../../../forven/exchange/hyperliquid.py#L232) · [Manual repair](../../../../forven/live_netting.py#L2490) · [Probes](probes/orders_regression.py#L331)

## D08 Evidence identity at review

**High · F02, F03, F13 · Research and portfolio.** A fresh paper comparison could accept another run’s equity series under the accepted path. In one case three real synthetic RSI backtests each produced at least 20 trades and complete funding. Replacing SOL’s equity file with BTC’s invalidated the old receipt, as intended. A fresh comparison bound the substituted data, changed `redundant_correlated_twin` at +1.0 into `PASS` at about −0.77 and considered the new receipt current. The smaller fixture reached −1.0. The probe measured only the enforced comparison. It did not submit a full promotion.

**Acceptance.** Bind the approved series to its content, result, asset, dataset, parameters, engine, strategy and window when produced. Verify that identity again at selection and use. A changed file must require new review of the correct result. Preserve cache invalidation and valid independent curves.

[Resolver](../../../../forven/gauntlet/portfolio_fit.py#L145) · [File checks](../../../../forven/gauntlet/portfolio_fit.py#L300) · [Freshness](../../../../forven/gauntlet/portfolio_fit.py#L632) · [Generated evidence](probes/counterdata_regression.py#L159)

## D09 Sizing at the last send

**High · F01, F02, F14 · Execution and portfolio.** In the opt-in shared allocator with the incumbent signer, a $10,000 account, 20% share, 2% allocation, 2× leverage and $100 price give 0.8 neutral units. The recording SDK saw 1.0 despite mismatched asset or result, substituted history, or an extra venue position beside a known peer. The asset and result conflicts are deliberately inconsistent inventory. A detected reconciliation discrepancy can block additions. A previously clean reconciliation can remain current after the account changes.

During quote retrieval, cutting the share from 20% to 10%, adding a peer or losing a curve left the old 1.0 order intact. After a confirmed 429 and a share cut the retry still requested 1.0. Empty and opposing books sized to 1.0 and a measured correlated peer to 0.666 as expected. Global trading and authorization checks were modeled as satisfied. The separately fenced portfolio signer was outside the demonstration.

**Acceptance.** Bind each open peer and reservation to the evidence actually supporting the trade. At each send and retry, recheck account, position set, policy version, live share, evidence and sizing. Hold or recompute within the new bound if any dependency changed. Keep measured reductions even when other peers are unknown.

[Peer lookup](../../../../forven/shared_pool.py#L228) · [Book validity](../../../../forven/portfolio/book.py#L49) · [Scanner](../../../../forven/scanner.py#L8861) · [Dispatch](../../../../forven/exchange/hyperliquid.py#L2054) · [Risk recheck](../../../../forven/exchange/risk.py#L1313) · [Probe](probes/portfolio_regression.py)

## D10 Pinned results change

**High · F03, F13, F15 · Data.** Two distinct time boundaries failed.

- With an hourly manual backtest pinned at 20:30 UTC, after appending later data, the same request used the final 20:00–21:00 candle. The underlying pinned simulation went from 500 to 501 bars at minutes 00, 30 and 59. The lower-level reader uses inclusive opening timestamps. At scoring time eligibility must account for the close. Ordinary dated validation separately ends earlier at a full-bar calendar boundary.
- A dated quick screen tolerated one missing historical bar. After the first result, a simulated worker interruption, a backfill, stale-step recovery and a real retry, the same workflow used a different dataset checksum. Both attempts passed, used the same pin and calendar and returned 139 trades. The raw `total_return_pct` changed from roughly 2.13629 to 2.17549 in the original exercise. The checksum makes the change observable. Existing-value correction and completed-history controls held.

**Acceptance.** Exclude bars that had not closed at the decision time. Bind first-seen membership or an immutable series manifest at the pin. A retry must reproduce the original inputs or explicitly stop for a reviewed new run. Keep valid correction history and causal date windows.

[Pin contract](../../../../forven/api_models.py#L157) · [Revisions](../../../../forven/dataeng/revisions.py#L492) · [Scoring](../../../../forven/strategies/backtest.py#L2079) · [Calendar](../../../../forven/gauntlet/history.py#L32) · [Loader cases](probes/history_regression.py) · [Workflow retry](probes/counterdata_regression.py#L56)

## D11 Confirmation and policy changes

**High · F05, F12 · Probation.** The web dialog displayed a 25% first-live tier. Its request contained only `{"confirm":"PROBATION"}`. On the same synthetic $3,000 wallet a separate authorized settings change lowered the pool share from 20% to 7% before submission. The server computed a new 75% tier and accepted the old confirmation. The modeled pre-rounding amount changed from $15 to $15.75. Replacement-wallet cases also passed with changed terms. A different strategy disabled the button. A change after the server captured its own preflight quote was caught.

There is a second timing gap. After a five-trade history satisfied a minimum of three, the minimum changed to ten during the next lot read. A fresh check showed five of ten and failed. The earlier eligibility decision still combined with the new quote to register a 50% trial. The cases exercised local registration in a configured pool profile with independent evidence and account checks supplied by fixtures. They did not send orders.

**Acceptance.** Bind confirmation to the reviewed account, strategy version, evidence, policy, terms and tier. Reject any mismatch and request fresh review. Check the paper minimum against the same version at commit, preserving all existing server-side checks.

[Dialog](../../../../frontend/src/lib/components/probation/ProbationPanel.svelte#L490) · [Client](../../../../frontend/src/lib/api/probation.ts#L369) · [Preflight](../../../../forven/probation.py#L1939) · [Writer](../../../../forven/brain.py#L2648) · [UI probe](probes/offer.test.ts) · [Terms](probes/offer_regression.py) · [Minimum](probes/admission_regression.py#L145)

## D12 Evidence behind permission

**High for settlement, conditional for old data · F05, F12, F13 · Probation and portfolio.** Seeded strict acknowledgements identified entry order 10. Changing the costed entry and matching fills to order 999 while retaining quantity and price still allowed the settlement helper to grant full permission. Separately, correcting exit evidence after a valid settlement invalidated cost verification while the permission reader still returned 100%. These SQL-injected conflicts prove a local consistency gap. Open-order confirmation checks identity, other risk checks still apply and no ordinary correction workflow or actual order was demonstrated.

In synthetic legacy paper rows, a nonnumeric pending fee, a partial flag or pending reconciliation made performance partial. The local admission path still accepted the row with a stubbed existing positive holdout. With a missing result, the pending fee also reached a recording holdout request. An explicit `close_incomplete` blocked it. Ordinary paper writers usually provide numeric fees and different partial-close fields. No protected test was executed.

**Acceptance.** Match the acknowledged fill and verified costs to the same order and cycle. Invalidate prospective permission on correction. Use one completeness rule before checking trial eligibility or requesting any protected work. Keep previous receipts and require review of ambiguous records.

[Strict proof](../../../../forven/portfolio/pool_access.py#L391) · [Permission](../../../../forven/portfolio/pool_access.py#L299) · [Paper completeness](../../../../forven/probation.py#L494) · [Holdout ordering](../../../../forven/probation.py#L1649) · [Probes](probes/admission_regression.py)

## D13 Reported returns and readiness

**High for measured returns, medium for guidance · F06, F09 · Accounting and interface.** The scanner can legitimately write modeled net returns on a netted position while allocated funding is unknown. The independently verified receipt lives separately. The performance, journal, daily and overnight readers counted a modeled +$0.94 as a complete winner both when the fee was missing and when verified net was −$0.28. The cost reviewer itself showed unknown or −$0.28 correctly. This is a reporting inconsistency. No promotion was traced to the displayed win.

Other disagreements were visible in the same review.

- A missing stop or $20 balance produced readiness and a notification even though manual start correctly refused. A valid 75% first trial was displayed as graduated because the stage reader recognizes only a subset of tier values. The 50% control passed.
- Within the alert cooldown, automatic resolution of a missing fee suppressed its later recurrence just like operator acknowledgement. A held-only sweep emitted guidance after a concurrent demotion. The verified branch detected the change.
- A known local refusal remained excluded after contradictory nested fill, execution or protection identifiers were injected. A top-level filled quantity invalidated it correctly. This is a defensive historical-data case. It does not establish an actual fill after refusal.

**Acceptance.** Clearly separate modeled and verified net across the same population. Keep incomplete measurements out of confirmed wins. Derive readiness and tier labels from executable terms. Recheck eligibility before alerting, distinguish automatic recovery from operator acknowledgement and reopen conflicting evidence.

[Scanner](../../../../forven/scanner.py#L5175) · [Return reader](../../../../forven/trade_accounting.py#L175) · [Verification](../../../../forven/probation_costs.py#L455) · [Sweeper](../../../../forven/probation_costs.py#L577) · [Tier recognition](../../../../forven/portfolio/pool_receipts.py#L65) · [Cases](probes/admission_regression.py#L200)

## D14 Paid work inside a local agent task

**High · F08 · Agent billing.** A seeded Strategy Developer used local LM Studio in an automatic paper profile. A prior synthetic receipt had exhausted an opt-in $0.07 daily cap. With ordinary model enforcement and an authorized cached artifact, `extrapolate_strategy_spec` sent the cached text to the recording OpenAI transport for `gpt-5.2`. Only the local turns added reservations and ledger entries. The tool calls the general text client without the agent billing context. A direct paid call was held. Disabling the tool, disconnecting the selected paid provider, removing the cache, or leaving the headless worker in manual mode stopped the nested request.

The profile must have a connected and selected provider and a role with the tool grant. The [billing guide](../../../agent-research/agent-billing-recovery.md) excludes independent consumers, but this dispatch arose from a worker tool during an agent task.

**Acceptance.** Carry the task, grant, provider policy and billing identity into every nested model dispatch. Reserve the verified bound before handing text to the transport. Hold if it cannot fit or cannot be priced. Settle exactly once. Verify exhausted, concurrent, disconnected and free-only cases.

[Agent tool](../../../../forven/agents/tools_research.py#L718) · [Nested client](../../../../forven/strategy_extrapolation.py#L38) · [Billing check](../../../../forven/agent_billing.py#L361) · [Seeded-role probe](probes/agentcontrol_regression.py#L197)

## D15 Brain and tool recovery

**High · F07, F08 · Agent runtime.** A scheduled Brain cycle appended a line to both temporary workspace roots. After the next connection failed, or execution stopped after a successful write, a retried cycle received the original prompt without its prior effect. When the model requested the same append under a new tool ID, each root ended with two lines. A manual-mode operator cycle via the run-now API also duplicated with one task in the queue. Interactive chat excludes this write tool. Clean cycles wrote once. A capped ambiguous read was held correctly.

Two narrower failures matter for the same repair.

- Advancing the recovery clock by 37 minutes crossed the default stale threshold inside the Brain runtime window. The stale owner still executed its second write after requeue. A direct cancellation fixture also demonstrated a missing between-tool ownership check.
- Delaying the verification read after a real append made the tool registry return a timeout string. The model requested a retry and the worker finished as done with 60 characters instead of 30. Both the one-second probe and the ordinary 120-second timeout reproduced this.

**Acceptance.** Persist the effect intent and verified outcome across turns, including after billing settles. Recheck the current claim and grants before each mutating tool. Reuse a proven effect or hold uncertain completion for review. Do not deduplicate legitimate repeated operator instructions by text alone.

[Tool loop](../../../../forven/agents/runner.py#L736) · [Timeout conversion](../../../../forven/agents/tool_registry.py#L852) · [Worker](../../../../forven/runtime_worker.py#L979) · [Recovery](../../../../forven/db.py#L6643) · [Workspace cases](probes/agentcontrol_regression.py#L317) · [Queue cases](probes/agents_regression.py#L262)

## D16 Disabled Brain still runs

**High · P0-10 · Agent runtime.** An operator queued a cycle, the worker claimed it before sending, and the operator disabled Brain. The API showed it disabled and returned 409 on a fresh request. Two recovery passes requeued one item then zero. Both headless and Discord-owned workers independently completed the recovered cycle, each with two recorded model calls and two usage receipts. In ordinary semi-auto paper mode an empty queue also started a fresh keepalive while Brain was disabled. Manual and supervised semi-auto keepalive controls remained idle. A disconnected provider and an operator-paused Bot Factory instance remained stopped through two recovery passes.

**Acceptance.** Enforce current enablement at keepalive creation, recovery, claim and dispatch for both workers. Preserve pending evidence and stop future side effects while disabled. Require explicit resumption where an earlier outcome is unknown.

[Run-now guard](../../../../forven/api_domains/brain_console.py#L300) · [Claim](../../../../forven/db.py#L6461) · [Keepalive](../../../../forven/runtime_worker.py#L1413) · [Discord worker](../../../../forven/bot.py#L1823) · [Probes](probes/integration_regression.py#L53)

## D17 Notifications and approvals

**High for unintended delivery, medium for stale work · P0-10 · Operator controls.**

- With notification level Off persisted and read back, an ordinary manual task completion queued a Brain reply to `general` without a selected channel. The headless worker sent that text to a recording webhook. An optional scheduled summary did the same. The normal notification service correctly stayed local. The [interface promise](../../../../frontend/src/lib/components/settings/NotificationChannelsCard.svelte#L183) covers Discord delivery.
- The Discord-owned worker stored a two-element text and usage result where a string was expected and failed to deliver the scheduled response even when enabled. This is a distinct worker contract issue.
- Deleting a custom agent removed its task while leaving the approval. Marking that approval user-completed still returned success and queued a user-sourced Brain callback for missing work. The valid-task control produced one callback and rejected a replay.

**Acceptance.** Use a single delivery check immediately before outbound sends, including callbacks. Normalize the runner return type identically in both workers. Require a current task and owner and a successful conditional update in the same transaction as the approval and callback receipt. Invalidate stale approvals when retiring tasks.

[Approval](../../../../forven/control_plane/approvals.py#L1250) · [Agent removal](../../../../forven/agents/manager.py#L399) · [Delivery](../../../../forven/runtime_worker.py#L1037) · [Response handling](../../../../forven/bot.py#L1823) · [Probe](probes/integration_regression.py#L231)

## D18 Scheduled work after interruption

**Medium · F07 · Scheduler.** A supported custom `brain_invoke` job enqueued a task. Simulated interruption before updating the schedule left the due slot outstanding. After stale lock recovery a second pending task appeared for the same slot. The clean control kept one. This payload is not a seeded default. A separate switch-to-manual test using a recording job handler showed that dispatch sampled mode only once for the batch. The real system-task path can still mark queued work `paused_manual`. The test does not prove model execution while paused.

**Acceptance.** Bind each enqueue to the job and due instant transactionally. Recheck operator mode before each dispatch. Verify interruption between insertion and schedule update, stale completion and intentional later runs.

[Enqueue](../../../../forven/scheduler.py#L1574) · [Dispatch](../../../../forven/scheduler.py#L2695) · [Downstream mode policy](../../../../forven/system_mode_policy.py#L54) · [Probes](probes/agents_regression.py#L91)

## D19 Migration order

**Low · F12, F16 · Settings.** In an unmigrated partial profile with a saved 0.95 confidence threshold and an absent enable switch, reading settings first persisted the missing switch as false. The readiness migration treated that as an old explicit value and changed it to true. Migration before read, the usual startup order, kept the missing default off. Fresh, already-migrated and automatic-demotion controls passed. This edge matters for a pre-migration read or an interrupted startup.

**Acceptance.** Preserve the distinction between missing and explicitly saved settings across reads, migrations and two restarts. Keep the deferred defaults unchanged.

[Read repair](../../../../forven/policy.py#L959) · [Migration](../../../../forven/readiness_checks.py#L143) · [Cases](probes/defaults_regression.py#L65)

## D20 Archive status race

**Medium · F17 · Storage.** The first full backend run failed while polling a transfer status file. An open detected a regular file with no remaining links while the worker replaced its record. The worker’s terminal record correctly described a failed SQLite check. The original 16 bytes remained intact, zero bytes were verified or freed, and no archive or catalog entry was created. The trace establishes the final lookup failure. The number of natural replacements is unknown.

A second full run failed in a different test, while polling manual backup progress. Its worker verified one file and freed 1,699,840 bytes as intended. I restored all three synthetic archives, matched their hashes to the catalog and checked the SQLite files. Both original failing cases passed individually. The first whole-file rerun passed all 29 tests. A second whole-file rerun exposed the same status exception in two other cases. Their durable results preserved both changed preview files, the newest offline backup and the active records. Three additional archives restored and matched their catalog. No loss was observed.

Injecting zero or two stale lookups recovered immediately. Three exhausted the read guard and produced HTTP 400. A new poll returned the durable SQLite error. The UI stops polling after an error and offers retry. These characterization cases intentionally document the current response.

**Acceptance.** Keep all path, link and record-integrity checks. For transient replacement only, consider brief bounded backoff or a retryable status response. Synchronize the retention assertion with worker completion. Never retry the write or transfer on a status failure.

[File guard](../../../../forven/result_artifacts.py#L139) · [Read loop](../../../../forven/storage_archive/store.py#L114) · [Operator handler](../../../../forven/control_plane/storage.py#L109) · [Frontend](../../../../frontend/src/lib/components/settings/blocks/StorageArchiveBlock.svelte#L181) · [Characterization](probes/recovery_regression.py)
