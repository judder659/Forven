# Replaying the Phase 4 audit

[Findings and acceptance criteria](../phase-4-audit.md) · [Pilot scope](../phase-4-pilot.md)

These are observations of the 30 December 2026 working tree. Most assertions intentionally expect a defect. A passing probe means it reproduced the observation. The timing probes print the result for the host instead of assuming an exact runtime. During remediation add tests for the corrected behavior under `tests/` and the frontend suite. Keep the original snapshot evidence separate.

## Environment

Use a **disposable source copy** containing the uncommitted files in [the manifest](source.sha256). Use a throwaway home and profile, separate market data, results, workspace and custom strategies, and no credentials. Never point the commands at the operational installation. The commands below create temporary test files in the disposable copy. They assume an isolated Python environment with the project and test extras, and an offline install of the locked frontend dependencies. Run from the disposable source root with those tools on PATH. The Python and frontend checks require no trading API, live agent or external model.

```bash
set -eu
audit=docs/agent-research/phase-4-audit
sha256sum -c "$audit/source.sha256"
sandbox=$(mktemp -d)
mkdir -p "$sandbox"/{home,profile,market,results,tmp}
export HOME="$sandbox/home" USERPROFILE="$sandbox/home" XDG_CONFIG_HOME="$sandbox/home/.config"
export FORVEN_HOME="$sandbox/profile" FORVEN_DATA_DIR="$sandbox/market"
export FORVEN_REPO_RESULTS_DIR="$sandbox/results" TMPDIR="$sandbox/tmp"
export FORVEN_EXECUTION_MODE=paper FORVEN_API_CONTROL_PLANE_ONLY=1
export FORVEN_ALLOW_MAINNET=0 FORVEN_ALLOW_PROPR_LIVE=0 FORVEN_DEFAULT_SEED_DATA=''
export TZ=UTC OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 POLARS_MAX_THREADS=2 NUMEXPR_NUM_THREADS=1
for f in "$audit"/*.py; do
    cp "$f" "tests/audit4_$(basename "$f")"
done
python -m pytest -qs --tb=short tests/audit4_volume.py
python -m pytest -q --tb=short tests/audit4_{ownership,paper,planning,policy,queue_delay,runner}.py
python -m pytest -qs --tb=short tests/audit4_reporting.py
cat frontend/src/tests/researchPolicy.test.ts "$audit/policy.fragment.ts" > frontend/src/tests/phase4Audit.test.ts
(cd frontend && npm test -- --maxWorkers=2 src/tests/phase4Audit.test.ts)
```

The component fragment reuses the existing mocks. The original 11 checks accompany the three new cases. Remove the disposable copy and sandbox after recording the outputs. Do not copy generated databases or keys back into the project.

## Baseline selections

Run before adding diagnostic files. In the review we used CPython 3.12.3, pytest 9.2.0, Node 24.24.0, the working tree lockfile, isolated Linux homes and no inherited service environment. The host produced four dependency warnings about Python's deprecated `audioop` module.

```bash
python scripts/research_capabilities.py
python -m pytest -q -n 4 --dist loadfile --tb=short tests/test_research_deleg*.py tests/test_research_assignments.py tests/test_research_policy.py tests/test_research_creation_owner.py tests/test_research_routes.py tests/test_research_cohort_report.py tests/test_research_coordination.py tests/test_research_outbox.py tests/test_research_shadow*.py tests/test_research_capability_inventory.py tests/test_research_mission_api.py tests/test_research_mission_dispatch*.py tests/test_research_mission_budgets.py tests/test_research_mission_commands.py tests/test_research_portfolio_proposals.py tests/test_migrations.py tests/test_db_migration_safety.py tests/test_brain_decision_wiring.py
(cd frontend && npm run check && npm test -- --maxWorkers=3 src/tests/research*.test.ts src/tests/brain*.test.ts src/tests/agentsRoute.test.ts src/tests/historicalImport.test.ts src/tests/priorEvidence.test.ts)
```

## Recorded measurements

The [volume probe](volume.py) repeats the existing three-member paper fixture with distinct strategy IDs. Each copy has six weeks of paper data. The Stop test starts with no saved proposals and sends a concurrent operator request at the third measurement call. It adds no sleep to the application. Both the Stop and check use the in-process FastAPI router. The scan comparison runs separately without a concurrent Stop.

| Book and mode | Stop response and elapsed | Check response and elapsed | Persisted proposals / decisions | Effective mode and active slots |
| --- | --- | --- | --- | --- |
| 15, Autonomous | 423 in 1.01 s | 200 in 5.44 s | 56 / 1 | Autonomous, 1 |
| 30, Assisted | 423 in 1.08 s | 408 in 10.35 s | 235 / 0 | Assisted, 0 |

Elapsed check times include final readback. A separate reviewer recorded 5.90 s and 10.66 s respectively, with the same status codes and row counts. These inputs contain many repeated overlaps. They stress candidate selection and do not estimate typical user latency.

| Book | Ordinary two-week scan | Assisted cycle on the same book | Calls to measure each of the two weeks during the cycle |
| --- | --- | --- | --- |
| 15 | 1.19 s | 4.43 s | 5 and 5 |
| 30 | 2.35 s | 10.54 s, 408 | 5 and 4 before timeout |

The separate 15-member Autonomous admission measured each window six times. The elapsed time depends on the machine. For a regression check, measure the time the writer is held, count repeated reads and verify whether revocation won before admission.
