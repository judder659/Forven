# Phase 5F · Offline paper runtime exercise

**30 December 2026 UTC · Short smoke passed. Sustained evidence remains open.** This exercise covers the scheduler and research queues through a real paper follow-up. It is one part of [release gate R](release-readiness.md). The [official 24-hour soak](../RELEASING.md#uninterrupted-stability-check) and the wider seven-day fault matrix are separate requirements.

## What runs

The [launcher](../../scripts/run_paper_pilot.py) creates a new private evidence directory, copies application source and reviewed synthetic fixtures into it, and starts a child interpreter with its own home, profile, keys, workspace, market data, results and temporary files. The source copy excludes custom strategies. The child gets no provider or venue credentials. Application networking is blocked in Python. Use an isolated host without external connectivity for the sustained exercise. The launcher starts no web server, trading daemon or real provider. Keep the directory private because it includes the disposable working profile.

The [workload](../../scripts/paper_pilot_workload.py) runs the following checks.

1. Start Directed in a new paper database with real-money venues disarmed. Acquire the normal runtime lock. Use a two-agent fixture roster and disable unrelated scheduled jobs. Exercise the scheduler tick, Brain queue, agent worker, coordinator and the operator overview handler directly in process.
2. Give the coordinator one synthetic comparison. Require the expected negative outcome and exactly one settled offline receipt for 16 simulated tokens and zero microdollars. Issue a new grant covering one paper observation. The allowance still accounts for earlier spending.
3. Replay three [fixture strategies](../../tests/mission_paper_helpers.py) with two profitable near-duplicates. Release each scanner event and closed trade only when its UTC timestamp matures. The app can select a repeated overlap from the completed historical periods. The worker holds future replay data outside the profile.
4. Sample about every 30 seconds. The normal five-minute coordinator interval remains in force. Check owner identity, queue activity, task counts, grants, spend, strategy state and protected usage. Record each UTC replay cutoff, the durable coordinator check time, CPU, resident memory, SQLite and WAL sizes, operator-read latency and cumulative replay counts. Restore a private SQLite backup in memory at startup, on the first sample of each UTC day and at handback. Compare the restored receipts and check integrity.
5. A sustained run waits through the first full seven UTC days after commissioning, then requires a persistent overlap and all three exclusion comparisons. Allow up to eight days plus a coordinator interval. Stop research, verify no active assignments and return to Directed with the previous creation owner. Smoke mode ends with the forward observation still pending and explicitly stops it.

## Running the exercise

Use the project Python environment from a source checkout. Run on an offline test host with an empty parent directory for evidence, outside the checkout, all active profiles and all data paths. Substitute the absolute path below. The launcher refuses to reuse an existing run directory. Never run under the user’s operational profile.

For a short functional check, the current working tree can include local source edits. The separate source digest records the copied code.

```bash
revision=$(git rev-parse HEAD)
root=/absolute/private/evidence
python -B -m scripts.run_paper_pilot --revision "$revision" --evidence "$root/smoke" --smoke
python -B -m scripts.verify_paper_pilot --revision "$revision" --evidence "$root/smoke" --smoke
```

For a sustained candidate, use an always-on host and a clean, frozen checkout at the approved full revision. The launcher copies raw source blobs from that local Git commit. Verification independently derives the file manifest and digest from the same commit. Keep its objects available locally for both steps. Missing objects, altered copies and uncommitted substitutions fail verification. Capture independent host and process monitoring, resource budgets, event logs and incident records per the [qualification matrix](release-readiness.md#candidate-checks-and-sustained-operation). Use a new directory and run the following commands without a test clock.

```bash
python -B -m scripts.run_paper_pilot --revision "$revision" --evidence "$root/pilot"
python -B -m scripts.verify_paper_pilot --revision "$revision" --evidence "$root/pilot"
python -B -m scripts.paper_runtime_preflight --revision "$revision" --paper-pilot "$root/pilot"
```

Keep the copied source with the records. Preserve the full private directory on an interruption. Check the exit status, inspect `worker.log`, `report.json` and `pilot.jsonl`, reconcile interrupted simulated effects and investigate the first failed check. Start over in a fresh directory after correction. There is no resume or log-splicing mode.

## What a successful verification means

The [verifier](../../scripts/verify_paper_pilot.py) requires the requested mode, matching revision and source digest, a successful launcher exit, a matching log digest, continuous sample sequence, consistent wall and monotonic time, matching decision IDs and receipt totals, daily restores and a terminal handback. It checks the following timing rules.

- The first sample must arrive within 120 seconds of launching the child. A later monitoring gap above 60 seconds invalidates the record.
- Each completed paper coordinator check must have a fresh database receipt at least 300 seconds after the previous check and within a further two monitoring intervals. A waiting sample must retain the prior receipt and must begin replay before the next check is due.
- Replay starts at UTC midnight 21 days before setup. Every sample must match exactly three hourly scanner events and the matured trades. Two strategies close at 04:00 and 16:00 UTC. The other closes at 04:20 and 16:20 UTC. Stalling and later catching up, or releasing rows early, invalidates the record.
- Sustained verification requires at least seven elapsed days and a completed coordinator check at or after the frozen UTC cutoff.

Earlier logs without the replay and coordinator timestamps cannot qualify. Protect the original provenance independently. A digest alone cannot authenticate the host or establish honest execution.

The verifier returns exit 0 for a valid record in the requested mode. It always returns `review_required: true`. The [preflight](../../scripts/paper_runtime_preflight.py) remains a hold pending independent review. A smoke receipt cannot satisfy the sustained check. The exercise does not establish real provider qualification, browser performance, production coexistence, application-wide fault containment, full restore and restart, candidate admission or release approval. Those checks require their own evidence.

### Development results

The isolated Linux smoke run took 14.33 seconds including 13.05 seconds to the first sample. It retained the negative comparison, opened one paper observation, checked two restores and returned to Directed. Independent smoke verification passed. The default sustained verifier rejected the same records. The [pilot tests](../../tests/test_paper_pilot.py) and [preflight tests](../../tests/test_paper_runtime_preflight.py) passed 57 cases together. Their artificial records and controlled-clock test verify program behavior only. No sustained exercise or account operation was performed.
