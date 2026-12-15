"""The union of all CI runners must be the original collection, once."""

from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from tests.ci_shards import pytest_collection_modifyitems


def test_shards_partition_whole_files_and_keep_collection_order() -> None:
    workflow = Path(__file__).parents[1] / ".github/workflows/windows-full.yml"
    job = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]["backend-windows"]
    shards = job["strategy"]["matrix"]["shard"]
    assert sorted(shards) == list(range(1, len(shards) + 1))
    items = [
        Mock(nodeid=f"tests/sub/test_{file}.py::TestGroup::test_case[{param}]")
        for file in range(20)
        for param in ("a", "b::c")
    ]
    owners: dict[str, int] = {}
    for index in shards:
        config = Mock()
        config.getoption.return_value = f"{index}/{len(shards)}"
        selected = items.copy()
        pytest_collection_modifyitems(config, selected)
        assert selected == [item for item in items if item in selected]
        assert selected
        config.hook.pytest_deselected.assert_called_once_with(items=[item for item in items if item not in selected])
        for item in selected:
            assert item.nodeid not in owners
            owners[item.nodeid] = index

    assert owners.keys() == {item.nodeid for item in items}
    for first, second in zip(items[::2], items[1::2], strict=True):
        assert owners[first.nodeid] == owners[second.nodeid]


@pytest.mark.parametrize("value", ["0/4", "1/0", "5/4", "1", "1/2/3", "x/2"])
def test_invalid_shard_fails_instead_of_silently_skipping_tests(value: str) -> None:
    config = Mock()
    config.getoption.return_value = value
    with pytest.raises(pytest.UsageError, match="--ci-shard"):
        pytest_collection_modifyitems(config, [])
