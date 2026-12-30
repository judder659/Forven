# Agent budget and receipt recovery

`agent_daily_cost_cap_usd` applies to this Forven profile. A missing or nonpositive value leaves the limit off. Invalid settings or an unreadable ledger stop paid dispatch. Restore access to the correct profile, complete its migrations and inspect usage before retrying. Follow the [upgrade and recovery guide](../UPGRADE.md) for storage problems. Keep the database, sidecars and profile together.

## What a positive cap permits

Before each paid attempt, the worker reserves the maximum request cost in the profile database. Workers share remaining capacity. A retry or configured fallback needs its own reservation. The worker releases unused capacity when it records the response. A request can be held even when its expected cost is small.

These routes use the first-party OpenAI API key path, the full model input context and the adapter's 8,192-token completion limit. The amounts follow [Forven’s local pricing table](../../forven/cost_pricing.py) and round up to a millionth of a dollar.

| Model and context reference | Maximum input tokens | USD reserved per attempt |
| --- | ---: | ---: |
| [gpt-4o-mini](https://developers.openai.com/api/docs/models/gpt-4o-mini) | 128,000 | 0.024116 |
| [gpt-4o](https://developers.openai.com/api/docs/models/gpt-4o) | 128,000 | 0.401920 |
| [gpt-4.1-mini](https://developers.openai.com/api/docs/models/gpt-4.1-mini) | 1,047,576 | 0.432138 |
| [gpt-5.2](https://developers.openai.com/api/docs/models/gpt-5.2) | 400,000 | 0.814688 |

The cost limit depends on these model bounds, local rates and returned token counts. Provider invoices can differ. External activity on the same key, service fees and pricing changes sit outside this calculation. Use provider-side limits where available.

- A loopback LM Studio endpoint and [OpenRouter free variants](https://openrouter.ai/docs/guides/routing/model-variants/free) explicitly ending in `:free` can run at zero cost. Normal model selection, credential checks, tool permissions and approvals still apply.
- Other paid routes wait under a positive cap. This includes ordinary Z.AI, MiniMax, Anthropic and paid OpenRouter configurations, OpenAI OAuth/Codex, unlisted models, remote LM Studio and external Claude Code runs. A price entry alone cannot establish their maximum charge. Check Agents setup for the selected provider, credential type and model. The worker never selects a new route to clear a hold.
- The guarded paths include agent tasks, queued Brain cycles, Assistant streaming and Deep Dive. Legacy text-only Brain and Discord calls, scheduled daily learning, auxiliary recall outside a tool and text-only fallback supply no reliable receipt. Paid use of these paths waits when capped. Recall can still return local search results.
- Model requests inside a worker tool, including cached artifact analysis and backtest skill extraction, use the original task and require a current tool grant. Each paid request needs a verified cost bound and its own usage receipt even with the daily cap off. An agent backtest waits for its optional insight before the next model turn. A skipped insight leaves the backtest result intact.
- This setting does not cover independent AI consumers such as Bot Factory, smart approvals, the AI test command, standalone backtest insights or separate strategy design tools.

## Inspect usage

Open **Agents** and the affected task. A reserved amount is capacity held for an unsettled request. An estimate uses a conservative token rate for unpriced usage. An unavailable amount means the ledger cannot establish a complete total. A verified free call is separate from either case.

Fleet and yield use the same rolling UTC interval. A legacy daily-only amount that overlaps the first partial UTC day is included as an upper bound. All activity includes work unrelated to creating strategies. The daily budget resets at UTC midnight and assigns each call to its dispatch day, including responses received later.

When a task predates individual receipts, recovery preserves its prior charge or estimate in a single ledger row with an ID beginning with `legacy-task:`. Its agent and UTC day stay the same when a retry starts. The daily report counts that charge once.

Read `GET /api/agents/spend?days=1` through the authenticated local API. The `outstanding` list includes up to 100 unresolved calls across dates, prioritizing capped calls. It includes the local call ID, provider, model, request time, task and reservation. Positive task IDs refer to agent tasks. Negative IDs identify Brain queue items by their absolute value. Zero denotes an unlinked call. The task audit also exposes `pending_call_ids`.

## Reconcile an interrupted request

1. Pause new attempts for the affected work. Check the task audit for prior tool effects. A timeout, a restart or a missing response can leave a billed request outstanding.
2. Match the local call to a trusted provider receipt using the profile, provider, model, UTC request time and recorded work. The local ID is not a vendor request ID. A `conflicting_usage` hold means that two counts for the same field disagree or the reported total differs from the sum of input and output. If the match is ambiguous, leave the hold in place. Never invent a zero-token receipt or delete rows to free capacity.
3. An operator with local profile access can apply the verified receipt using Forven's Python environment. Verify the profile path and make a consistent backup first. Enter only the local call ID and the provider's complete input and output counts.

```python
from forven.agent_billing import settle_call
from forven.db import FORVEN_DB

print(FORVEN_DB)
call_id = input("Verified local call ID ").strip()
incoming = int(input("Provider input tokens "))
outgoing = int(input("Provider output tokens "))
settle_call(call_id, {"input_tokens": incoming, "output_tokens": outgoing})
```

4. Read the spend report again. Reapplying the same receipt has no further effect. A conflicting receipt or an overrun requires investigation. If the new usage exceeds the reservation, Forven records the charge and blocks further paid work for that day. The affected task keeps its overrun hold across UTC midnight. Applying the same receipt again cannot clear it.
5. Review and resume a safe checkpoint only after reconciling any tool effect. Receipt settlement never runs the task. A previous day's unresolved reservation remains visible and protects that task against replay. There is no automatic release for an ambiguous provider outcome and no remote write endpoint for changing receipts.

For a verified zero-cost agent request, queue recovery can release the billing reservation without a receipt. The journal retains the interrupted attempt and can still accept late usage. Tool and approval checks still apply.

Queued Brain cycles and agent tasks save tool progress across worker restarts. A retry of the same task can reuse a confirmed result. An interrupted tool with an uncertain outcome requires review even after billing settles. A queued Brain cycle also stays blocked if a capped request is still outstanding at recovery. Check the original task before issuing a new instruction, which starts separate work.
