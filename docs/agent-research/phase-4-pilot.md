# Phase 4 · Delegated research on disposable paper data

**30 December 2026 · Isolated pilot · Off by default**

[Coordination plan](phase-4-coordination.md) · [Shadow walkthrough](phase-4-shadow.md) · [Release decision](release-readiness.md)

**Supervised rehearsal only.** The [remediation pass](phase-4-remediation.md) addresses the [independent audit](phase-4-audit.md). Independent recheck and release qualification remain open. Keep the runner attended. After stopping, verify the saved mode and outstanding assignments.

An operator can let Forven check a small set of research questions without typing prompts. For example, two strategies repeatedly enter similar trades. Forven can record the overlap, explain the comparison and check whether it recurs during a new week. A result can justify further investigation. It cannot remove a strategy or change the portfolio.

## First mission

1. Create a **disposable** profile using the [isolation instructions](../UPGRADE.md). Use a separate home directory, absolute `FORVEN_HOME`, market data, results, custom strategies and workspace. Use no provider or exchange credentials. Keep both real-money gates disarmed. Do not point either process at a trading installation.
2. Use all the environment settings in the [shadow walkthrough](phase-4-shadow.md#try-it-on-an-isolated-profile), including paper execution and the control-plane-only API. Add `FORVEN_RESEARCH_PHASE4=1` to that isolated environment and start the API normally to initialize its database. Leave the shadow clock off. Check the local roster for an enabled Simulation Agent. Set the system mode to **Auto** only on the disarmed, control-plane-only disposable profile, with both system and generation pauses off. Auto alone grants no research permission.
3. Open **Agents → Missions → Research coordination**. Review the saved and effective modes, available workers and creation schedule. The initial mode is **Directed**. Operator-directed missions keep their original controls.
4. Choose **Edit research policy → Assisted → Synthetic volume comparison**. Set one experiment, one concurrent slot, daily and weekly limits of 16 simulated tokens and an expiry in the future. Choose **Review grant**, check the destination and limits, then **Confirm grant**. The form allows zero dollar spend and no external models.
5. Choose **Check for work → Confirm check**. Inspect the BTC/USDT 4h question and control. The only change between the two fixed rules is the volume filter. The proposal is also visible in **Agents → Decisions**. It has no task until accepted. Choose **Accept research → Confirm acceptance**. Check the history to see whether admission succeeded. A stale tab cannot approve a changed record.
6. Run the command below in a separate terminal with the same environment and initialized database. Set `FORVEN_RESEARCH_RUNNER=1` only in that terminal. The API does not launch this process.

```sh
python -m forven.research_missions.research_runner --once
```

7. Choose **Refresh research**. Open the mission, compare both samples and inspect any missing evidence. In **Brain → Decision history**, open the linked research cycle. Select a question to read its reason, outcome, costs or possible actions. Each answer reads the linked record again and cites its evidence. A link to a decision still requires operator confirmation.
8. Choose **Stop research**. Inspect the effective mode, outstanding effects and released slots. A previously committed result survives. Repeating the exercise with a new grant does not make the same synthetic comparison new evidence. Use a fresh disposable profile to compare modes.

## What can run without a prompt

Choose **Autonomous** only for a bounded rehearsal. Omit `--once` to keep the foreground process checking every five minutes. One scheduled batch can record one new decision and process one eligible delegated comparison. A manual check can create a proposal or admit work. It does not run the comparison worker. Opening a page, reading Brain or refreshing a report starts nothing.

| Grant scope | Evidence and result | Reasons to wait |
| --- | --- | --- |
| Paper gap follow-up | Two complete prior UTC weeks on the [paper fixture](phase-3-verification.md#walkthrough-on-a-disposable-profile). Freeze a prediction and check seven full days beginning the next midnight. Report whether the issue persisted, disappeared or remains unresolved. | Use a grant lasting beyond the eighth midnight. Missing observations, changed baselines, disabled workers or a declined overlapping issue can withhold another start. The control-plane API does not manufacture paper fills. |
| Creation queue replay | Two matching delay observations and one clean completion from the original pair while the signal is fresh. Compare two versus four creation slots on four simulated queues. | Requires matching settings, schedule, capacity, provider health and original tasks. A normal idle rehearsal has no such backlog. Recheck the configuration before each effect. The comparison leaves actual settings alone. |
| Synthetic volume comparison | One reproducible paired exercise per installed rule digest. The Simulation Agent owns the comparison task. | Saved credentials, missing executor, busy shared capacity, stale authority or unresolved usage can hold work. This exercise establishes no market edge. |

Repeated paper issues take priority, ordered by expiry. A verified queue delay comes next, followed by the synthetic exercise. Inspect the Brain record for other considered scopes. No paid model chooses among these steps. A custom worker needs an explicit, versioned binding for local paper evidence. That binding gives no tools, strategy implementation rights, model access or independent review authority. A replacement under the same name has a new identity.

A completed check means the coordinator finished its batch. The linked decision can still be waiting, held or stopped. An immediate second run may return `waiting` for the same five-minute slot. `inactive` indicates that delegated starts are disabled. On failure, inspect the policy, last check and receipts before retrying. Exit codes are 0 for a completed, waiting or inactive check, 1 for an interrupted check and 2 for missing startup conditions.

## Spending and evidence

- The grant expires within 30 days. Daily limits reset at midnight UTC and weekly limits at Monday 00:00 UTC. A replacement grant does not erase previous usage. Admission commits a ceiling of 16 simulated tokens per comparison. Even cancellation before the first claim leaves the commitment counted through the applicable period. Outstanding work carries across resets. See the separate pending and settled usage for actual receipts. Paper follow-up uses no model calls. A slot remains occupied while stopping until the worker acknowledges it or recovery reconciles it.
- Remaining daily and weekly amounts include outstanding reservations. A missing receipt from an older grant can still block new work. A grant amount is a ceiling. Capacity and evidence checks must also pass.
- Expand **Worker contributions** to see how many starts can be attributed to the recorded worker and configuration. The sample covers up to 32 recent starts and includes negative results, unresolved usage and links to the original Brain decisions. A replacement worker starts a separate group. Comparisons count tasks including queued attempts. Local paper observations have no comparison calls. Small samples provide no basis for expanding a worker’s permissions.
- The rolling seven-day report counts decisions by creation time and forward outcomes by completion time. A paper result arriving this week can belong to an older decision. Check the denominators and coverage labels. At most 32 comparison records and 10 mature forward results are rechecked per report. Missing receipts can make totals unavailable. Do not infer zero cost from missing evidence.
- The route explanation and accounting fixtures exercise allowed destinations, pins, estimates, failures, fallback and late receipts with recording fakes. They establish no real quota, pricing, independent reviewer or provider access. No private prompt is needed. Separate planning and mission receipts have different owners.
- The settings diff describes an experiment. The diff flags a change to any part of the queue baseline, including the daily budget, route, schedule and worker capacity. The historical simulation remains on record. Any real edit, reversal or subsequent monitoring belongs to a separately authorized settings workflow. An observed improvement after an edit alone cannot establish causality.

## Recovery and rollback

Use **Stop research** before shutting the pilot down. Stop each foreground runner with Ctrl+C. If a response was lost, refresh the original decision and check the mission, task and receipts before resubmitting. An identical acceptance returns its original receipt. Generic approvals do not apply. A pause or a new system revision invalidates the old permission. Review the changed circumstances and issue a fresh grant only if warranted.

A saved scan can survive an interrupted selection. Refresh before retrying. The same scan can reuse its original proposals. If the observation service is unavailable when a forward week is due, the next three authorized checks can retry that identical week. A correction to the baseline ends the affected assignment. Cancel the mission to end a pending retry or close an earlier held paper check.

Stop saves revocation before cleaning up assignments. An unreconciled receipt can keep a slot occupied after the mode changes to Stopped. Keep the isolated API and pilot switches available while reconciling outstanding work. Confirm no delegated claims remain. Turning off a terminal flag leaves other processes and the saved grant intact. Remove `FORVEN_RESEARCH_RUNNER` and `FORVEN_RESEARCH_PHASE4`, restart the isolated API and follow [shadow rollback](phase-4-shadow.md) if needed. Use [complete profile recovery](../UPGRADE.md) for a binary downgrade. Legacy strategy scheduling, directed work and independent validation retain their own controls.

## Verification boundary

The [delegated paper tests](../../tests/test_research_delegated_paper.py) advance a controlled clock. In the mixed exercise, one grant allowed all three scopes. The runner chose repeated overlap first, ran the synthetic pair once, reopened SQLite on day four and recorded one forward result on day eight. The idle queue produced no study. There were two decisions, one simulated receipt, zero paid calls and zero validation workflows. The [candidate exercise](../../tests/test_research_delegated_candidate.py) separately scripts an operator idea, one developer claim, a local registration, a directed comparison and an explicit validation handoff. Replaying a lost response reuses the workflow. A pending validation workflow proves no promotion. The two missions have separate permissions. A paper observation cannot commission a new strategy.

The [ownership exercise](../../tests/test_research_creation_owner.py) tests transfer, drain, restart and handback with a separate internal switch. Leave legacy ownership in place outside the fixture. The [operator exercise](../../frontend/paper-research/portfolio.spec.ts) covers the visible grant and stop controls. These checks do not replace the independent reviewer, trusted retrieval, human walkthrough or sustained paper qualification required by the [release gate](release-readiness.md#release-gate-r).

### Checks on 30 December 2026

These are overlapping development runs on isolated copies of the working tree. They do not constitute a release record.

| Check | Result |
| --- | --- |
| Selected backend regression suite, including research, migrations, scheduler, approvals, billing and agent routing | 1,253 passed on rerun after repairing mission schema recreation |
| Focused backend rerun after the queue, receipt and weekly report changes | 410 passed. The mixed runner exercise above passed separately |
| Frontend research, Brain, navigation and evidence checks | 196 passed across 14 files. Svelte check returned zero errors and warnings |
| Chromium navigation, safety, portfolio and paper exercises | 21 passed in development and 21 in the packaged build. Both paper cases passed again in both builds after adding the linked Brain questions |
| Static checks | Ruff, whitespace checks and the 22-workflow inventory passed |

The Python runs reported a dependency warning about the deprecated `audioop` module. Browser coverage used the isolated paper fixture. The last remaining-allowance display change was covered by the component suite. No protected evaluation, external model, live profile or order was used.
