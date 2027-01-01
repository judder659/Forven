# Checking a mission against earlier studies

Use the [Discoveries pilot](phase-3-pilot.md) on a disarmed paper profile. These operator views require no new experiment, reviewer call, model subscription or held-back test.

## What was known when the plan was frozen?

Open a completed Phase 2 comparison in **Agents → Missions** and select **Show prior evidence**. The timestamp is when Forven froze this experiment. The count on the original mission records individual measurements. This panel counts earlier experiments and distinct sets of inputs. Several measurements can belong to a single experiment. Several experiments can replay one workload.

Forven includes a saved study from another mission only when all its measurement IDs occur in the frozen declaration, its current version was already saved at that time, the comparison terms match and the source still passes verification. A correction request disqualifies the disputed study even if it was filed later. The concern follows the experiment across new reviews of the same immutable measurements. A new review alone cannot clear it. An empty list can therefore coexist with measurements in the original declaration.

The panel shows up to five examples. It groups repeats on identical inputs while retaining evidence for opposing outcomes. **View prior study in Discoveries** opens that exact version. A superseded or withdrawn version becomes unavailable. The lookup cannot change the plan or turn a prior observation into an independent confirmation.

## What changed after the study?

Open a saved result in **Discoveries**, compare studies and expand **Selected study · Plan and version history**. Check the plan author, primary measure, required sample, simulation conditions or market period and alternative explanation. The open question is a suggested follow-up from the comparison template.

The version list shows each import time and any correction category attached to that version. A new version supersedes the previous one. A higher review version refines the record of review activity, which can include a queued request. It does not establish a new measurement, independent acceptance or resolution of prior concerns. The audit rechecks the input source, identity chain, measurement links, review references and chronology. Older entries have no navigable copies of earlier conclusions or private review text.

**Saved through (UTC)** restricts the current version to ones already saved then and hides later correction requests in search results, details, review coverage and the version list. This date cannot revive a superseded finding or bypass a current source restriction. Current concerns continue to exclude the study from the prior evidence panel and from eligibility for agent guidance.

## Read contracts

- `GET /api/research/missions/{mission_id}/experiments/{experiment_id}/prior-evidence` uses the server's frozen scope. It accepts no client filters.
- `GET /api/research/findings/{finding_id}/comparison` includes the selected study's `provenance`. Its optional `as_of` uses the same date rules as search.
- Both routes require operator access, return private uncached responses and recheck local source versions before answering. A changed source, access denial or timeout can require a fresh read.

See the [backend checks](../../tests/test_research_prior_evidence.py), [panel tests](../../frontend/src/tests/priorEvidence.test.ts) and [historical references](historical-import.md). Historical pointers never qualify here.
