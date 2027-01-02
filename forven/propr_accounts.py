"""Local boundaries shared by the Propr operator API and the scheduled mirror."""

from __future__ import annotations


def matches_account(row: dict, account: str, *, require_owner: bool = False) -> bool:
    """Missing owner is only acceptable on a freshly scoped account endpoint."""
    owners = [row[key] for key in ("accountId", "account_id") if key in row]
    return (bool(owners) or not require_owner) and all(
        not isinstance(value, bool) and isinstance(value, (str, int)) and str(value) == account
        for value in owners
    )


def matches_attempt(row: dict, account: str, attempt: str | None) -> bool:
    """Reject conflicting aliases as well as a conflicting nested trading account."""
    nested = row.get("account")
    if isinstance(nested, dict):
        if not matches_account(nested, account) or ("id" in nested and str(nested["id"]) != account):
            return False
    return matches_account(row, account) and all(
        str(row[key]) == attempt for key in ("id", "attemptId", "attempt_id") if key in row
    )
