"""Opt-in pytest plugin for file-level CI sharding across independent runners."""

from zlib import crc32

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--ci-shard", required=True, metavar="INDEX/TOTAL", help="One-based file shard")


def _shard_for(nodeid: str, total: int) -> int:
    # Pytest node IDs use repo-relative POSIX paths. Unlike hash(), CRC32 is
    # stable across processes. Adding a file or collecting different parameters
    # on one runner cannot move an unrelated file to another runner.
    path = nodeid.partition("::")[0]
    return 1 + crc32(path.encode("utf-8")) % total


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    try:
        index, total = map(int, config.getoption("--ci-shard").split("/"))
        if not 1 <= index <= total:
            raise ValueError
    except ValueError as exc:
        raise pytest.UsageError("--ci-shard must be INDEX/TOTAL with 1 <= INDEX <= TOTAL") from exc

    selected, deselected = [], []
    for item in items:
        if _shard_for(item.nodeid, total) == index:
            selected.append(item)
        else:
            deselected.append(item)
    items[:] = selected
    config.hook.pytest_deselected(items=deselected)
