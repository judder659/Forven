# Forven documentation

[Install](https://forven.app/download) · [Walkthroughs](https://forven.app/docs/walkthroughs) · [Releases](https://forven.app/changelog)

If you already run Forven on this machine, [check the upgrade steps](https://forven.app/docs/updating) before launching a new checkout. A second copy can open the same profile.

## Start with one experiment

1. [Run the bundled Bitcoin example](FIRST_RUN_CHECKLIST.md) using a fresh profile. Keep paper trading selected and skip the optional services.
2. [Read the report](https://forven.app/docs/walkthroughs/backtest). Compare dates, trading costs and the benchmark before changing a rule.
3. [Build a strategy](https://forven.app/docs/walkthroughs/build-a-strategy) and trace one simulated trade to its entry signal.
4. [Check the strategy in The Forge](https://forven.app/docs/walkthroughs/run-the-gauntlet) and [follow paper trades](https://forven.app/docs/walkthroughs/paper-trade) as new prices arrive.

## Find a guide

| Task | Guide |
| --- | --- |
| Start or stop services | [Desktop launcher](desktop-launcher.md) · [Troubleshooting](https://forven.app/docs/troubleshooting) |
| Prepare market data | [Get prices](https://forven.app/docs/walkthroughs/get-data) · [Check inputs before generating a strategy](strategy-input-preflight.md) |
| Review a result | [Backtest history](https://forven.app/docs/backtesting) · [PnL Calendar and All Trades](https://forven.app/docs/trade-history) |
| Use research tools | [Optional AI providers](https://forven.app/docs/walkthroughs/agents) · [MCP server](mcp-server.md) · [Agent client](../forven/agent/README.md) |
| Manage a workspace | [Settings](https://forven.app/docs/settings) · [Backups](https://forven.app/docs/maintenance) · [Security](../SECURITY.md) |
| Work on the source | [Architecture](ARCHITECTURE.md) · [Development guide](../AGENTS.md) · [Release checks](RELEASING.md) |

## Reference and operations

- [User manual](USER_MANUAL.md) and [upgrade and recovery notes](UPGRADE.md) cover the 1.0.0 release. See [what changed since then](https://forven.app/docs/whats-new) and the [current documentation](https://forven.app/docs).
- [Application reliability](app-reliability-improvements.md) covers strategy revisions, diagnostics and interrupted work.
- [GitHub webhook setup](GITHUB_WEBHOOK_SETUP.md) describes optional updates triggered by a push.
- [Container reset runbook](container-reset-runbook.md) covers recovery from inconsistent stored state. Check the scope and backups before using it.

Design plans and audits describe the revision they reviewed. Check the [published releases](https://github.com/judder659/Forven/releases) when comparing instructions with an installation.
