# Directed missions · Pilot record

[Implementation checklist](phase-1-directed-missions.md) · [Runtime and provider trace](phase-1-runtime.md) · [Verification record](phase-1-checks.json) · [Five-phase plan](../agent-research-implementation-plan.md)

**30 December 2026 UTC · Disposable paper pilot only.** The implementation answers one fixed question in Agents. In the generated sample, the filtered rule did worse by **7.787 percentage points**. The mission completed, preserved the evidence and stopped. It used one experiment, one zero-cost simulated request and no protected test.

**Decision.** Keep the switch off by default. The operator exercise below and the maintainer's [development decision](../phase-0-implementation-plan.md#development-gate-d) remain open. The implementation request covered development and isolated checks. It granted no rollout, deployment or approval of the next phase. [Release qualification](release-readiness.md) remains on hold.

## Try the comparison

Use a clean, disposable copy with a separate home, profile, market data, results, custom strategies, workspace, keys and bot memory. Keep credentials and operator files out of the copy. See the [first-run checklist](../FIRST_RUN_CHECKLIST.md) and [profile recovery guide](../UPGRADE.md).

1. In that copy only, start the API and its worker with `FORVEN_RESEARCH_MISSIONS=1`, `FORVEN_EXECUTION_MODE=paper`, `FORVEN_ALLOW_MAINNET=0` and `FORVEN_ALLOW_PROPR_LIVE=0`. Use `FORVEN_SUPERVISED_PAPER=1` for the exercise. Use Manual mode and an enabled Simulation Agent. A control-plane-only API has no comparison worker. A queued task will wait for the runtime owner.
2. Open **Agents → Missions** and choose **Fill demo example**. Inspect the data source, claim, control and limits. This example allows two experiments, 100,000 combined input and output tokens, $10 of model usage and 48 hours. The limits are examples. A $0 limit also works with this provider. The first completed comparison ends the run even if capacity remains.
3. Choose **Save draft**, review the exact question and select **Start mission**. A draft cannot dispatch. The question describes the operator's objective. The engine always tests the displayed volume filter on BTC/USDT 4h. Editing the text cannot select a different strategy, request another market or grant tool access.
4. **Pause** prevents the next effect. An in-progress measurement may finish recording. Check pending stops before changing the question or resuming. The deadline keeps running. An amendment preserves earlier evidence. A changed question or source starts a linked revision only after explicit authorization. **Cancel mission** ends further work. **Close with report** retains an incomplete result.
5. Reopen the saved link at `/agents?tab=missions&missionId=…`. Under **Plan and evidence → Read frozen plan**, inspect the original question, rule, dates, timing, costs and disproof rule. **Diagnostic comparisons** shows the other partitions and cost runs. **Limits and usage**, **Attempts** and **Timeline** show what happened. The linked task returns to this mission.
6. If a receipt is held, **Reconcile usage** applies only a matching stored response. A separate **Resume** decision is necessary. An absent or disputed receipt stays visible for investigation. A reload, a timeout and a new UTC day cannot free that reservation. A lost command reply has an explicit same-request retry. A changed version requires fresh intent.

**Human acceptance, still open.** Give a person who did not operate the worker the saved link, without transcripts or this answer key. Ask them to identify the claim, matched control, outcome and sample, spend, outstanding work, stop reason and next permissible decision. Repeat with a held receipt. Record the candidate, date, operator, misunderstood fields and disposition here before deciding on Phase 2. Automated keyboard and screen-width checks cannot supply this sign-off.

**First walkthrough · 30 December 2026 UTC · `f1c0e0ef767bf318`.** The facilitator opened Mission A and asked the project operator to interpret the report. The operator first wanted to understand what a mission does and why it belongs in Forven. No individual field was assessed. Mission A now serves as a guided example. The interrupted case and independent acceptance remain open.

**Operator feedback.** The operator wants agents that exercise better judgment, collaborate and take more initiative. The fixed comparison demonstrates how the app runs and records work. It leaves open whether agents can choose a useful question, challenge one another’s conclusions and decide when to stop without step-by-step direction.

**What autonomy means to the operator.** In full Auto with research authorized, the operator expects Brain to choose and start useful investigations without a typed question or an approval for each mission. The operator can still suggest an idea. The [Phase 4 research modes](phase-4-coordination.md#b3-modes-grants-and-operator-decisions) already cover this distinction. The directed walkthrough did not exercise autonomous research.

**Returning after a week.** The operator wants to see which portfolio weakness the team found, what it built to address it and how far each candidate progressed without prompting. A qualifying new strategy could be running in paper. A strategy with sufficient evidence could progress to live probation or graduate under separately authorized [probation controls](../../forven/probation.py). A week is the reporting interval. Each strategy still has to earn its own progression. The operator expressed a goal and granted no new trading permissions.

**Proposed unattended exercise.** During the [isolated seven-day pilot](release-readiness.md#proposed-pilot-schedule), provide a paper portfolio with a persistent gap and no written research question. Trace the observation through Brain’s choice, developer registration, independent review, validation and the actual paper decision. Verify that the same evidence produces one investigation, a data outage produces no spurious strategy and a failed candidate stays out of paper. Use a separate mature fixture and recording fakes to test probation with and without prior permission. The weekly report should link each outcome to the original gap, show spend and operator interventions, and compare subsequent paper results with the original portfolio over the same dates and costs. Mark the benefit unknown until enough new evidence exists.

**A smaller portfolio is a possible outcome.** The operator also wants recommendations to retire overlapping strategies. In the paper exercise, include two profitable strategies that often take the same trades and a third that adds coverage during difficult periods. Use the existing [portfolio fit checks](../../forven/gauntlet/portfolio_fit.py) to flag overlap. Replay the portfolio with each proposed removal separately and then together, using the same dates, costs and a comparable risk budget. Show the change in net return, shared losses and market coverage. Two strategies can each look redundant while the other remains. Check what would be lost by dropping both. Recommend which to keep, retire or watch, explain uncertainty and defer if the evidence is thin. The recommendation leaves strategy history, allocations and lifecycle state untouched.

**Suggested demonstration.** Give the existing agents and the proposed team the same paper history and research budget. Include an apparent improvement driven by one unusual episode. Check whether the team finds the issue, cites evidence, revises its recommendation and avoids unnecessary work. Record which decisions required operator intervention. This is a proposal for evaluating progress, with no change to the current permissions or acceptance status.

## What the results mean

[Input selection](../../forven/research_missions/experiment_inputs.py) and the [fixed comparison](../../forven/research_missions/experiments.py) bind the dates, code, data fingerprint, both parameter sets, costs and prior evidence before a preview. Both legs use the same starting equity, directions, timing, sizing, exits and bars. The control removes only the volume filter. The primary result is filtered net return minus control net return in the later 30% of selection at normal costs. At least 30 closes are required on **each** leg. Zero or less contradicts the claim at an adequate sample size. The result says nothing about forward profitability.

| Exercise | Filtered | Control | Observed decision |
| --- | --- | --- | --- |
| [Plan's recorded observations](../../tests/test_research_mission_handoff.py) through a local declaration and worker | 42 closes, +0.8% | 45 closes, +1.1% | −0.3 pp, `contradicted`, one experiment |
| Same recorded observations with a small sample | 12 closes, +0.8% | 45 closes, +1.1% | `inconclusive`, one experiment |
| Actual [synthetic engine run](../../tests/test_research_mission_worker.py) | 33 trade records, −14.224% | 81 trade records, −6.437% | −7.787 pp, `contradicted`, one experiment |
| Incomplete input, missing funding or changed selection policy | No valid pair | No valid pair | `blocked` with `untested` evidence. A readiness failure before dispatch consumes no request or experiment |
| [Favorable generated local dataset with an exact developer registration](../../tests/test_research_mission_registered.py) | Positive relative difference | Adequate control sample | `supported_in_scope`. Wait for the operator. An accepted independent workflow stays pending |

**Sample correction from the [Phase 2 audit](phase-2-audit.md).** Each side of the actual synthetic run included one position valued at the end of the period. There were **32 and 80 closed trades**. Both cleared the 30-close floor. The recorded net returns and the negative conclusion stand. New directed runs separate terminal valuations from closes, including when Phase 2 is disabled. Historical receipts keep their original counts.

The two recorded examples use known observations in place of engine output. The actual synthetic run uses seed `20261229`, 210 warmup bars and 3,000 selection bars from 1 January 2020 up to the exclusive cutoff of 15 May 2021 UTC. The checked profile used 4.5 bps fees, 2 bps slippage and funding. Earlier normal costs gave −5.602 pp. Doubling fees and slippage gave +6.036 pp earlier and −2.039 pp later. None of these diagnostics can replace the primary outcome. Four simulations produced four distinct receipts for two rule trials. A retry retains the earlier receipts.

**Local data** requires the approved local 4h price and funding histories, full warmup and a valid research window. It performs no downloads. The optional registered ID is restricted to an eligible, matching developer-owned Rule Engine candidate in Quick Screen. The developer's normal registration may have already created a pending workflow. Only an untouched pending workflow can be reused. A claimed, changed or unverified registration blocks the handoff. The operator can request independent validation only after a favorable local result. The [canonical queue](../../forven/agent_queue.py) records the strategy, workflow, gate evidence, selection cutoff and cumulative trial count together. The mission never registers a strategy, decides a gate, starts probation or places an order. An independent workflow keeps its own controls.

**Metering.** The only admitted provider is `local_fixture / directed-rule-v1`. It returns 12 input and 4 output tokens without network traffic, tools or fallback. One profile call ID owns both the profile and mission allocation. The [charged accounting fixtures](../../tests/test_research_mission_budgets.py) use artificial amounts. With $7 settled and $2 outstanding under a $10 ceiling, one of two concurrent $1 requests won. Applying its $0.60 receipt twice left $7.60 settled, $2 pending and $0.40 available. Token limits and a tighter profile limit held independently. The [provider inventory](phase-1-runtime.md#which-requests-can-enforce-a-limit) explains the unavailable routes. No external provider has been qualified for missions.

## Fault and recovery evidence

Each row describes a controlled interruption or refusal. The tests use isolated SQLite profiles. They neither load live credentials nor draw another protected observation.

| Boundary | Observed recovery | Reproduction |
| --- | --- | --- |
| Before assignment commits | A forced exception rolled back the task, version and command. A retry created one owner. An unrelated match could not supply a task. | [Commands](../../tests/test_research_mission_commands.py) and [dispatch](../../tests/test_research_mission_dispatch.py) |
| After commit, before claim | Two workers raced for the same link. One claimed it. The scheduler and an explicit mission could not both take the final shared slot. | [Worker](../../tests/test_research_mission_worker.py) and [dispatch](../../tests/test_research_mission_dispatch.py) |
| Reservation to possible send | Proven unsent capacity was released on interruption. A possible send without a receipt stayed held across expiry and restart, with no fallback or retry. | [Worker](../../tests/test_research_mission_worker.py) |
| Response before settlement | A matching saved response became reconcilable. A duplicate settled once against the original UTC day. A late response to a held request produced one cursor event. A conflict preserved the original charge and blocked further work. | [Budgets](../../tests/test_research_mission_budgets.py) and [keyboard reconciliation](../../frontend/e2e/research-missions.spec.ts) |
| Preview before checkpoint | One OS process exited immediately after the second committed receipt. A copied, stopped profile recovered in another process and finished with four distinct previews across two attempts, one charge and no workflow. An unconfirmed preview blocked replay. | [Cold restore](../../tests/test_research_mission_recovery.py) and [unconfirmed work](../../tests/test_research_mission_worker.py) |
| Scope or authority changes | A missing prior approval, replaced task, changed fee, stale candidate, substituted diagnostic or changed window prevented the next unauthorized effect or publication. An old lease could not overwrite the winner. | [Dispatch](../../tests/test_research_mission_dispatch.py), [worker](../../tests/test_research_mission_worker.py) and [candidate checks](../../tests/test_research_mission_candidates.py) |
| Workflow commit before reply | Workflow, gate snapshot, prior trial count and command response committed together. A lost reply resolved the same IDs. A revised two-comparison case preserved four rule trials. | [Handoff](../../tests/test_research_mission_handoff.py) and [developer registration](../../tests/test_research_mission_registered.py) |
| Pause, cancel, expire and disable | A running measurement could retain its receipt. No next effect was authorized. A pause retained the deadline. Generic callbacks, approval handlers and Runs could not restart the task. Late charges still settled. | [Worker](../../tests/test_research_mission_worker.py), [commands](../../tests/test_research_mission_commands.py) and [Runs](../../tests/test_api_domains_tasks.py) |
| Disabled and unlinked work | An ordinary operator idea still used its existing claim and billing path. Its first tool effect survived interruption without blind replay. A control-plane-only process started no worker. | [Runtime trace](phase-1-runtime.md) and [compatibility fixtures](../../tests/test_research_mission_dispatch_runtime.py) |
| Reconnect, lost reply and profile isolation | A repeated create returned its original ID. A stale second tab received a conflict. A different profile could not recover the original receipt. Loss of operator access cleared private history. | [API](../../tests/test_research_mission_api.py), [components](../../frontend/src/tests/researchMissions.test.ts) and [browser journeys](../../frontend/e2e/research-missions.spec.ts) |

**Independent processes.** Two separately loaded Python processes shared a fresh profile. Both received the same draft and start receipts. They raced for the task and produced one claim, one attempt, one call, four distinct preview receipts and no registration or workflow. Both stale pause commands were rejected. Both processes could recover the original start receipt after completion.

**Independent database reconciliation.** A read-only check joined the task, experiment, attempt, both reservations, model call and UTC daily projection in four profiles. The upgraded copy, two-process race, supervised runtime and installed wheel each had two operator commands, 14 ordered events, one completed attempt, four unique previews, 12 input plus 4 output tokens, zero charge and no new strategy, legacy backtest result or validation workflow. All four passed SQLite integrity and foreign-key checks.

**Protected counters.** Two additional disposable checks used only synthetic accounting flags in `backtest_results`. [The existing budget reader](../../forven/creation_research.py) counted a spent cancellation and a success, while ignoring an unspent failure. The count remained two after a negative mission, restart and disabled history read. A second profile with one previously spent flag stayed at one across normal developer registration, the positive comparison, the operator hold, restart and acceptance into the same pending workflow. The saved flags were identical and no validation step started. Neither exercise needed protected outcomes or market observations.

**Real runtime check.** A separate API process and supervised runtime owner used a new Manual paper profile. The test used an in-process HTTP transport, disabled external connections and kept unrelated scheduler, Brain and daemon loops inert. This rehearsal let the regular worker claim the task without a direct handler call. The API accepted a repeated Start before and after completion with the original receipt. The worker claimed the queued task after about 3 seconds and completed in about 19 seconds with process isolation enabled for all four backtests. The database held one attempt, one model-call receipt, no strategy and no validation workflow. The process stopped when its API parent closed. These timings describe one run under test load.

## Upgrade and containment

The additive migration `2026_12_directed_research_missions` installs eight tables. It preserves legacy tasks and the original charging journal. On a profile seeded under the earlier working tree, two starts with the new code created one verified pre-migration database backup and one migration record. An unrelated task, a saved setting and a workspace edit survived. The synthetic mission ran once. A fresh process with the switch off returned the same report and totals. SQLite integrity and foreign-key checks passed.

A registered-candidate restart exposed a pre-existing display-number collision. The archived `HYP-LEGACY` row with `H000` could take the first real hypothesis number during startup. [Database initialization](../../forven/db.py) now reserves canonical numbers before assigning missing ones and leaves this legacy bucket in place. Both the [populated profile test](../../tests/test_research_mission_commands.py) and [normal registration](../../tests/test_research_mission_registered.py) check this after reopening.

1. To contain new work, pause or cancel active comparisons, inspect pending stops and disarm the feature on **every** API and worker process. Remove `FORVEN_RESEARCH_MISSIONS` or set it to `0` and restart normally. One browser tab cannot change a worker's environment.
2. Preserve the receipts. Review outstanding usage and uncertain previews before resuming. A missing response after a possible send remains a hold. Only a matching saved receipt can be settled through the UI. An accepted independent validation workflow continues under its own controls. Turning the switch back on does not resolve an existing block.
3. For a binary rollback, stop all writers and retain the complete current profile. Restore the pre-upgrade profile, keys, workspace, database sidecars, strategy files, data and results together into a separate location. Follow [upgrade and recovery](../UPGRADE.md). Keep older binaries away from the migrated database. The rehearsal restored a byte-matched copy with the old code and verified that it contained the prior records and no mission tables. A second clean backup copy upgraded successfully again.

## Verification scope

**Candidate `f1c0e0ef767bf318`.** [Source hashes, versions, results and exclusions](phase-1-checks.json) identify the tested bytes. The working tree started on `4781bd38efd6aae1c4716dd9e59b76e7a804bbbc` with uncommitted work. The [earlier Phase 0 manifest](../audits/phase-0/remediation/manifest.sha256) needs eight pre-existing paper and trading desk changes to match that starting point. None of those eight files or the exchange package changed during Phase 1. The export excludes private profiles, credentials, custom strategies, runtime files, the three earlier audit evidence directories and two unrelated HTML mockups. The pilot report and verification record were written after the freeze. A separate UI audit appeared under `docs/audits/ui-ux-2026-12-29/` during the final run. It is outside this pilot. All 2,814 files in the tested inventory still matched their recorded hashes at closeout.

Codex owned the integration. Implementation work was divided among runtime, comparison and operator-interface agents. Separate reviewers checked accounting and recovery, scientific validity and operator controls. Repairs covered prior-attempt approvals, proven unsent capacity, conflicting charges, registration identity, diagnostic substitution, trial history, reset and link collisions, generic Runs controls, unsaved drafts and late receipt notifications. An intermediate regression run found that obtaining the UTC time from the policy module inside the ledger enlarged an import cycle. The [caller](../../forven/research_missions/budgets.py) now passes the timestamp into the [ledger](../../forven/research_missions/ledger.py). The [architecture limit](../../tests/test_finish_db_layering.py) is unchanged. All 741 modules parsed. The largest cycle returned from 182 modules to 180 and contains no mission module. The [runtime trace](phase-1-runtime.md) records which paths remain closed.

## Results and limits

| Check | Final observation |
| --- | --- |
| Python and storage | 16,458 passed, including 173 directed mission cases. The parallel run passed 16,436 and the serial worker parity and portability files passed 22. Three skipped tests require private strategy modules excluded from the test copy. One requires Windows directory junctions. |
| Static checks | Preflight, CLI help, dependency consistency, Ruff, import-layer tests and regenerated settings comparison passed. Svelte reported zero errors and zero warnings. |
| Frontend | 1,697 tests across 154 files passed. Development browser tests passed 91 of 91. Packaged browser tests passed 92 of 92. Both final focused reruns passed three of three. |
| Environment warnings | The Python run reported the Discord dependency's `audioop` deprecation. npm emitted a Node `url.parse` deprecation and the wheel build reported existing packaging metadata deprecations. These warnings did not fail the checks. |

The automated development and verification window from the initial source inventory to the end of the final regression run was approximately 84 minutes (00:27–01:50 UTC). It included overlapping implementation, independent review, repairs and reruns. This measures elapsed time only. Human engineering effort and operator acceptance were not measured.

Use fresh, separate copies for backend, browser, installation and recovery checks. The following commands assume an isolated checkout with all test extras and applicable [frozen requirements](../../packaging/requirements-frozen.txt) installed. No command below enables a live profile. The [release guide](../RELEASING.md#clean-installation-check) describes the wheel and static build checks.

```bash
python -m forven.preflight
python -m forven --help
python -m ruff check forven tests
python -m forven.settings_manifest
python -m pytest tests/test_research_mission_*.py -q
python -m pytest tests -o tmp_path_retention_policy=failed -v -rfEs --tb=short -n 5 --dist loadfile \
  --ignore tests/test_strategy_worker_parity.py --ignore tests/test_strategy_portability.py
python -m pytest -q -rfEs --tb=short tests/test_strategy_worker_parity.py tests/test_strategy_portability.py
(
  cd frontend
  npm ci
  npm run check
  npm test -- --maxWorkers=3
  FORVEN_PACKAGE_BUILD=1 npm run build
  python ../scripts/verify_release_frontend.py build
  FORVEN_E2E_PACKAGED=1 npm run test:e2e -- --workers=2
  FORVEN_E2E_PACKAGED=0 npm run test:e2e -- --workers=2
)
```

Offline package caches supplied the Python and npm dependencies. The Playwright run used the installed Google Chrome binary via a temporary configuration that preserved the project's fixtures and zero retries. The production bundle and development server used the same frontend sources. The full browser run began before the late-receipt notification and the correction to its clock dependency. All three mission journeys were rerun in each build against the final backend. Overlapping runs are counted once.

The clean wheel and static build checks covered 35 HTML pages, 175 local assets, installation, restart, the offline mission and absence of `orjson`. Engine parity covered 196,253 input rows, 492 windows and 10,926 closed trades across six shipped files. The verifier reported 72 input gaps. A parity match does not establish market-data coverage. Installation probes deliberately kept the scheduler and workers off and reported degraded heartbeats. The separate runtime exercise above verifies mission pickup independently.

## What remains before Phase 2

| Owner | Remaining decision or limitation |
| --- | --- |
| Maintainer and operator | Review the eight pre-existing changes alongside the earlier D evidence. Perform the human exercise on the tested revision, record feedback and keep normal installations off until explicitly approved. |
| Runtime and accounting | One bounded simulated provider is available. Real providers, CLIs, streaming, retries, tool-using model loops and paid fallback are unavailable to missions. An absent, conflicting or overrun charge has no operator-entered override. Keep the hold until verified evidence and a reviewed resolution path exist. |
| Research | One fixed rule, control, market and interval are supported. Local studies depend on complete input coverage. Developer registration and independent validation remain separate. A workflow may become ineligible while the operator reviews the evidence. Do not start a replacement workflow to get around that hold. |
| Release owner | Windows, desktop distribution, production data, external providers, the official 24-hour soak and the proposed seven-day paper exercise are outside this pilot. The automated checks do not establish release readiness. |

**Revised planning allowance.** Set aside one or two engineer-days for the operator exercise and any small presentation repairs. For the remaining scope, plan 3–4 engineer-weeks for independent experiment review, 3–5 for research memory and discovery and 4–6 for coordination. The combined estimate remains **10–15 engineer-weeks**, plus 2–4 for release qualification. The lower bound assumes reuse of the current evidence, command and billing paths. No real model route was qualified, so the offline prototype gives little evidence for shortening the provider or autonomy work. Re-estimate after a bounded review path is proved. Calendar waits for approval, data, hardware and sustained runs are separate.
