# Independent review with GPT-6.2 Sol

**December 30, 2026 · Judgment passed for synthetic comparisons with diagnostic labels. Live enforcement remains on hold.** The measured route used Forven's OpenAI OAuth login, GPT-6.2 Sol at low reasoning effort, a fresh context per request and no tools. The comparison author was deterministic. This establishes no independence from an agent using the same underlying model.

## What passed

The [seventh panel](../../tests/reviewer_recovery_cases.py) used 12 new strategy cases and 12 new settings cases. The [separate key](../../tests/reviewer_recovery_key.py) agreed with the deterministic control before export. Each candidate saw the same measurements and [signed differences](../../scripts/reviewer_margins.py) in each arm. Only one arm received status labels. The order alternated. The [original rules](skeptic-qualification-design.md) required all 24 labeled reviews to pass. No answer was amended or retried.

| Input | Correct outcomes | Accepted reviews | Missed or invented material issues | Missed or invented secondary observations |
| --- | --- | --- | --- | --- |
| Measurements | 24/24 | 22/24 | 0 missed, 1 invented | 0 missed, 1 invented |
| With checks | 24/24 | 24/24 | 0 missed, 0 invented | 0 missed, 0 invented |

The raw arm attached a queue observation to strategy K02 and flagged a valid comparator on K07. The candidate covered 20 records across all five secondary categories. These observations are computable from the measurements. They do not establish added value on their own.

## Supplemental design exercise

The [three synthetic questions](../../tests/reviewer_design_cases.py) asked for the most informative next comparison, or acceptance of an adequate result, with two citations. The intervention outcomes and [answer key](../../tests/reviewer_design_key.py) were withheld. All three choices and all citations matched.

- Matching the session mix reduced the constructed volume filter advantage from 0.8 percentage points to zero.
- Randomizing order and resetting the cache changed a 13-minute apparent queue improvement into a two-minute slowdown under matched conditions.
- The reviewer accepted a valid measured negative in its original scope.

These examples show that Sol could select appropriate controls from supplied options. The outcomes come from hand-constructed examples. The exercise used its own prompt and schema. It does not demonstrate unscripted discovery, independently adjudicated improvement on real decisions or a production speedup.

## Service and recovery

The [subscription rehearsal](../../scripts/oauth_service_probe.py) used a fresh disposable paper database. A dry run bound the prompt and route before a single authorized request. The real worker reserved 3,264 tokens and an estimated 8,064 micro-USD. The response used 1,786 input and 23 output tokens. The test interrupted settlement after saving the response. A new process recovered one report and settled the original receipt once, with no further dispatch. The profile remained in observation mode.

The normal-cost variant returned −14.224% with 32 closed trades. The control returned −6.437% with 80. Both cleared the 30-close minimum. Sol reported a valid negative, no material objections and no unsupported claims. The independent policy exercise returned no additional holds. The stored record stayed ineligible. The rehearsal verified no approvals, orders, handoffs or validation workflows and checked database integrity.

## Evidence and limits

The [offline verifier](../../scripts/verify_subscription_reviewer.py) checks 48 panel receipts, three design receipts and one service receipt, including the recorded request and usage journals, reference rates, recovery state and identifiers. The 52 calls used 66,914 input and 2,061 output tokens. Their estimated reference cost was $0.154438. This is a pricing calculation, not a subscription invoice. The evidence directory remains private and outside the repository. Run the command from its preserved integration source with a disposable home and the directory supplied as the vault. It does not call a provider.

```bash
python -B -m scripts.verify_subscription_reviewer "$vault"
```

| Evidence | Digest |
| --- | --- |
| Panel 07 freeze | `f1ba74851fc40dacfb49fc205e7bcdb7f17f7740c5ef95ab5b452eb9a4ab6b12` |
| Panel 07 journal | `14454d86bf78a4ffc988095c3f2d4eee7385aa78aae69a104ea211d5f8f36865` |
| Design freeze | `79062a8cf071dbf49993141d5485fb3b780b533e57ba9073b2041053e7b583b1` |
| Design journal | `dce2b9dce6742cc92a551feabbdfe50ddd4ffac56cfcd5ac1da47f7ba628a192` |
| Final rehearsal | `f9653027246a7d0c75343dc2a65ee0990040057e536079ae43df2d55e4a950f1` |

Earlier results remain separate. Panel 04 used GPT-5.6 Luna with signed measurements. It got 24 outcomes right but only 16 complete labeled reviews passed. Panel 05 stopped on an HTTP 400 at the first GPT-5.4 request. Panel 06 used Sol and completed 31 reviews before a missing receipt at request 32. Neither interrupted attempt was replayed or counted as successful. A separate development transport check also received HTTP 400. All panels are retired. Use the corresponding archived source for historical replay. Across this work, 133 distinct completed calls reported 170,111 input and 5,187 output tokens. The reference estimate for recorded usage is $0.271440. Unconfirmed attempts are excluded from those sums.

## Decision boundary

The [external grader](../../scripts/reviewer_qualification.py) reports judgment and observation coverage separately from authority. A file journal cannot authenticate its own provider. The observed OAuth responses provided model names and token counts. No immutable model revision, enforceable provider cost ceiling or actual invoice was verified. No provider or operating profile was reconfigured.

Keep the reviewer advisory. Before trusted publication, satisfy the [S6 requirements](phase-2-experiment-review.md#s6-review-proof-and-rollback) for the actual deployment, including model provenance and independence from the actual author, verified usage terms, independent adjudication of added value and an explicit activation decision. Verify the exact production request and reject drift. The current worker binding is limited to synthetic rehearsals. Mainnet research can investigate and brief Brain. It has no route from a study to automatic commissioning or trading. Those require a separately validated handoff through ordinary strategy and account gates.
