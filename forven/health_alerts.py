"""Read process-local alerts without importing the polling and recovery services."""

from typing import Any, Protocol


class AlertSource(Protocol):
    def recent_alerts(self, limit: int) -> list[dict[str, Any]]: ...


# The API lifespan owns this monitor. Workers have no poller or alerts.
active_monitor: AlertSource | None = None


def recent_alerts(limit: int) -> list[dict[str, Any]]:
    monitor = active_monitor
    return monitor.recent_alerts(limit) if monitor is not None else []
