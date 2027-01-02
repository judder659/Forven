# Forven Agent Harness (`forven.agent`)

Drive the running Forven backend from **any AI harness** — Claude Code, Codex, a
Tauri-embedded agent, a sidecar, CI, or a plain script — over Forven's HTTP API.
No MCP required.

## Research decisions

The [isolated research pilot](../../docs/agent-research/phase-4-pilot.md) uses separate operator controls. The HTTP harness does not grant unattended work or approve proposals. A pending comparison or validation workflow is still awaiting evidence. Follow the original mission and task IDs after interruption. Do not submit another candidate to recover a missing response.

## Connecting to Forven 1.0.0

The Forven MCP server (`forven.mcp_server`) is a thin **stdio wrapper** over the
backend REST API at `http://127.0.0.1:8003`. The Svelte/Tauri frontend uses that
same API. Use the HTTP harness in a shell, sidecar or other client that needs
direct access to research endpoints. The Python client uses the standard
library and has no third-party dependencies.

```
        ┌───────────────────────────────────────────────┐
        │ Backend: forven.api:app  (uvicorn :8003)        │
        │ REST /api/...  +  scheduler / gauntlet / DB      │
        └───────────────┬─────────────────────────────────┘
                        │  HTTP (:8003/api)
   Tauri/Svelte UI ─────┼───── MCP server (stdio) ───── forven.agent (this)
   fetch → :8003/api    │      → :8003/api               urllib → :8003/api
                        └── Claude Code / Codex / sidecar ─┘
```

## Prerequisites

- Start Forven and run `python -m forven.agent health` to check connectivity.
  Verify access separately with `forven-agent pipeline` or the MCP tool
  `forven_get_gate_report()`.
- The default loopback installation accepts keyless requests. A non-loopback
  bind requires protected access. Configured keys also apply on localhost.
  For a protected backend, supply both `FORVEN_API_KEY` and
  `FORVEN_OPERATOR_KEY` to the client process. Gate reports require operator
  access. Keep credentials out of shell history, prompts and logs.
- HTTP 401 identifies which client key to check. If HTTP 503 says a key is
  unconfigured, the operator must set it on the server and restart Forven.
- Override the origin with `FORVEN_API_URL` or `--base-url`.

## CLI (best for shell-based agents)

Use real strategy, result, workflow and session IDs from your installation
in place of the examples. Data commands print JSON to stdout. A response with
`ok: false` or an `error` exits with code 1, including when the API returned
HTTP 200. Transport errors go to stderr as JSON with a recovery hint.
Invalid command syntax exits with code 2. Use `forven-agent --version`
to check the installed client. MCP returns structured application errors in
the tool result. Check `ok` and `error` as well as the protocol's `isError`.
For a missing dataset, inspect `available_datasets` in `forven-agent context`
or `forven_get_context(section="datasets")` before resubmitting.

```bash
python -m forven.agent health
python -m forven.agent context --out .tmp/ctx.json     # context is large; save it
python -m forven.agent skills --regime range_bound
python -m forven.agent list --status paper
python -m forven.agent pipeline                         # current stage, queue and worker counts
python -m forven.agent strategy S02545                  # full container
python -m forven.agent gate-report S02545               # why it is/isn't promotable to its next stage
python -m forven.agent readiness --symbol BTC/USDT --timeframe 1h --streams funding,oi  # is the data there?
python -m forven.agent readiness --strategy S02545      # the data contract of a registered strategy
python -m forven.agent status S02545,S02604             # {stage,status} for polling
python -m forven.agent runs --limit 10
python -m forven.agent result BT123                   # use a saved result ID
python -m forven.agent robustness-result R123         # poll one persisted validation
python -m forven.agent probation                      # read current records and entry candidates
python -m forven.agent probation S02545               # read one strategy's probation evidence
python -m forven.agent data-census --stream ohlcv       # freshness SLA census (late/breach series first)
python -m forven.agent paper-pool                       # paper occupancy, queue, door in force
python -m forven.agent readmit-candidates --days 30     # archives the research door would admit (report)
python -m forven.agent live-recheck                     # live strategies vs the new live gate (report)

# write / lifecycle
python -m forven.agent create-session --label hunt --objective "find paper strats"
python -m forven.agent register --file /abs/path/strat.py --session ADZ-0001
python -m forven.agent backtest --strategy S02545 --dataset BTC/USDT-1h --compact
python -m forven.agent backtest --strategy S02545 --dataset ADA/USDT-1h \
    --trade-mode short_only --params '{"base_horizon":48}' --compact
python -m forven.agent optimize --strategy S02545 --dataset BTC/USDT-1h --n-trials 30
python -m forven.agent verdict  --strategy S02545 --dataset BTC/USDT-1h --tests walk_forward,cost_stress
python -m forven.agent promote  --strategy S02550 --to gauntlet --from quick_screen

# Register and queue the configured workflow once
python -m forven.agent enqueue  --file /abs/path/strat.py --dataset BTC/USDT-1h
# then poll until paper or terminal
python -m forven.agent wait-paper --strategies S02545,S02604 --timeout 1800 --interval 90
# does the edge travel? the frozen rule on 15 coins over sealed research data
python -m forven.agent breadth S02545            # waits; --no-wait returns at once, --refresh reruns
```

## Library (best for sidecars / embedding)

```python
from forven.agent import ForvenAgentClient

fc = ForvenAgentClient()                       # http://127.0.0.1:8003 by default
health = fc.health()
if health["status"] != "ok":
    raise RuntimeError("Check Diagnostics and the runtime worker status before enqueueing.")

# explore the regime + past survivors before designing
ctx = fc.get_context()                         # datasets, template, param families
skills = fc.get_quant_skills(regime="range_bound")

# write a strategy .py to forven/strategies/custom/, then:
verdict = fc.enqueue_candidate("/abs/path/strat.py", "BTC/USDT-1h")
if verdict.get("enqueued"):
    final = fc.wait_for_paper([verdict["strategy_id"]], timeout=2400)
else:
    print(verdict.get("gate_report") or verdict.get("error"))
```

## The strategy-discovery loop (what the gates actually want)

0. **Check the data** before designing around anything beyond candles —
   `readiness --symbol … --timeframe … --streams …` (see *Data readiness* below).
1. **Design** a stateless `BaseStrategy` on closed bars. Follow the runnable
   `strategy_template` example. Single-side strategies can return two aligned
   Boolean series for entries and exits. Dual-side strategies declare both
   trade modes and return long entries, long exits, short entries and short exits.
   Keep `generate_signal` consistent with the vectorized `generate_signals`.
   Leave risk controls out of `default_params`. Declare compatible regimes
   and a small `parameter_space()`. Deflated Sharpe accounts for trials.
2. **`enqueue`** registers the file and starts or reuses its canonical workflow.
   It runs asynchronously. The scheduler checks data, widens sparse samples,
   screens the strategy, validates passing candidates and evaluates paper admission.
   The workflow honors operator approvals and all configured gates.
3. **`wait-paper`** keeps polling scheduled retries. It stops on paper, live,
   a terminal result or a hold that needs manual action. Check `wait_outcome`
   for each ID. The values `paper` and `live` describe the observed stage.
   Check `pipeline_stage` for probation. A `decision` can be a rejection
   while the strategy still has `stage: "quick_screen"`.
   `manual_action_required` means to review the hold before continuing.
   Exit 0 means all decisions were read. On `error` or `timed_out` the command
   exits 1. Pending rows keep `timed_out: true` and the last observed stage,
   if known. Read `gate-report` before resubmitting.

### Enqueue responses in 1.0.0

The Python and TypeScript shortcuts keep their existing arguments. When
`enqueued` is true, save `strategy_id` and `workflow_id` and poll the existing
work. Pending results have `quick_screen.pass` and `promotion` set to null.
Read the nested `gate_report` before resubmitting a blocked candidate.
If an enqueue response is lost, check the registered strategy before retrying.

Use the registered market, timeframe, trade mode and parameters. For changes,
use the standalone `backtest` command. The offline `quick_screen()` helper
provides a rough estimate only. Its threshold overrides cannot configure
an enqueue request. MCP's `forven_run_gauntlet_candidate` uses the same queue.
Its `backtest` and `promotion` fields stay null on submission. The optional
robustness summary reports `workflow_managed` while queued. The workflow
owns all required checks regardless of whether a summary was requested.
Use `forven_run_robustness` for independent selection of specific tests.
Read `submitted` for jobs to poll. During a Gauntlet repair, `deferred`
identifies tests already scheduled or awaiting review of new results.
A queued, running or retrying paper engine check reserves validation for
that strategy. Check the gate report again before resubmitting.

## Read the current gate before taking action

Run `python -m forven.agent pipeline` for the uncapped stage totals, queued,
running and completed work awaiting collection, blocked workflows, and the
largest queue. The scheduler reports worker activity independently. If that
sample is stale or missing, the active count is unknown.

Use `python -m forven.agent gate-report S02545` to check one strategy.
The CLI, MCP tool `forven_get_gate_report`, TypeScript client and in-app
assistant read the same dry run. Check `ok` before interpreting a report.

- `pipeline_stage` and `target_stage` describe the next decision. A Quick Screen
  pass leads to Gauntlet. The Gauntlet tests robustness and capacity for paper.
  Paper trades build evidence for reduced-size live probation. Graduation
  requires a separate verified live record. Both live decisions belong to
  the operator or an authorized watchdog.
- `comparisons` pairs each measured value with the direction and threshold
  actually applied. Missing observations have no pass or fail verdict.
  Advisory checks are recorded for review. The quick screen can widen its
  research window to get a representative sample. Run the configured workflow
  to use the effective preset and per-strategy requirements.
- `blockers` carries stable reason codes, repair actions and affected validation
  steps. Inspect `data_readiness` for missing feeds and coverage. On
  `untestable:<code>`, correct the testability problem before trying again.
  A capacity wait, such as `paper_queue_full`, needs no new backtest.
- `failed_gates` contains measured rejections. On a held-back test failure,
  pursue a new hypothesis and leave the held-back period untouched. A
  `holdout_review` instead needs operator review of existing evidence. Never
  resubmit to obtain another draw. If `pending_approval` is present, inspect
  the request in **Agents → Waiting for your decision**.
- `gate_reason_code` identifies the current gate reason. Check `blockers`
  for `retryable`, `validation_steps` and `validation_reruns` when present.
  Wait for scheduled work or changed evidence to be collected. Review
  removed tests and exhausted retries with the operator. Offline examples,
  what-if results and diagnostic coverage rows cannot become a baseline.
- `execution` reports the engine version and entry holds for paper and live
  strategies. Follow `execution.next_action`. Wait for a queued paper
  recheck and review `execution.paper_revalidation.reason_code` on a hold.
  A paper recheck cannot approve live trading. If a live baseline needs
  review, the operator must inspect the exact run in the strategy report.
  Open positions remain subject to existing exit controls.
- Follow `next_action`. Never infer permission from an empty failure list,
  a legacy readiness checklist or a pending approval. Only
  `agent_may_promote: true` identifies a possible non-forced research
  transition. The server checks the gates again on each request.
- `promote` supports the non-live targets `quick_screen`, `gauntlet`, `paper`,
  `archived` and `rejected`. These clients set `agent_request` so Forven
  applies the automated transition rules and refuses operator overrides.
  This extra restriction does not isolate a client that holds operator
  credentials. A direct REST client with those keys retains operator access.
  Share keys only with trusted tools.
- `paper-pool` shows occupancy and the queue; `readmit-candidates` lists recent
  archives the research door would have admitted (report only; the operator
  re-queues with `requeue`, which sends each archive back to the quick screen
  for a fresh gauntlet run under today's settings); `live-recheck` reports how live strategies fare
  against the new live gate (never demotes anything).
- Never set `force=true` to skip a gate.

## Data readiness (check before you build)

Check whether the required data exists before interpreting an empty backtest.
A missing input is different from a strategy that saw all its inputs and
produced no signals.

```bash
python -m forven.agent readiness --symbol ETH/USDT --timeframe 4h --streams funding,oi
python -m forven.agent readiness --symbol BTC/USDT --timeframe 1h --code-file /abs/draft.py   # scans the draft's columns
python -m forven.agent readiness --strategy S02545
```

```python
report = fc.get_data_readiness(symbol="ETH/USDT", timeframe="4h", streams=["funding", "oi"])
report["verdict"]   # "ready" | "needs_data" | "blocked"
report["summary"]   # one sentence
for req in report["requirements"]:   # candles, history, freshness, each feed (+ venue divergence when on the capital path)
    print(req["status"], req["label"], req["detail"], (req["fix"] or {}).get("label"))
```

- `ready` means the data checks passed. Review any freshness warnings separately.
- `needs_data` identifies missing observations. Follow the supplied `fix` when
  available or inspect **Data → Coverage**. Check existing jobs before starting a download.
- `blocked` can mean the input cannot be supplied for the requested period,
  symbol or venue. Review the reason before changing the research question.

Use the required research window returned by the server and include any
indicator warmup. Check each required stream across that window.

## Endpoint reference (for non-Python harnesses: Node/Tauri, curl, Codex)

The default origin is `http://127.0.0.1:8003`. Send requests with JSON bodies where required.

| Method | Path | Purpose |
|---|---|---|
| GET  | `/api/health` | liveness |
| GET  | `/api/ai-dropzone/context` | datasets, template, param families |
| GET  | `/api/quant-skills?regime=` | priors from past survivors |
| GET  | `/api/strategies?status=` | list strategies |
| GET  | `/api/strategies/{id}/container` | full strategy (status under `configuration`) |
| POST | `/api/lifecycle/strategies/{id}/enqueue` | queue canonical Quick Screen once |
| GET  | `/api/lifecycle/pipeline/activity` | stage counts, validation queue and scheduler sample |
| GET  | `/api/lifecycle/strategies/{id}/gate-report` | next decision, measurements, blockers and actions |
| GET  | `/api/lifecycle/strategies/{id}/readiness` | paper-readiness detail |
| GET  | `/api/data/readiness/strategy/{id}` | data contract of a strategy |
| POST | `/api/data/readiness` `{symbol,timeframe,streams?,history_days?,strategy_type?,code?}` | data contract of an idea |
| GET  | `/api/backtesting/runs?limit=` | recent runs |
| GET  | `/api/results/{id}` | one backtest result |
| GET  | `/api/robustness/results/{id}` | one persisted validation run |
| GET  | `/api/probation` | probation overview |
| GET  | `/api/probation/strategies/{id}` | read one probation record and current checks |
| GET  | `/api/data/sla?stream=&limit_worst=` | freshness SLA census of every stored series |
| GET  | `/api/lifecycle/paper-pool` | paper occupancy, limits, queue, door in force |
| GET  | `/api/lifecycle/paper-pool/readmit-candidates?days=&limit=` | archives the research door would admit |
| POST | `/api/lifecycle/paper-pool/requeue` `{strategy_ids}` | operator: send those archives back to the quick screen for a fresh run under current settings |
| GET/POST | `/api/lifecycle/paper-pool/live-recheck` | report-only live re-check (POST recomputes) |
| POST | `/api/ai-dropzone/sessions` `{label,actor,objective}` | open session |
| POST | `/api/ai-dropzone/sessions/{id}/close` | close session |
| POST | `/api/strategies/intake/register-file` `{file_path,source,session_id?}` | register a `.py` |
| POST | `/api/backtesting/run` `{strategy_id,dataset_id,trade_mode?,parameters?,...}` | backtest |
| POST | `/api/backtesting/optimize` `{strategy_id,dataset_id,n_trials?,...}` | optimize |
| POST | `/api/backtesting/verdict/run` `{strategy_id,dataset_id,tests?}` | robustness tests |
| POST | `/api/strategies/{id}/promote` `{to_status,from_status?,reason,force:false,agent_request:true}` | request a restricted non-live transition |

On a protected backend send `x-api-key` and `x-operator-key` for operator access.

### Read a report from the typed frontend client

Use the application client in SvelteKit so the request follows the active
installation and sign-in. Supply an ID from your current strategy list.

```ts
import ForvenAgent from '$lib/api/agent';

const report = await ForvenAgent.getGateReport('S02545');
if (report.ok) {
    console.log(report.stage, report.status, report.next_actions);
} else {
    console.warn(report.error, report.next_actions);
}
```

For a separate Node process, use the REST paths above with server credentials
from its private environment. Never expose operator keys in a frontend build.
See the [MCP guide](../../docs/mcp-server.md) for the stdio setup.
