# Phase 5B · Paper research in the ordinary runtime

**30 December 2026 · Off by default · Supervised isolated paper only**

[Local handoff findings](local-handoff.md) · [Foreground pilot](phase-4-pilot.md) · [Release checks](release-readiness.md)

This changes the startup limitation recorded in the [original handoff review](local-handoff.md#why-enabling-every-switch-would-fail). A separately enabled paper installation can schedule decisions alongside its ordinary scheduler, agent worker, Brain and data/risk daemon. The regular agent pool owns the actual comparisons. Starting the app gives no research grant. Using the coordinator grants no new authority over strategy registration, settings, allocations or trades.

## Ownership and recovery

- The [runtime stack](../../forven/runtime_stack.py) starts an optional supervised research thread in the normal runtime process or in-process runtime. The [API fallback](../../forven/api.py) also uses an owned thread to keep scans off the request loop. A standby API does not start one.
- [Ownership](../../forven/runtime_worker.py) is tied to one acquisition of the normal profile lock. The [coordinator](../../forven/research_missions/research_runner.py) waits for startup recovery before scheduled checks. It verifies ownership and the durable runner token before scheduled writes. Shutdown drains the thread before releasing ownership. A late callback from a prior owner cannot use a new lock acquisition.
- The first check can follow startup recovery. While waiting for recovery the loop checks again after 30 seconds. Normal checks run about five minutes apart. A second process reopening after a crash respects the existing interval. The first successful scheduling receipt records the check, even if a comparison is still pending. Inspect the actual mission, attempts, usage receipts and weekly report separately.
- [Research policy](../../forven/research_missions/research_policy.py) binds runtime grants to the resolved profile path, coordinator mode and current system revision. Switching between the foreground pilot and ordinary runtime requires a fresh grant. A stale coordinator cannot cancel the other mode's active assignments through scheduled cleanup. A pause or change to system controls invalidates the previous authority. A restart of the same configuration can continue an unexpired, unchanged grant.
- The ordinary worker and a gateway retain their existing queue ownership rules. The coordinator proposes or admits permitted work. The normal pool must be healthy and an appropriate agent available to measure a comparison. The [foreground runner](phase-4-pilot.md) is a separate, mutually exclusive exercise with its own worker.

## Disposable profile exercise

Use a disposable installation, absolute nondefault `FORVEN_HOME`, separate market data, results, custom strategy directories, workspace and keys. Use synthetic or recorded inputs without real provider or exchange credentials. The ordinary app can start unrelated schedules and data services. Use isolated service stand-ins or an offline test harness to prevent external traffic. Do not change the flags on an operational profile.

The runtime exercise requires these process settings in addition to the isolated storage paths. The [eligibility checks](../../forven/research_missions/availability.py) reject a mismatched database, default or legacy homes, linked database files, conflicting clocks and armed venues.

```dotenv
FORVEN_EXECUTION_MODE=paper
FORVEN_ALLOW_MAINNET=0
FORVEN_ALLOW_PROPR_LIVE=0
FORVEN_SUPERVISED_PAPER=1
FORVEN_API_CONTROL_PLANE_ONLY=0
FORVEN_RESEARCH_MISSIONS=1
FORVEN_RESEARCH_PHASE2=1
FORVEN_RESEARCH_PHASE3=1
FORVEN_RESEARCH_PORTFOLIO=1
FORVEN_RESEARCH_PROPOSALS=1
FORVEN_RESEARCH_PHASE4_SHADOW=1
FORVEN_RESEARCH_PHASE4=1
FORVEN_RESEARCH_RUNTIME=1
FORVEN_RESEARCH_RUNNER=0
FORVEN_RESEARCH_SHADOW_CLOCK=0
```

1. Start the isolated app normally. Verify ordinary recovery, workers and scanner health. Under **Agents → Missions → Research coordination**, verify the expected profile and Directed mode on a new database. The weekly report states which coordinator is configured. A configuration label is insufficient evidence that the worker is running.
2. For a bounded demonstration, use an enabled Simulation Agent and an isolated profile with no saved provider records. Select Full Auto, then issue an Assisted grant for one synthetic comparison with capacity for one experiment and 16 simulated tokens for the day and week. Use a near-term expiry. The supervised paper flag suppresses periodic Brain keepalive and preserves protected-evaluation restrictions. Explicit tasks and unrelated schedules retain their own rules.
3. Wait for the scheduled receipt. Before accepting the exact decision, verify no mission has started. After acceptance, follow the mission through the ordinary worker. Check the grant debit, task, comparison result and simulated receipt. If there is no receipt, inspect runtime ownership, recovery, eligibility and effective grant before issuing another command.
4. Select **Stop research** while the profile remains available. Confirm Stopped. Reconcile any occupied slot, unresolved usage or interrupted attempt. Preserve the complete profile and all receipts. Remove the runtime opt-in and restart only after the stop has been recorded and assignments have drained. Disabling the environment flag by itself does not revoke a saved grant.

## Evidence and limits

Run [the focused tests](../../tests/test_research_runtime.py) from the [disposable test environment](local-handoff.md#reproduction) with `python -m pytest -q tests/test_research_runtime.py`. They provide their own launch flags, disposable profiles and service fixtures. [Frontend checks](../../frontend/src/tests/researchPolicy.test.ts) verify the distinction between configured runtime and recorded work.

The development exercise used seven cases. A subprocess exited immediately after committing a decision. The replacement acquired the lock and observed one queued task, one grant debit and no dispatched call. The actual scheduler tick with no due jobs, Brain queue and agent worker then ran together with a stand-in for the market daemon. The comparison completed with one simulated call and one reservation. A separate delayed-check case held shutdown open until the prior thread drained and confirmed no late decision was admitted. The API fallback waited for startup recovery. Tests also covered disabled paths, conflicting grants, stale owners, pauses and Stop.

These tests do not qualify a model, a real market feed, an operator's installation, a sustained run or a release. Keep the operator exercise and the independent [release gate](release-readiness.md) separate.
