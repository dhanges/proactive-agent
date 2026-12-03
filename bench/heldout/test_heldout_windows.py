import pytest

from windows import moving_average


def test_windows():
    assert moving_average([1, 2, 3, 4, 5], 2) == [1.5, 2.5, 3.5, 4.5]


def test_window_of_one():
    assert moving_average([4, 8], 1) == [4.0, 8.0]


def test_window_longer_than_input():
    assert moving_average([1, 2], 3) == []


def test_rejects_non_positive_k():
    with pytest.raises(ValueError):
        moving_average([1], 0)
