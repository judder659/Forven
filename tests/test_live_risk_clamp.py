"""LIVE-CLAMP-1: the per-trade risk backstop in scanner._execute_direct.

Kernel mirror-parity sizing deliberately skips the risk-budget caps
(enforce_risk_caps=False), so before this clamp NOTHING bounded a single live
order's loss-at-stop as a fraction of real equity — only the GO-LIVE notional
ceiling and the aggregate portfolio budget. These tests pin the final backstop:
every real-capital open must satisfy loss-at-stop <= max_risk_per_trade x real
equity, and the check fails closed when the cap or equity can't be resolved.
"""

import pytest


def _call_open(monkeypatch, *, size, price=100.0, stop=98.0, cap=0.02,
               equity=1000.0, testnet=False):
    import forven.scanner as scanner

    # This isolated clamp fixture has no trade. Registration is exercised by
    # the real SQLite order-bound and bot-open integrity suites.
    monkeypatch.setattr("forven.exchange.risk.recheck_entry", lambda bound, key: None)
    monkeypatch.setattr("forven.exchange.hyperliquid._configured_main_wallet", lambda: "fake-wallet")
    monkeypatch.setattr("forven.exchange.hyperliquid._get_sz_decimals", lambda url: {"BTC": 5, "ETH": 4})
    monkeypatch.setattr("forven.sim.clock.is_sim_active", lambda: False)
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: testnet)
    monkeypatch.setattr(scanner, "_resolve_trade_vault_address", lambda tid, strict=True: None)
    # The cap is resolved by forven.exchange.risk.resolve_live_per_trade_risk_cap,
    # which reads get_risk_status from ITS OWN module globals. Patching the
    # scanner's re-imported name (as this helper used to) is INERT — the suite's
    # control surface silently stopped influencing the bound, and
    # test_missing_cap_defaults_conservatively would have reported a false green
    # off the environment's real max_risk_per_trade. Patch the live seam.
    monkeypatch.setattr(
        "forven.exchange.risk.get_risk_status",
        lambda: {"limits": {"max_risk_per_trade": cap}},
    )
    monkeypatch.setattr(scanner, "_get_real_account_equity", lambda: equity)
    monkeypatch.setattr("forven.exchange.risk.is_trading_allowed", lambda: (True, "ok"))

    # Sentinel: reaching the leverage-set call means every pre-exchange guard
    # (including the clamp) passed.
    def _reached_exchange(*args, **kwargs):
        raise RuntimeError("REACHED_EXCHANGE")

    monkeypatch.setattr("forven.exchange.hyperliquid.set_leverage", _reached_exchange)

    return scanner._execute_direct(
        "open", "T-CLAMP-1", "S-CLAMP-1", "BTC", "long", size, price,
        stop_loss=stop, take_profit=None, leverage=1.0,
    )


class TestLiveRiskClampBackstop:
    def test_oversized_open_is_refused(self, forven_db, monkeypatch):
        # price 100, stop 98 -> $2/unit at stop; 15 units = $30 loss-at-stop
        # vs cap $20 (2% of $1000): must refuse before touching the exchange.
        with pytest.raises(RuntimeError) as err:
            _call_open(monkeypatch, size=15.0)
        assert "loss-at-stop" in str(err.value)
        assert "REACHED_EXCHANGE" not in str(err.value)

    def test_within_cap_open_passes_the_clamp(self, forven_db, monkeypatch):
        # 5 units = $10 loss-at-stop vs cap $20: the clamp passes and the call
        # proceeds to the exchange (sentinel).
        with pytest.raises(RuntimeError) as err:
            _call_open(monkeypatch, size=5.0)
        assert "REACHED_EXCHANGE" in str(err.value)

    def test_unresolvable_equity_fails_closed(self, forven_db, monkeypatch):
        with pytest.raises(RuntimeError) as err:
            _call_open(monkeypatch, size=1.0, equity=None)
        assert "fail closed" in str(err.value)

    def test_missing_cap_defaults_conservatively(self, forven_db, monkeypatch):
        # Limits without max_risk_per_trade fall back to the 2% default cap
        # (the pre-existing guard skipped the check entirely): 15 units = $30
        # loss-at-stop vs $20 default budget -> refused; 5 units passes.
        with pytest.raises(RuntimeError) as err:
            _call_open(monkeypatch, size=15.0, cap=None)
        assert "loss-at-stop" in str(err.value)
        with pytest.raises(RuntimeError) as err:
            _call_open(monkeypatch, size=5.0, cap=None)
        assert "REACHED_EXCHANGE" in str(err.value)

    def test_the_configured_cap_actually_drives_the_clamp(self, forven_db, monkeypatch):
        """Proves the seam is LIVE, not just that the default happens to match.

        The same 15-unit order that is refused at a 2% cap must pass the clamp
        at a deliberately loose 0.9 cap. The account portfolio budget's own hard
        per-trade cap (2% of equity by default) is the next bound down and would
        otherwise refuse it for a different reason, so it is stubbed out here —
        the clamp is the only thing under test.
        """
        monkeypatch.setattr(
            "forven.scanner.check_live_portfolio_budget", lambda *a, **k: (True, "budget ok")
        )
        with pytest.raises(RuntimeError) as err:
            _call_open(monkeypatch, size=15.0, cap=0.9)
        assert "REACHED_EXCHANGE" in str(err.value)

    def test_testnet_orders_are_exempt(self, forven_db, monkeypatch):
        # No real capital at risk on testnet — oversized opens still reach the
        # exchange (the testnet harness sizes its own probes).
        with pytest.raises(RuntimeError) as err:
            _call_open(monkeypatch, size=15.0, testnet=True)
        assert "REACHED_EXCHANGE" in str(err.value)
