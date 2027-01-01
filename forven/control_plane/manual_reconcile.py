"""Shared account and evidence checks for manual CLI and API reconciliation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from fastapi import HTTPException


class WalletRoute(Protocol):
    @property
    def testnet(self) -> bool: ...

    @property
    def scope(self) -> str | None: ...

    def is_current(self) -> bool: ...


_INCOMPLETE = (
    "Reconciliation did not verify every account and order. Check Live Trades and "
    "Diagnostics, then retry on the same network."
)


def _recovery_stamp(state: dict) -> dict:
    # Heartbeats, prices and scanner statistics can advance during the venue
    # request. A newer hold or a replacement owner invalidates its conclusions.
    return {
        key: value for key, value in state.items()
        if key.startswith("recovery_") or key in {"pid", "start_ts", "running", "last_reconcile", "last_reconcile_scope"}
    }


@dataclass(frozen=True)
class ReconcileScope:
    wallet: WalletRoute
    stamp: dict

    @property
    def network(self) -> str:
        return "testnet" if self.wallet.testnet else "mainnet"

    @classmethod
    def capture(cls, wallet: WalletRoute, state: dict, *, held: bool) -> ReconcileScope:
        scope = cls(wallet, _recovery_stamp(state))
        if state.get("recovery_status") == "checking":
            raise HTTPException(409, "Startup recovery is checking exchange positions. Wait and refresh Live Trades.")
        exposed = state.get("recovery_position_count") or state.get("recovery_open_order_count")
        expected = state.get("recovery_account_scope") or state.get("last_reconcile_scope")
        if (state.get("recovery_active") or held or exposed) and (
            state.get("recovery_network") not in (None, "", scope.network)
            or expected not in (None, "", wallet.scope)
        ):
            raise HTTPException(409, "Reconcile the original wallet and network shown in Live Trades first.")
        return scope

    def current_state(self, state: object) -> dict:
        if not isinstance(state, dict) or self.stamp != _recovery_stamp(state) or not self.wallet.is_current():
            raise HTTPException(
                409, "The account or recovery state changed. Review Live Trades and reconcile again.",
            )
        return dict(state)

    def adopted_count(self, result: object) -> int | None:
        if not isinstance(result, dict) or result.get("testnet") is not self.wallet.testnet:
            return None
        count = result.get("adopted_count", 0)
        rows = result.get("adopted_positions", [])
        if (
            type(count) is not int or not isinstance(rows, list) or count != len(rows)
            or not all(isinstance(row, dict) and row.get("trade_id") for row in rows)
        ):
            return None
        return count

    def verify(self, result: object) -> dict:
        """Do not coerce an empty, partial or wrong-network response into success."""
        if not isinstance(result, dict):
            raise HTTPException(502, _INCOMPLETE)
        issues = result.get("discrepancies")
        if (
            self.adopted_count(result) is None or result.get("error") or result.get("degraded")
            or result.get("unreachable_books") or not isinstance(issues, list)
            or not all(isinstance(issue, dict) for issue in issues)
            or result.get("synced") is not (not issues)
            or any(type(result.get(key)) is not int or result[key] < 0 for key in ("sqlite_open", "exchange_open"))
        ):
            raise HTTPException(502, _INCOMPLETE)
        return result
