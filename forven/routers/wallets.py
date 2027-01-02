"""Named-wallet / Hyperliquid sub-account management API."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from forven.api_domains.wallets import reviewed_wallet_action, wallet_snapshot
from forven.api_security import require_operator_access
from forven.exchange import subaccounts

router = APIRouter(tags=["wallets"], dependencies=[Depends(require_operator_access)])


class WalletReview(BaseModel):
    expected_wallet_scope: str | None = None


class WalletRegisterRequest(WalletReview):
    label: str
    address: str


class SubaccountCreateRequest(WalletReview):
    name: str


class WalletTransferRequest(WalletReview):
    amount_usd: float = Field(gt=0)
    direction: str = "deposit"  # "deposit" (master → sub) | "withdraw" (sub → master)


class ClassTransferRequest(WalletReview):
    wallet: str | None = None  # None/"master" = master wallet; else a named-wallet label
    amount_usd: float = Field(gt=0)
    to_perp: bool = True  # True: spot → perp; False: perp → spot


@router.get("/api/wallets")
def list_wallets(light: bool = False) -> dict:
    return wallet_snapshot(light=light)


@router.post("/api/wallets/register")
def register_wallet(body: WalletRegisterRequest) -> dict:
    with reviewed_wallet_action(body.expected_wallet_scope, registry_change=True):
        return subaccounts.register_wallet(body.label, body.address)


@router.post("/api/wallets/subaccounts")
def create_subaccount(body: SubaccountCreateRequest) -> dict:
    with reviewed_wallet_action(body.expected_wallet_scope, signed=True, registry_change=True):
        return subaccounts.create_subaccount(body.name)


@router.post("/api/wallets/{label}/transfer")
def transfer_wallet(label: str, body: WalletTransferRequest) -> dict:
    direction = str(body.direction or "").strip().lower()
    if direction not in ("deposit", "withdraw"):
        raise HTTPException(status_code=400, detail="direction must be 'deposit' or 'withdraw'")
    with reviewed_wallet_action(body.expected_wallet_scope, signed=True):
        return subaccounts.transfer(label, body.amount_usd, deposit=direction == "deposit")


@router.post("/api/wallets/class-transfer")
def class_transfer(body: ClassTransferRequest) -> dict:
    with reviewed_wallet_action(body.expected_wallet_scope, signed=True):
        return subaccounts.class_transfer(body.wallet, body.amount_usd, to_perp=body.to_perp)


@router.delete("/api/wallets/{label}")
def remove_wallet(label: str, expected_wallet_scope: str | None = None) -> dict:
    with reviewed_wallet_action(expected_wallet_scope, registry_change=True):
        return subaccounts.remove_wallet(label)
