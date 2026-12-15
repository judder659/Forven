"""Check the sample boundaries of the installed engine comparison."""
import pytest

from scripts.verify_release_parity import windows


@pytest.mark.parametrize("length", [400, 401, 799, 800, 801, 3170, 75960])
def test_every_row_is_covered_without_short_or_duplicate_windows(length: int) -> None:
    starts = windows(length)
    assert starts[0] == 0 and starts[-1] + 400 == length
    assert starts == sorted(set(starts))
    assert len(starts) == (length + 399) // 400
    assert all(0 < b - a <= 400 for a, b in zip(starts, starts[1:]))
    assert all(b - a == 400 for a, b in zip(starts, starts[1:-1]))


@pytest.mark.parametrize("length,size", [(399, 400), (200, 0), (0, -1)])
def test_refuse_invalid_input(length: int, size: int) -> None:
    with pytest.raises(ValueError):
        windows(length, size)
