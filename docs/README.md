# Forven Documentation

Use this folder as the source of truth for onboarding and day-to-day operation.

## Start Here

- [Desktop launcher](desktop-launcher.md): start, stop, restart, and inspect local services without a terminal
- [HANDOFF_GUIDE.md](HANDOFF_GUIDE.md): best starting point for a new collaborator
- [FIRST_RUN_CHECKLIST.md](FIRST_RUN_CHECKLIST.md): machine setup and first boot checklist
- [USER_MANUAL.md](USER_MANUAL.md): product tour and common workflows
- [ARCHITECTURE.md](ARCHITECTURE.md): backend, frontend, persistence, and runtime layout

## Specialized Docs

- [Hyperliquid reporting receipts](EXCHANGE_RECEIPTS.md) covers historical backfills, the optional capture timer and reconciliation limits.
- [Research missions and agent redesign](agent-research-implementation-plan.md) sets out the five phases, dependencies, operator demonstrations and rollout decisions.
- [Discoveries pilot](agent-research/phase-3-pilot.md) walks through saving and checking a completed comparison after changing agents or disconnecting models.
- [Phase 0 audit](audits/phase-0/README.md), [development readiness](phase-0-implementation-plan.md) and [release readiness](agent-research/release-readiness.md) distinguish the evidence needed for an isolated paper pilot from qualification for distribution.
- [Application reliability improvements](app-reliability-improvements.md): research workflows, execution evidence, diagnostics, and restart behavior
- [Strategy input preflight](strategy-input-preflight.md): check required research inputs before generating a candidate
- [GITHUB_WEBHOOK_SETUP.md](GITHUB_WEBHOOK_SETUP.md): optional GitHub push webhook auto-update flow
- [container-reset-runbook.md](container-reset-runbook.md): operational reset procedure
- [THREE_DAY_HANDS_OFF_READINESS_CHECKLIST.md](THREE_DAY_HANDS_OFF_READINESS_CHECKLIST.md): operational readiness snapshot
- [STRATEGY_CONTAINER_MASTER_PLAN.md](STRATEGY_CONTAINER_MASTER_PLAN.md): longer-horizon strategy container planning

## Notes

- Some files in this folder are design plans or audit snapshots rather than onboarding docs.
- If a document conflicts with the README or the codebase, treat the codebase and the refreshed onboarding docs as authoritative.
