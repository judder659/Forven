# Phase 5E · Does a larger queue help?

**30 December 2026 UTC · Keep the current admission setting.** With a half-hour refill and one developer, a larger queue helped when tasks were short. It produced the same number of useful results in less simulated time. Both long-task queues missed the required improvement. The result gives no authority to modify an installation.

[Plan](phase-5-settings/plan.json) · [Reference results](phase-5-settings/reference.json) · [Selected source fingerprints](phase-5-settings/sources.json) · [Prior 15-minute study](phase-2-audit.md#the-setting-controls-admission)

## What changed in the experiment?

The earlier four workloads had been inspected during development. This time the [independent timing calculation](../../scripts/queue_confirmation.py) and thresholds were fixed before generating six new synthetic queues. A single new seed produced two examples for each service-time range, with limits two and four taking turns going first. The ranges are deliberately chosen stress conditions. The six workloads do not represent the frequency of those conditions in any installation. The frozen plan digest was recorded before scoring. The inputs are now public regression data.

The proposed change is a single field, `research_settings.strategy_creation_max_in_flight`, from 2 to 4. Keep one developer identity and three host slots. Use the [ordinary scheduler](../../forven/scheduler.py) balanced 30-minute creation interval and a five-second headless poll. Retain the Phase 2 study budget of 12 attempts per day with outside sourcing disabled. These last two assumptions narrow the scope. Neither operator settings nor external provider traffic were sampled.

Each pair starts from the same disposable SQLite image. A worker reads the settings via the ordinary application settings path. The [headless test](../../tests/test_queue_confirmation.py) calls the actual creation cycle, task processor, claims and completion writer. It substitutes the task body with a timed reply and uses virtual seconds. Completions precede same-time admissions. Polls where no claim is possible are skipped. The test checks every admission and start against the independent FIFO calculation, restores the baseline settings, then reopens the database to check the saved values. Comparison times exclude process startup, network latency, accidental scheduler drift and model variance.

## Results

The criterion remained at least 10% more distinct valid results per active hour **on every queue**, at least ten valid per arm, no failures or duplicates, at most 2,500 modeled micro-USD per valid result and at most 100 ms modeled 95th-percentile scanner delay.

| Service range | First limit | Seconds at two | Seconds at four | Useful rate change |
| --- | ---: | ---: | ---: | ---: |
| 5–12 min | 2 | 9,962 | 6,002 | +65.98% |
| 5–12 min | 4 | 9,874 | 5,979 | +65.14% |
| 8–22 min | 2 | 12,779 | 11,369 | +12.40% |
| 8–22 min | 4 | 13,534 | 10,134 | +33.55% |
| 18–28 min | 2 | 17,146 | 16,991 | +0.91% |
| 18–28 min | 4 | 17,316 | 16,956 | +2.12% |

Across six queues each side had 72 attempts, 66 distinct valid results including 18 valid rejections, six insufficient samples and no duplicated attempts. Service durations, reply quality and costs were held identical by construction. Each side used a modeled 144,000 micro-USD, or 2,182 per useful result rounded up. Actual external spend was zero. The highest modeled p95 scan delay was 20 ms on both sides.

The pooled rate rose from 2.9475 to 3.5236 per active hour (+19.55%). Omitting one queue at a time yielded +15.01% to +25.82%. This sensitivity range is descriptive. The strongest uncertainty is how often real work resembles each stratum. The higher limit gave 53 earlier starts, 19 unchanged starts and zero later starts. The longest wait **after admission** rose from 27m 50s to 72m 20s because work entered the queue earlier. A larger backlog could therefore hold more work based on stale inputs.

Separate synthetic fault checks preserve the full 24,000 micro-USD cost per queue after a failed attempt or a repeated idea. In either case ten useful results remain at 2,400 each and the workload fails. Three missing observations leave only nine useful results and the measurement is inconclusive. An excessive writer delay also fails. Fault cases are separate from the six confirmation queues.

## What did the coordinator add?

A [separate paired exercise](../../tests/test_research_matched_work.py) restores the same paper book, roster and creation queue for each arm. The baseline runs ordinary creation without a research grant. The other arm adds a paper-observation grant. The development tape, budget, simulated replies and host capacity are identical. Each arm runs the same 12-task schedule. Workload dates are advanced under test control. The coordinator is explicitly ticked either side of that workload. This measures contribution and queue interference under a controlled ordering. It cannot measure wall-clock resource contention or the relative skill of different models.

| Paper case | Additional result with observation enabled |
| --- | --- |
| Two profitable near-duplicates | Confirmed overlap. The exclusion comparison favors keeping the book. |
| Direction reverses during follow-up | The prediction failed to repeat. No exclusion recommendation. |
| Missing fresh trades | Unresolved. A feed outage supplies no confirmation. |
| Analyst unavailable | No assignment, debit or decision. |
| Two eligible analysts | The preferred identity owns a single comparison. |
| Preferred analyst replaced during the test | The original assignment stops without publishing an outcome. |

There were zero provider calls, strategy changes or validation workflows in these comparisons. In every matched pair the admission list, worker start times and elapsed time agreed. The repeated creation tape and overlapping paper examples must not be pooled as independent discoveries. No human decision, false-alarm rate on real histories, market return or model productivity improvement was established. The operating comparison covers the observation grant only. Other mission types can consume shared creation slots.

## Reproduce and decide

Use a [disposable source copy and isolated test profile](local-handoff.md#reproduction). Run the verifier for the mathematical reference and the tests for application behavior. The verifier alone cannot attest to application behavior. Source fingerprints cover selected modules in the tested development copy. Repeat on a locked release candidate before applying any conclusion to it.

```bash
python -B scripts/queue_confirmation.py verify docs/agent-research/phase-5-settings \
  --expected b0f8c3235cf5088599f26dc41b00e2cb66c7eb687e05f06ac16fae76da9fe6f8
python -m pytest -q -n 3 tests/test_queue_confirmation.py tests/test_research_matched_work.py tests/test_research_replay_cadence.py
python -m pytest -q tests/test_research_settings_study.py
```

No change is recommended. A future trial needs fresh, representative workload recordings including polling delays, actual worker availability, outside sources, measured scan delays, failed calls and observed costs. Capture the operator's effective settings and queue revision first. If a separately authorized change is ever made, compare later windows on the same metrics, restore the exact captured value on regression, then verify a fresh read after restart. Keep this offline evidence separate from the app's original fixed study, independent review, strategy qualification and any deployment decision.
