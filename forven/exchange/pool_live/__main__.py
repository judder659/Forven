"""Only the explicit standalone entry point starts a service."""

from forven.exchange.pool_live.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
