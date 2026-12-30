"""Parse persisted signal metadata without importing trade mutation services."""

import json


def parse_trade_signal_data(value: object) -> dict:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value) if value else {}
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def protection_ids(trade: dict) -> list[str]:
    """Only the stop, target and restored protections recorded for this lot."""
    data = parse_trade_signal_data(trade.get("signal_data"))
    recovered = data.get("recovery_open_order_ids")
    candidates = [
        data.get("exchange_stop_order_id"),
        data.get("exchange_take_profit_order_id"),
        *(recovered if isinstance(recovered, (list, tuple)) else []),
    ]
    return [str(value) for value in candidates if type(value) in (int, str) and value]
