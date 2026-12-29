# Security Policy

Forven runs a local API and can execute custom or generated strategy code.
If you connect an exchange or a model provider, your installation can also
hold credentials. Please report potential vulnerabilities privately.

## Reporting a vulnerability

**Please do not open a public GitHub issue for security problems.**

Use **Security → Report a vulnerability** on this repository. If that option
is unavailable, email **judder@forven.app**.

Include the affected version or commit, a description of the issue, steps to
reproduce it and the likely impact. Remove credentials and personal data from
any examples or logs. We aim to acknowledge reports within a few days.
Please allow reasonable time for a fix before any public disclosure.

## Supported versions

Forven publishes [versioned releases](https://github.com/judder659/Forven/releases).
Security fixes land on the `main` branch. Before reporting, check the
latest `main` in an isolated test profile without credentials. Follow the
[upgrade guide](https://forven.app/docs/updating) before changing an existing
installation.

## Scope & hardening notes

Review the [environment settings](.env.example) before connecting services.

- **Keep the API on localhost.** Use `FORVEN_BIND_HOST=127.0.0.1`. A default
  local installation can accept requests without a key. Configured keys apply
  on localhost too. A non-loopback bind [requires both](forven/api_security.py)
  `FORVEN_API_KEY` and `FORVEN_OPERATOR_KEY`. Never expose the API to the
  internet without authentication and a TLS-terminating proxy.
- **Review agent permissions.** Agents can read untrusted web content.
  Check the tools and external services you enable. Hosted model providers
  can receive prompts, code and tool results.
- **Paper trading is the only supported mode.** Testnet submits orders to
  a test exchange. Mainnet risks real funds, including during probation.
  Read the [disclaimer](DISCLAIMER.md) before connecting a wallet.
- **Review custom and AI-generated code.** Forven screens strategy source
  and has a [separate worker for signal generation](forven/sandbox/strategy_worker.py).
  These safeguards cannot make arbitrary Python safe. Only register code
  you trust. Keep credentials and private databases out of test profiles.
- **Review Bot Factory isolation.** Forven handles orders and keeps exchange
  keys and the master encryption key out of bot processes. On Windows, check
  the activity log to verify whether the [low-integrity sandbox](docs/bot-isolation.md)
  started. Bots can still run if that protection is unavailable.
- **Limit MCP access.** A connected client can use the permissions granted
  to the [MCP server](docs/mcp-server.md). Keep operator credentials private.

Thank you for helping keep Forven and its users safe.
