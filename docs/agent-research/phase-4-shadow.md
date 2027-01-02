# Phase 4 · Shadow coordination

**30 December 2026 · B1 observations and recovery · Off by default**

[Coordination plan](phase-4-coordination.md) · [Phase 3 evidence limits](phase-3-remediation.md) · [Paper exercise](phase-3-verification.md#walkthrough-on-a-disposable-profile)

A comparison stalls because funding data is missing. After the file returns, Forven can record that the original inputs passed the local check. The comparison stays blocked until its owner acts. Repeated checks of unchanged data produce one receipt. The same panel can flag a strategy creation delay and explain whether an existing settings study might help.

Replay writes only local observations, queue progress, scheduled check status and decision receipts. No model is selected or called. No mission, proposal, task, approval, order, allocation, promotion, evaluation, grant or schedule is created or altered by replay. Existing mission commands and the scheduler retain their original owners.

## Try it on an isolated profile

1. Use a [disposable paper profile](../UPGRADE.md) with separate data, results, custom strategies, workspace and credentials. Keep real-money venues disarmed. Use the [Phase 3 paper rehearsal](phase-3-verification.md#walkthrough-on-a-disposable-profile) with the control-plane-only API. Add the last switch below to that API and restart normally.
2. Open **Agents → Missions → Shadow coordination**. The panel appears only when the complete rehearsal is available. Expanding the panel reads the queue. No work is leased on a read.
3. Use **Check next batch** to review persisted events. The panel can discover older history even when the queue starts empty. Check again while history remains or events are waiting. **Refresh queue** only reads. After a lost response, refresh to inspect the committed state before deciding whether to process another batch.
4. For an example, use a profile with a completed directed comparison or follow the paper exercise through dismissal and draft creation. Find the corresponding entry. Open its linked mission where available. Starting a draft remains a separate operator action. The control-plane-only API does not run a background worker to finish a comparison.
5. Check again and restart the isolated API. Confirm that a processed event has only one receipt, that the mission and ledger remain unchanged, and that an operator dismissal has created no new work.

```dotenv
FORVEN_EXECUTION_MODE=paper
FORVEN_ALLOW_MAINNET=0
FORVEN_ALLOW_PROPR_LIVE=0
FORVEN_API_CONTROL_PLANE_ONLY=1
FORVEN_RESEARCH_MISSIONS=1
FORVEN_RESEARCH_PHASE2=1
FORVEN_RESEARCH_PHASE3=1
FORVEN_RESEARCH_PORTFOLIO=1
FORVEN_RESEARCH_PROPOSALS=1
FORVEN_RESEARCH_PHASE4_SHADOW=1
```

## Run the optional five-minute check

The API never starts this process. First initialize the disposable database with the isolated API. In a separate shell use the same absolute `FORVEN_HOME`, isolated paths and flags above, then set `FORVEN_RESEARCH_SHADOW_CLOCK=1` for the [runner](../../forven/research_missions/shadow_clock.py). Leave the default home and operational profiles alone. Do not copy credentials into the rehearsal.

```bash
python -m forven.research_missions.shadow_clock --once
```

Omit `--once` to keep checking in the foreground. A second process or a restart within five minutes skips the slot. A check has a cooperative 30-second budget and verifies its claim before writing. An interrupted slot expires and the next due check resumes from saved progress. Missed intervals do not accumulate. The one-shot command exits with 0 for checked or not due, 1 for failure and 2 when disabled.

Refresh **Shadow coordination** to inspect the last attempt and the next eligible time. The time shows when another claim is possible. It cannot tell whether a process is running. Manual checks share observations and delivery receipts, and leave the schedule alone.

## What the checks establish

- [Local readiness](../../forven/research_missions/shadow_readiness.py) examines up to four matching missions per page. It requires an operator-owned local BTC/USDT 4h comparison whose latest paired attempt and experiment both stopped for a data gap. It checks the original time window, warmup, funding, candidate scope, protected cutoff and any frozen input digests. It neither downloads data nor runs a backtest. A changed file or profile can interrupt a batch. Profiles with saved credential records receive an unverified hold because the ordinary settings reader could otherwise open those records.
- [Queue checks](../../forven/research_missions/shadow_backlog.py) inspect waiting system creation tasks. Matching observations must span at least five minutes. A changed reason, waiting task anchor or relevant settings digest restarts confirmation. A gap over twelve minutes makes the sample stale. A cleared queue ends the observation. No raw task text or provider details appear in the panel.
- Pauses, unavailable services, pending approvals, unsettled calls, other developer work and stale evidence can each prevent a useful comparison. The control-plane rehearsal has no worker of its own. Missing worker evidence cannot establish spare capacity. A healthy primary route and available host slots alone cannot prove that the developer can claim a task.
- On the [sanitized scheduler comparison](../../tests/test_research_shadow_backlog.py), two pending tasks used both creation slots. Starting one kept both slots occupied. Completing it freed one slot. Only the matching baseline of the two-versus-four study warrants pointing to that replay. A prior completed study calls for review. Other workloads may need a different test. All these outcomes remain holds. None establishes the cause of a delay or recommends increasing a limit.

## Read a receipt

| Result | Meaning at check time |
| --- | --- |
| Stop | A recorded outcome or operator decision ended this path. A distinct question needs separate authority. |
| Hold | A blocker, deadline, review issue, incomplete receipt or uncertainty requires attention. A paper proposal still needs fresh evidence and an operator decision. |
| Observe | The event records progress or an existing decision. Its current owner keeps responsibility. |
| Superseded | A newer revision or earlier equivalent completion makes this event redundant. |

The time shown belongs to the original event. The decision uses the persisted state at delivery. Each mission snapshot shows the recorded measurement count, costs already charged, outstanding maximum cost and unresolved receipt count when available. **Do not add snapshots together.** Several events can refer to the same budget. Unconfirmed amounts stay unknown. A saved receipt proves what the shadow check recorded. It does not establish present eligibility, independent review, prediction quality or permission to reuse evidence. Internal review budgets have no direct public mission link.

## Delivery and recovery

- The [mission event writer](../../forven/research_missions/repository.py) and [paper record writers](../../forven/research_missions/portfolio.py) capture source headers alongside successful inserts. The [migration](../../forven/migrations.py) adds observation storage and preserves prior receipt order, leases and pending events when widening the source list. It does not activate the feature or run history on upgrade.
- [Coordination](../../forven/research_missions/coordination.py) checks up to 16 historical rows per source per request using separate sequence cursors. A newer insert cannot skip an earlier gap. A malformed source date or version appears as a failed entry without an invented value. Recovered records confer no retroactive authority.
- Each request attempts at most 16 due events. The [delivery store](../../forven/research_missions/events.py) keys each receipt by consumer, source type and source sequence. Each lease lasts 30 seconds. Competing requests can process different rows. The decision and acknowledgment commit together. A restart after a claim leaves a lease that the next check recovers after expiry. Retry delays are five and ten seconds. A third failure stays visible. No automatic redelivery of a failed event is available.
- The [classifier](../../forven/research_missions/shadow_decisions.py) reads stored records locally and returns fixed explanations. It cannot issue commands or generate child events. The operator API exposes aggregate queue counts, the latest 16 delivered receipts and up to five recent entries each for failed, leased and pending states. It omits raw prompts, errors, source prose, model output and lease tokens.
- Both `GET /api/research/coordination` and `POST /api/research/coordination/replay` require operator access, accept no parameters and send private, non-cacheable responses. Of the two API routes, only the POST advances the queue. The separate runner uses the same internal checks. Each batch may commit some receipts before interruption. Successful entries remain committed across a retry.

## Rollback and limits

Stop each foreground runner with Ctrl+C and unset `FORVEN_RESEARCH_SHADOW_CLOCK`. Changing one process’s environment does not stop another process. Remove `FORVEN_RESEARCH_PHASE4_SHADOW` and restart the isolated API. Capture and checking stop, the panel disappears and earlier records remain local. Re-enabling allows inspection and shadow replay only. The [Phase 3 rollback](phase-3-verification.md) remains available. Use the matching complete profile backup for any binary rollback.

Coverage is limited to mission history, saved paper observations and proposals, the supported local blocker and the legacy creation queue. The sanitized workload does not prove sustained throughput or dispatch ownership. The [delegated pilot](phase-4-pilot.md) adds its own operator policy and foreground runner. Stop and revoke that pilot first if both were enabled. The shadow clock alone has no commissioning authority.

## Verification record

All exercises ran in disposable Linux copies with isolated profiles, data, results and strategy paths. They required no credentials, paid providers, live profiles, exchange actions or held-back evaluations.

### Initial manual delivery

| Check | Result |
| --- | --- |
| [Delivery](../../tests/test_research_outbox.py), [classification](../../tests/test_research_shadow_decisions.py), [integration](../../tests/test_research_coordination.py), migration, API and inventory | 63 passed on the final focused run. Two consumers and a restart produced one stop receipt for the completed comparison. Other profile tables remained unchanged. |
| Broader backend selection | 857 passed during implementation, including research, paper, migration, billing, Brain decision and scheduler contention tests. Eight dependency warnings concerned deprecated audio support and optional SOCKS support. The backend selections overlap. |
| [Shadow panel](../../frontend/src/tests/researchCoordination.test.ts), research, history and Agents route | 172 passed. Svelte reported zero errors and warnings. |
| [Paper portfolio journey](../../frontend/paper-research/portfolio.spec.ts) | Passed on development and packaged builds at 320 pixels wide. Repeated checks retained the same mission list and a receipt linked back to the mission. A subsequent spacing correction to the version label passed the component tests. |
| Static checks | Ruff, whitespace, local walkthrough links and the 22-workflow operator inventory passed. |

These checks establish the manual rehearsal only. They do not measure sustained unattended behavior or grant release approval.

### Observations and scheduled recovery

| Check | Result |
| --- | --- |
| [Readiness](../../tests/test_research_shadow_readiness.py), [backlog](../../tests/test_research_shadow_backlog.py), [clock](../../tests/test_research_shadow_clock.py), [signal delivery and upgrade](../../tests/test_research_shadow_signals.py), existing delivery, decisions, API, migration and inventory | 138 passed in the final focused run. The preceding schema retained its receipts and an active claim. Two real one-shot processes recovered one missed event once. |
| Independent review regressions | Replacing a file before publication interrupted the check. Restored funding produced a single observation while the mission stayed blocked. Returning work superseded a delayed empty-queue event. After 48 older events a freshly confirmed hold remained visible. An expired input check required a fresh observation. |
| Broader backend selection during development | 928 passed with eight dependency warnings about deprecated audio support and optional SOCKS support. This run overlaps the focused run and preceded the final review fixes. |
| Frontend | 173 focused tests passed. Svelte reported zero errors and warnings. The 320-pixel paper journey passed on development and packaged builds. The subsequent display of the confirmed reason after older receipts leave the list passed component tests. |
| Static checks | Ruff, whitespace, walkthrough links and the 22-workflow inventory passed. |

Time-based fault tests use a controlled UTC clock. The foreground process has no week-long operating record. The file-read budget is cooperative, so a slow read can finish late. The runner can reject a scan after an unrelated database commit. A later check can retry the observation while earlier delivery receipts remain saved.
