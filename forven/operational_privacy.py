"""Read-only projections for operator logs and task history.

Never apply these to configuration, editable workspace files, or task execution.
A redacted value must not be persisted in place of its original.
"""

from __future__ import annotations

import json
import re
from typing import Any

from forven.redact import REDACTED_MARKER, redact

# Distinct from tool-output scrubbing. A service URL, public wallet or request
# header may be legitimate input to a tool, but must not be republished by logs.
# Most rows consist of dates, labels and counts. Avoid a dozen substitutions
# for fields that cannot contain a URL, credential, assignment or wallet.
_POSSIBLE = re.compile(
    r"""(?i)=|[a-z"']\s*:|0x|(?:bearer|basic|bot)\s|sk-|xox|gh[ps]_|akia|eyj|\b[a-z0-9_-]{23,28}\."""
)
_ENDPOINT = re.compile(r"""(?i)\b(?:https?|wss?)://[^\s<>"']+""")
_WALLET = re.compile(r"(?i)\b0x[0-9a-f]{40,64}\b")
_AUTH = re.compile(r"(?i)\b(Bearer|Basic)\s+[^\s,;\"'<>]+")
_FIELD = (
    r"(?:(?:api|operator|private|secret)[_-]?key|(?:access|refresh|id|bot|api)[_-]?token"
    r"|api[_-]?secret|token|password|secret|authorization|credential|cookie|webhook(?:[_-]?url)?"
    r"|base[_-]?url|wallet[_-]?address)"
)
_PRIVATE = re.compile(r"(?:^|[_-])" + _FIELD + r"$", re.IGNORECASE)
_ASSIGNMENT = re.compile(
    r"""(?i)(\b(?:[\w-]{1,48}[_-])?""" + _FIELD
    + r"""["']?\s*[:=]\s*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;}\]]+)"""
)


def log_text(text: str) -> str:
    """Hide credentials and private endpoints, keeping nearby errors actionable."""
    if len(text) < 5 or not _POSSIBLE.search(text):
        return text
    text = _ENDPOINT.sub(REDACTED_MARKER, text)
    text = _WALLET.sub(REDACTED_MARKER, text)
    text = _AUTH.sub(r"\1 " + REDACTED_MARKER, text)
    if ":" in text or "=" in text:
        text = _ASSIGNMENT.sub(r"\1" + REDACTED_MARKER, text)
    return redact(text)[0]


def log_view(value: Any, *, _depth: int = 0) -> Any:
    """Scrub nested JSON and historical JSON-in-string columns without changing their type."""
    if _depth > 64:
        return REDACTED_MARKER
    if isinstance(value, dict):
        return {
            key: REDACTED_MARKER if field and _PRIVATE.search(str(key)) else log_view(field, _depth=_depth + 1)
            for key, field in value.items()
        }
    if isinstance(value, list):
        return [log_view(item, _depth=_depth + 1) for item in value]
    if isinstance(value, str):
        if value.lstrip().startswith(("{", "[")):
            try:
                parsed = json.loads(value)
            except (ValueError, RecursionError):
                pass
            else:
                safe = log_view(parsed, _depth=_depth + 1)
                return value if safe == parsed else json.dumps(safe, separators=(",", ":"))
        return log_text(value)
    return value
