"""Show the local CLI's execution policy separately from exchange exposure."""

from __future__ import annotations

import os

import click
from fastapi import HTTPException

from forven import config, db
from forven.price_snapshot import finite_number


def read_mode() -> str:
    from forven.control_plane.venue_settings import effective_mode

    try:
        return effective_mode(config.get_execution_mode)
    except HTTPException as exc:
        raise click.ClickException(str(exc.detail)) from None


def select_paper() -> None:
    from forven.control_plane.venue_settings import check_mode_override, require_clear_route

    try:
        check_mode_override("paper", beta=config.is_beta_build())
        if read_mode() != "paper":
            db.ensure_db_initialized()
            with db.kv_write_scope() as conn:
                # This switch may also change the default exchange network.
                require_clear_route(conn)
                config.set_execution_mode("paper")
        else:
            config.set_execution_mode("paper")
    except HTTPException as exc:
        raise click.ClickException(str(exc.detail)) from None
    except (ValueError, OSError, RuntimeError) as exc:
        raise click.ClickException("Cannot save Paper mode. Check profile permissions and Settings.") from exc
    if read_mode() != "paper":
        raise click.ClickException("Paper mode could not be verified. Check Settings before trading.")


def show_mode() -> bool | None:
    from forven.exchange import hyperliquid as hl

    mode = read_mode()
    click.echo(f"CLI execution mode: {mode.upper()}")
    click.echo("Paper trades use local simulation. This setting does not disarm live strategies or bots.")
    try:
        credentials = hl._get_creds()
        testnet = hl._resolve_testnet_flag(mode == "paper", credentials)
    except FileNotFoundError:
        click.echo("No wallet verified. Check the network and Hyperliquid credentials in Settings.")
        return None
    except Exception as exc:
        raise click.ClickException("Check the exchange network in Settings and refresh Live Trades.") from exc
    if testnet:
        click.echo("Hyperliquid network: TESTNET (test funds)")
    else:
        click.secho("Hyperliquid network: MAINNET (real funds)", fg="red", bold=True)
    if hl._is_truthy(os.getenv("FORVEN_ALLOW_MAINNET")):
        click.secho("Mainnet flag is set in this CLI environment. Check Risk and Live Trades.", fg="red")
    elif not testnet:
        click.echo("Mainnet entries are disabled in this CLI. Existing positions can still be open.")
    return testnet


def _usd(value: object) -> str:
    number = finite_number(value)
    if number is None:
        raise ValueError("Missing exchange balance")
    return f"${number:,.2f}"


def show_execution_status() -> None:
    from forven.api_domains.live_fleet import count_live_armed
    from forven.api_domains.trading import _extract_all_book_exchange_positions, _WalletSnapshot
    from forven.exchange import hyperliquid as hl

    db.ensure_db_initialized()
    testnet = show_mode()
    counts = count_live_armed()
    click.echo(f"Live-stage strategies: {counts['strategies']}   Live bots: {counts['bots']}")
    state = db.kv_get("daemon_state", {})
    if not isinstance(state, dict) or state.get("recovery_active") or state.get("recovery_requires_operator"):
        click.secho("Recovery requires verification. Check Live Trades before submitting new orders.", fg="yellow")
    if testnet is None:
        return
    try:
        wallet = _WalletSnapshot.capture()
        if not wallet.scope:
            click.echo("No wallet verified. Check Hyperliquid in Settings to view exchange positions.")
            return
        if wallet.testnet is not testnet:
            raise ValueError("Network changed")
        acct = hl.get_account_value(testnet=testnet, require_connection=True)
        if acct.get("source") != "exchange" or acct.get("stale") or acct.get("cached") or acct.get("error"):
            raise ValueError("Published balance is not a current exchange snapshot")
        equity = _usd(acct["accountValue"])
        margin = _usd(acct["totalMarginUsed"])
        available = _usd(acct["withdrawable"])
        positions = _extract_all_book_exchange_positions(testnet=testnet)
        if not wallet.is_current():
            raise ValueError("Wallet changed")
    except Exception as exc:
        raise click.ClickException(
            "Wallet or position verification failed. Check Settings and refresh Live Trades."
        ) from exc

    click.echo(f"Primary wallet    Equity {equity}    Margin used {margin}    Withdrawable {available}")
    if not positions:
        click.echo("No open positions reported by the selected exchange wallets.")
        return
    from rich.console import Console
    from rich.table import Table
    from rich.text import Text

    table = Table(title="Verified exchange positions")
    for label in ("Wallet", "Asset", "Direction", "Size", "Entry", "Unrealized P&L"):
        table.add_column(label)
    for pos in positions:
        table.add_row(
            Text(pos["book"]), Text(pos["asset"]), pos["direction"].upper(), f"{pos['size']:.8g}",
            _usd(pos["entry_price"]) if pos["entry_price"] is not None else "—",
            _usd(pos["pnl_usd"]) if pos["pnl_usd"] is not None else "—",
        )
    Console().print(table)


def reconcile_positions() -> None:
    from forven.api_domains.trading import manual_reconciliation
    from forven.exchange.risk import reconcile_all_books

    try:
        with manual_reconciliation() as scope:
            click.echo(f"Reconciling Hyperliquid {scope.network.upper()} positions.")
            scope.current_state(db.kv_get("daemon_state", {}))
            result = scope.verify(reconcile_all_books(testnet=scope.wallet.testnet))
            state = scope.current_state(db.kv_get("daemon_state", {}))
    except HTTPException as exc:
        raise click.ClickException(str(exc.detail)) from None
    except Exception as exc:
        raise click.ClickException(
            "Position reconciliation failed. Check Diagnostics and review orders in Live Trades."
        ) from exc

    click.echo(f"SQLite open trades: {result['sqlite_open']}    Exchange positions: {result['exchange_open']}")
    if result["discrepancies"]:
        raise click.ClickException(
            f"Found {len(result['discrepancies'])} discrepancies. Review the affected wallets in Live Trades."
        )
    click.echo("Positions are in sync.")
    if state.get("recovery_active") or state.get("recovery_requires_operator"):
        click.echo("The recovery hold remains in effect. Review Live Trades and run recovery in the dashboard.")
