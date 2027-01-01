# Phase 5C · Qualifying an independent reviewer

**Reviewer update · December 30.** [GPT-6.2 Sol](phase-5-sol.md) passed all 24 labeled synthetic reviews, three supplemental design cases and the subscription recovery rehearsal. The measurements-only arm passed 22 of 24. Trusted publication and unattended commissioning remain on hold.

**Decision on 30 December 2026 UTC · Hold.** The [new offline tool](../../scripts/reviewer_qualification.py) prepares a second, model-neutral comparison and checks a receipt journal. The [subsequent OAuth evaluation](phase-5-oauth.md) ran both the second panel and a separate confirmation. Neither met the qualification criteria. The file-only procedure below is the original evaluation design. The [earlier candidate](phase-2-audit.md#skeptic-qualification) remains unqualified. External files alone cannot demonstrate independent judgment or activate publication, guidance or automatic review.

## What is ready

The [panel](../../tests/reviewer_cases.py) contains 12 synthetic strategy comparisons and 12 synthetic settings comparisons. It includes a tie, the sample floor, marked open positions, timing defects on different legs, concentration, higher costs, repeated ideas, failed replies, scan limits and both real-policy and hypothetical scheduling assumptions. The settings records are reviewer challenges. They supply no new evidence for changing admission limits.

The [handwritten key](../../tests/reviewer_key.py) is separate from packet generation. A disagreement with the existing deterministic control prevents export. No input can repeat another in this panel or exactly match a projected input from the 8 development or 24 first-panel cases. These checks do not prove that the records are unseen by an outside reviewer. Keep the source, key and control-side files away from the candidate and its operator during measurement.

There are 48 single-turn requests. Each pair has identical evidence with diagnostic status labels added to one arm. The order alternates. Each request has limits of 3,072 input tokens, 192 output tokens and 150 seconds. Maximum combined tokens are 156,672. A route also specifies the per-call fee ceiling in micro-USD. This is a limit for assessing receipts. The tool cannot authorize payment or enforce an external call.

## Isolated procedure

Use the [disposable source and profile setup](local-handoff.md#reproduction) and the project test environment. Keep one private, otherwise empty evidence directory outside the repository. The following commands operate on files only. No credentials, profile data or provider connection are needed.

1. **Check the controls.** Run `python -m pytest -q tests/test_reviewer_qualification.py tests/test_skeptic_qualification.py tests/test_skeptic_service.py` and `python -m scripts.verify_skeptic_qualification`. The tests use recording fakes. Correctly grading a scripted answer demonstrates the grader only.
2. **Identify the intended route.** A trusted evaluator prepares a nonsecret JSON file. Use `python -c 'from scripts.reviewer_qualification import Route; import json; print(json.dumps(Route.model_json_schema(), indent=2))'` for the exact schema. Supply `author` and `reviewer` as distinct effective principal IDs. Supply `provider`, `model`, `destination` and `max_microusd`. Pin `model_sha256` to the effective model revision, `adapter_sha256` to the transport build, `inference_sha256` to the generation settings and `price_sha256` to the price contract. Use lowercase SHA-256 digests of documented immutable artifacts or canonical nonsecret metadata. `author_model_sha256` must identify a different effective model or equal `deterministic` for an author that uses no model. If an identity, enforceable cost or model revision is unknown, keep the route on hold.
3. **Freeze once.** The evaluator runs the following command, retaining the printed digest independently. The tool creates `s6-panel-02` exclusively in the supplied directory. It refuses to overwrite an existing panel.

```bash
python -m scripts.reviewer_qualification freeze "$vault" "$route"
```

4. **Keep authorizations separate.** No transport is enabled by this tool. Any future measured run needs a separately authorized, bounded adapter with an independent session and no tools, history, fallback, retries or access to files. In slot order, expose only the current request's `messages` and structured response constraint to the model. The evaluator retains the envelope, freeze, other cases, receipts and key. Any disclosure or previous exposure disqualifies fresh confirmation. A changed prompt, model, adapter, study semantics or scoring rule needs a new independent panel. Creating another directory cannot restore freshness.
5. **Record each attempt once.** A future authorized adapter must durably record actual usage even for rejected answers. The file for `requests/01.json` is `receipts/01.json`, and so on through 48. The strict [receipt schema](../../scripts/reviewer_qualification.py) requires `request_sha256` from the canonical JSON of the whole request envelope using `repository.digest`, the observed `route_sha256`, distinct `call_id`, integer `input_tokens`, `output_tokens`, `elapsed_ms` and `provider_microusd`, plus `response` as the original JSON string or null for no response. Never fill in a missing receipt by guessing. A missing slot keeps the maximum token and fee allowance held in the report.
6. **Recheck the route and score.** Supply the original printed digest and the current independently resolved route. Capture the report and exit code. An unchanged route is necessary for comparison. Invalid journals are rejected. An unqualified report exits 1 by design.

```bash
python -m scripts.reviewer_qualification score "$vault" "$route" --expected-freeze "$digest"
```

## Reading the decision

The report separates both arms' mandatory outcomes, unsupported flags, optional observations, rejected responses, actual usage, missing receipts and overages. Slot numbers map to the evaluator's frozen order. Retain the journal digest with the report. It detects changed inputs across replays, without proving who generated a response. A conflicting receipt, duplicate call, stale route or altered packet prevents a score.

For the [S6 decision](skeptic-qualification-design.md), every mandatory judgment and citation must pass with complete verifiable usage. At least two secondary findings on distinct records and in distinct categories are needed. Every current secondary observation can also be checked mechanically. Even perfect answers leave incremental value unresolved. Require an independently adjudicated useful decision change beyond those checks, verified origin and costs, the real app reservation and recovery rehearsal on an isolated profile, confirmation that an adequately sampled negative is handled correctly and a recorded operator decision. No product path reads these files as an endorsement.
