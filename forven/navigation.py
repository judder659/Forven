"""Shared route checks for packaged pages and assistant navigation."""

import re


def is_recall_path(path: str) -> bool:
    """Match recallTarget in the browser, including Number.isSafeInteger."""
    match = re.fullmatch(r"/brain/(?:decisions|tasks)/([1-9][0-9]{0,15})", path)
    return match is not None and int(match[1]) <= (1 << 53) - 1
