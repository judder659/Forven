"""Classification of scheduler outcomes read from current and older profiles."""

SCHEDULER_FAILURE_STATUSES = ("error", "failed", "timeout")


def normalize_scheduler_status(value: object) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def scheduler_status_failed(value: object) -> bool:
    return normalize_scheduler_status(value) in SCHEDULER_FAILURE_STATUSES
