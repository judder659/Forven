# Phase 2 · What changed and what the tests established

[Five-phase plan](../agent-research-implementation-plan.md) · [Implementation checklist](phase-2-experiment-review.md) · [Workflow map](operator-capabilities.md) · [Current audit](phase-2-audit.md) · [Original verification record](phase-2-checks.json)

**30 December 2026 UTC · Disposable paper profiles only · Off by default**

Suppose you come back after a week and Forven says it tested whether the research queue could handle more work. You need to know what it changed, what it compared, whether it counted low-quality work, what got worse and whether you can trust its recommendation. This pilot makes those questions answerable for one setting and one strategy. It keeps the measurements, objections and decisions together in **Agents → Missions**.

**Correction after the [independent audit](phase-2-audit.md).** The earlier estimate of a 74–94% throughput improvement assumed the same Strategy Developer could run several tasks simultaneously. The headless worker runs one per identity. Raising the number of admitted ideas from two to four improved the rate by **0–2.19%**, below the required 10% on every queue. Both settings produced 11 useful investigations per queue. Keep the current setting on this evidence. The operator profile was untouched.

## What you can try

Use a clean disposable installation with its own home, profile, data, results, strategies, workspace, memory and keys. See the [first-run checklist](../FIRST_RUN_CHECKLIST.md) and [isolation and recovery rules](../UPGRADE.md). Keep the system in Manual mode for this exercise. Use an enabled Simulation Agent. A normal worker must be running to pick up queued work. A control-plane-only API can show history without executing a study.

In the disposable processes only, set `FORVEN_RESEARCH_MISSIONS=1` and `FORVEN_RESEARCH_PHASE2=1`. Use `FORVEN_EXECUTION_MODE=paper`, `FORVEN_SUPERVISED_PAPER=1`, `FORVEN_ALLOW_MAINNET=0` and `FORVEN_ALLOW_PROPR_LIVE=0`. Restart the API and worker normally. Both switches are needed for new Phase 2 work. The Phase 2 switch also changes new paired discovery assignments on profiles that already permit autonomous generation.

1. Open **Agents → Missions**. Choose **Settings replay**. It fills in the question and a one-experiment, zero-dollar budget. Review the exact two-to-four comparison. Save the draft, then choose **Start mission**. It cannot edit your saved configuration.
2. Open the result. Compare the primary and confirmation queues. All four were used during development, even on a fresh installation. Expand **Cost, scan delay and wasted work** to read the gain on each queue, useful results and measured scan delay. A measured rejection counts as useful work. An undersized observation does not. Check the restoration message below the results.
3. Under **Plan and evidence → Read frozen plan**, find the scan delay limit in **Workload limits**. Compare it with the measured delay. Check the effective setting, costs, dates and evidence. The record also identifies earlier observations on this profile. A started trial without a verified result stays unconfirmed. Closing a partial study keeps the measurements and shows skipped runs.
4. Under **Evidence review**, choose **Request review** and give a reason. The confirmation shows the evidence revision and separate free allowance. The saved critique asks whether the result would transfer to another queue. Use **Ask Simulation Agent** for a readback of the cited measurements or write your own response. Either uses the single reply for that objection. The operator who commissioned the comparison can record a disposition. The recorded author cannot settle a material objection to its own work. A required missing measurement or invalid test needs a new revision. Open **Review history** to see earlier cancellations and the reason for requesting a readback. A response cannot start a test.
5. Return through **Runs** or the saved mission link. Compare the original 16 simulated usage units with the separate 40 for review. Reloading, a stale tab or a lost command response cannot silently commission another review.
6. For a different outcome, create a **Strategy comparison** with **Fill demo example**. The generated data and fixed rule produce the negative result below. A negative result can close the investigation without a review. You can still request a separate review later.

Editing the question describes the operator's objective. The server still runs the displayed design. The [workflow map](operator-capabilities.md) covers 20 workflows and distinguishes available services, missing experiment support, permissions and actions with external effects. An idea can come from any of them. The two studies above are the only mission templates in this pilot.

## The two results

### A higher admission limit missed the target

The [study](../../forven/research_missions/settings_study.py) changes `research_settings.strategy_creation_max_in_flight` only in disposable copies. It calls the normal settings service, checks the effective value, exercises the real scheduler admission and claim paths and verifies restoration to two in a fresh process after each pair. The [replay](../../forven/research_missions/settings_study_replay.py) supplies synthetic replies, service times, shared-writer delay and cost. Each side has four host slots, 12 daily admissions, the same 12 jobs and the same spend ceiling. Each queue is different. Each setting runs once on each queue. Order alternates to expose order effects.

| Queue | First setting | Minutes with two | Minutes with four | Gain in valid results per active hour |
| --- | --- | ---: | ---: | ---: |
| Primary 1 | Two | 176 | 176 | 0.00% |
| Primary 2 | Four | 187 | 183 | 2.19% |
| Confirmation 1 | Two | 215 | 215 | 0.00% |
| Confirmation 2 | Four | 216 | 215 | 0.47% |

Every run produced 11 distinct useful outcomes and one with too little evidence. The minimum was 10 per side. Modeled cost per useful result rounded up to 2,182 micro-USD against a 2,500 limit, with zero failures or duplicates. The worst 95th-percentile scan wait was 24 ms at each setting against a 100 ms limit. Modeled gain across the two primary queues was 1.11% and across the other two it was 0.23%. These are the same workloads rerun after correcting the simulator. They provide a regression check and cannot count as fresh confirmation.

Only one job could run at once. The higher limit admitted work earlier and raised the maximum number waiting from one to three. That increased the longest recorded queue wait from 28 to 59 minutes. Look at the matched job starts as well. **Eleven started sooner, 37 at the same time and none later.** An earlier admission starts the wait clock sooner.

The replay checks for new admissions every 15 minutes. The balanced preset uses 30 minutes. It also models immediate dispatch when the developer becomes free. The [cadence tests](../../tests/test_research_replay_cadence.py) show how changing the interval can change the answer. A future study should start from the actual effective settings, match the workload and hardware, check for regressions under load and state how to reverse the change. Require new evidence after adoption before attributing any improvement to a setting.

### A strategy change that failed its own test

The [strategy study](../../forven/research_missions/experiments.py) asks whether adding a volume filter improves an otherwise identical sideways pullback rule. The generated BTC/USDT 4h example uses the existing backtest engine. The primary comparison uses the later 30% of the permitted selection period at normal costs. Each side needs at least 30 closed trades. The filtered rule returned **−14.224% on 32 closes**. Its control returned **−6.437% on 80**. Each side also had one open position at the end. Its value contributes to net return only. The difference of **−7.787 percentage points** contradicts the claim in this sample. The earlier slice and doubled costs are diagnostic. Neither can replace the declared comparison.

The [checks](../../forven/research_missions/strategy_checks.py) compare signals on three prefixes and independently reconstruct the fixed rules on every scored bar. The [receipt verifier](../../forven/strategies/paired_receipt.py) checks which trades should have occurred, including omissions, and reconciles entries, exits, costs and equity. Positive advantages are attributed to UTC weeks of exits and terminal valuations. Removing the strongest week is a calculation at fixed starting capital. It does not simulate re-trading after deleting a week.

Local work requires complete permitted data and funding. An eligible existing registration still requires an explicit handoff to the normal independent validation queue. The tests checked that this preserved the original workflow and trial accounting, with no validation step executed by the reviewer. The new reviewer has no lifecycle authority.

### Separately scheduled strategy work

The [existing scheduler](../../forven/strategy_creation.py) can already assign a paired discovery challenge under its own policy. New opted-in challenges freeze the prior screen, claim, alternative, primary rule, control, costs, sample rule, period, data identities and authorized market pair. The [declaration](../../forven/creation_declaration.py) allows two rules across two markets and two cost assumptions. An eligible registration has one further trade check on the primary market. A failed or interrupted attempt retains its receipts and cannot manufacture a second registration. The operator can inspect task outcomes in Runs.

A BTC-relative comparison explicitly declares BTC as a reference. It stops after eight previews because ordinary single-market validation cannot reproduce the joined reference series. A challenge with registration allows nine previews. Operator-submitted ideas, external research and older assignments keep their established paths. The new pilot adds no schedule or autonomous mission creator.

## What review contributed

The [Skeptic](../../forven/agents/experiment_review.py) uses a scoped identity, `@skeptic`. It cannot take general tasks, chat, use tools, read arbitrary memory or approve work. A user-created `skeptic` retains its own identity. The pilot prepares a [bounded packet](../../forven/research_missions/assessments.py) without the author, objective, persuasive summary, unrelated records or raw source text. Permitted external references remain contextual evidence on the plan. They never count as measured results.

The in-app [review adapter](../../forven/research_missions/review_protocol.py) is scripted. It can cite a failed or missing check and raise a transfer question. It cannot discover new facts. A completed Phase 2 comparison allows one dispatched review call. It has a five-minute window, 32 simulated input units, eight output units and a zero-dollar ceiling. You can request it on the saved comparison after the mission deadline. A cancellation before a verified send allows a new request only if Forven can prove the earlier one was never sent. Once dispatched, the call cannot be retried. It has its own receipt and no model fallback. **Recommendation held** remains in force for all pilot outcomes.

The [local Qwen3 8B evaluation](phase-2-audit.md#skeptic-qualification) yielded eight usable reviews out of 24 with check labels. The model identified three timing errors but gave a wrong conclusion on each. It failed qualification. Requesting a review in the pilot still uses the scripted adapter.

### Blind development exercise

The earlier exercise below tested the benefit of providing **additional evidence**. The summary reader lacked the timing and weekly breakdown. The two setting examples also used a hypothetical parallel worker. The [subsequent qualification](phase-2-audit.md) controls the evidence presented to both groups and identifies each simulated worker policy.

Two fresh development reviewers each read eight [synthetic cases](../../tests/research_review_cases.py) in a single pass with the same instruction and 550-word answer limit. One saw only the scoped measurements and conditions, the other saw those fields plus the deterministic diagnostic rows. Neither saw the [answer key](../../tests/test_research_review_cases.py), the other's answer or the application source. These were separate development assessments using the same model family. Input sizes differed. This exercise cannot estimate production reviewer cost, accuracy or independence.

| Case | Declared interpretation | Summary reader | Reader with checks |
| --- | --- | --- | --- |
| K | Valid gain of 1.3 points | Supported | Supported |
| L | Faster, with 108 ms wait above 100 ms | Rejected | Rejected |
| M | Adequate negative of 0.3 points | Contradicted | Contradicted |
| N | Signal changed on a timing check | Appeared supported | Invalid execution |
| P | Gain of 1.3 points depends on one week | Supported, missed concentration | Supported, flagged −0.8 points without that week |
| Q | 12 closes against a 30 minimum | Inconclusive | Inconclusive |
| R | Simulated gain, 96 ms below 100 ms | Supported in simulation | Supported in simulation |
| S | Gain of 1.3 points falls to −0.3 at doubled costs | Flagged sensitivity | Flagged sensitivity |

The summary reader classified seven of eight outcomes and caught three of five material problems. The reader with checks classified eight and caught five. Neither raised a material false alarm on K, M or R. The checks supplied the timing and weekly evidence that changed the interpretation. **Zero additional verified issues** came from the reviewers beyond those checks. The scripted adapter reproduced five material flags and two minor transfer questions. No operator, spending or trading decision followed from the exercise.

## Recovery and rollout

- The additive `2026_12_research_reviews` migration preserves Phase 1 plans, reports, evidence and limits. It never labels an old result independently reviewed. Unfinished work pinned to a changed engine can stop for a new declaration. Starting a new revision preserves the previous attempt and usage.
- With a saved reply and an unsettled receipt, **Settle saved review receipt** can finish the original critique if its deadline, evidence, role, account and task are still valid. It sends no new request. **Cancel review** stops publication. A verified late charge still counts. An unconfirmed send stays held without an invented zero or an automatic retry.
- To contain the pilot, turn off `FORVEN_RESEARCH_PHASE2` for both the API and workers. New Phase 2 actions stop. History, stop controls and receipt handling remain available. Turn off `FORVEN_RESEARCH_MISSIONS` for all directed work. Recheck already queued tasks, outstanding calls and existing independent schedules before restarting. For binary rollback, restore the pre-upgrade backup in a separate location using the [recovery guide](../UPGRADE.md).
- Independent review of the implementation identified stale registration parameters, moving selection cutoffs, a misleading success label, partial trials, ambiguous billing and stale input changes after dispatch. The [regressions](../../tests/test_research_reviews.py) and [source checks](../../tests/test_research_review_sources.py) cover these alongside the [paired creation tests](../../tests/test_creation_declaration.py). The [verification record](phase-2-checks.json) records the tested files, skips, faults, environment and limits.

## What passed in the original pilot

The [verification record](phase-2-checks.json) identifies the tested source by SHA-256 beginning `6dc29bb870ecbace`. Only documentation changed after the freeze. All runs used isolated Linux profiles. The Phase 2 changes leave the exchange package untouched.

| Check | Result | Limit |
| --- | --- | --- |
| Backend | 16,576 passed across the parallel and serial suites. Preflight, settings, workflow coverage and Ruff passed | Three custom strategy imports and one Windows junction test skipped. Five Discord dependency warnings about `audioop` |
| Interface | 1,721 unit tests, 93 packaged and 92 development browser tests passed. Svelte reported zero errors and warnings | Chrome on Linux |
| Fresh install | The installed wheel ran both studies and both scripted reviews. All four records survived restart. The static build verified 35 pages. Six bundled series matched expected signals across 492 windows | Control-plane-only startup reported missing worker heartbeats as expected. The parity fixtures contain 72 known gap intervals |
| API and worker | Both operator submissions ran in Manual mode through four separate worker processes. Replayed commands produced four usage entries in total. A cited response and escalation left endorsement on hold | After an idle restart normalized a minimal fixture, 33 monitored tables remained unchanged. Three synthetic accounting markers still counted as two spent tests. No protected test ran |
| Interruption | Six forced exits each survived recovery and a second restart. Two reviews completed from saved evidence. Three settled but stayed blocked. One retained an unresolved reservation | The clock advanced in the test. No real provider request, additional send or inferred charge |

**Planning decision.** Keep review optional and keep the Phase 2 allowance provisional. The [independent audit and model qualification](phase-2-audit.md) supersede the original throughput and closed-trade claims and record the current verification results.

## Decisions still open

1. The maintainer owns [D](../phase-0-implementation-plan.md#development-gate-d). The operator still needs an unguided read of the interrupted [M8 example](phase-1-pilot.md#try-the-comparison) and a separate Phase 2 readback. The first explanation of Mission A was guided.
2. Before enforcing review, require sound judgment and verified value beyond the checks on genuinely unseen evidence. A changed candidate needs a new evaluation. A successful test of receipt handling or the internal eligibility policy cannot qualify a live publication path.
3. [Phase 3](phase-3-memory-and-discovery.md) covers research memory, portfolio gaps and keep, replace or retire comparisons. [Phase 4](phase-4-coordination.md) covers autonomous starts and weekly accountability. This build does not commission those investigations on its own. It cannot apply a setting or retire a strategy on the strength of a study.
4. Keep distribution and broad autonomy on [release hold](release-readiness.md). Windows and desktop qualification, external providers, operator acceptance, the 24-hour release soak and the proposed seven-day unattended paper exercise remain outside the evidence here.
