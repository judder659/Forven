"""Shared public acceptance cases. Synthetic and intentionally credential-free."""

from forven.portfolio.examples import SCOPE, T, account, batch, intent, markets, policy

__all__ = [
    "SCOPE",
    "T",
    "account",
    "batch",
    "intent",
    "markets",
    "policy",
    "verified_mainnet",
]


def verified_mainnet(at: float, equity: int = 1000) -> dict:
    """Synthetic daemon evidence. All venue clients are supplied by the test."""
    wallet = dict(accountValue=equity, totalMarginUsed=0, totalNtlPos=0)
    return {
        "running": True,
        "account_equity": equity,
        "last_prices": {"BTC": 100},
        "last_tick_ts": at,
        "exchange_account": dict(
            wallet,
            network="mainnet",
            account_scope="verified",
            source="exchange",
            synced_at=at,
            entry_wallets={"main": wallet.copy()},
        ),
        "account_equity_synced_at": at,
        "exchange_positions_synced_at": at,
        "last_reconcile": at,
        "last_reconcile_scope": "verified",
        "last_reconcile_status": "ok",
        "recovery_status": "ok",
        "recovery_network": "mainnet",
        "reconciliation_issues": 0,
    }
