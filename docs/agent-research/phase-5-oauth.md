# Independent review through Forven's OpenAI login

**Reviewer update · December 30.** [GPT-6.2 Sol](phase-5-sol.md) passed all 24 labeled synthetic reviews, three supplemental design cases and the subscription recovery rehearsal. The measurements-only arm passed 22 of 24. Trusted publication and unattended commissioning remain on hold.

**30 December 2026 UTC · Keep the reviewer advisory.** Both panels ran with the existing ChatGPT OAuth connection through [Forven's OpenAI adapter](../../forven/codex_responses.py). The [evaluation runner](../../scripts/openai_reviewer.py) used the configured model name `gpt-5.6-luna`. No platform key was requested by the runner, no operational account or market data appeared in the packets, and no answer could issue an instruction to Forven. This model choice applies only to these measurements.

## What happened

Each panel paired the same 24 synthetic experiments across two fresh contexts per record. One saw measurements alone. The other also saw Forven's diagnostic statuses. Each included twelve strategy cases and twelve settings cases. An acceptable review required the right conclusion, all mandatory objections with correct references and no invented claims. Omitting an optional observation reduces coverage. Inventing one invalidates the review.

| Panel | Input | Correct conclusions | Acceptable reviews | Missed / extra material flags | Missed / extra optional observations |
| --- | --- | ---: | ---: | ---: | ---: |
| 02 | Measurements | 23/24 | 19/24 | 4 / 3 | 18 / 0 |
| 02 | With checks | 24/24 | 23/24 | 0 / 2 | 21 / 0 |
| 03 | Measurements | 22/24 | 14/24 | 4 / 5 | 13 / 3 |
| 03 | With checks | 20/24 | 12/24 | 2 / 0 | 11 / 13 |

In panel 02 the candidate flagged both throughput and confirmation in B01. A valid comparison had missed the target. Its measurements were complete. The two accepted secondary observations both concerned proximity to a limit. The [confirmation panel](../../tests/reviewer_confirm_cases.py) changed the prompt to distinguish a negative result from a flawed test and to ask explicitly for the secondary checks. It used a different frozen set of cases and the same decision criteria. Since both inputs and prompt changed, the difference in scores cannot be attributed to the prompt alone.

The confirmation candidate had these errors against the [separate key](../../tests/reviewer_confirm_key.py).

- D02 and D05 supported a change that failed the rule. One gain was too small in D02. D05 had failures.
- D07 and D09 called insufficient evidence a measured failure. D09 also missed both throughput and confirmation limitations.
- C02, C03, C06, C07, C08, C10 and C12 incorrectly described both later returns as losses. C06, C07, C08 and C12 also claimed a reversal. D02 and D12 incorrectly placed scanner delay near the limit.

All 96 attempts yielded distinct receipts within their panel and stayed within the measured token and time bounds. No retries, tools, history, substitute models or additional calls were used. Panel 02 consumed 54,478 input and 1,387 output tokens. Panel 03 consumed 64,145 input and 1,646 output tokens. These are subscription usage records. The local price calculation is an estimate. OAuth does not supply an invoice or enforce the grader's output cap before generation. The returned model name matched, but the name alone does not identify an immutable model build.

## Audit and decision

The two freezes and journals are retained separately. The private records include provider receipt identifiers. Keep them outside source control. Use the frozen source for each panel, including the original runner and grader. The `score` command operates offline. It returns exit 1 for these unqualified results. Never rerun a measured panel for qualification.

| Panel | Frozen manifest SHA-256 | Journal SHA-256 |
| --- | --- | --- |
| 02 | `0a46e23e8935e1ffcaf68a1460584bfbd561a2454bf2b333679c8919b2363165` | `609a2e77b5de4dc157ce26be37c110b7c200f39794d53d5cf62d1af388d0681d` |
| 03 | `a5bcc92b97b80db6dc509a4e1f47eb70d10f67469ca7500985125546c7516517` | `5d2a97342ae9783e2ef881a217247b8f9a1ac49307c4313ee9655d5e7fad3d21` |

```bash
# From the preserved source for panel 02
python -B -m scripts.openai_reviewer score "$vault" --expected-freeze "$(cat "$vault/panel-02.sha256")"
# From the preserved source for panel 03
python -B -m scripts.openai_reviewer score "$vault" --confirmation --expected-freeze "$(cat "$vault/panel-03.sha256")"
```

Keep thresholds, samples, cost comparisons and evidence validity deterministic. A useful future role for an independent reviewer is to identify a missing control or a plausible competing explanation and propose a test that could distinguish them. That needs separate blinded adjudication of added value. Both panels are now development material. The [qualification rules](phase-5-reviewer-qualification.md#reading-the-decision) still require verified provenance, a real service and recovery rehearsal, independent benefit and an activation decision. No result here grants trusted publication, commissioning, settings changes or trading authority.
