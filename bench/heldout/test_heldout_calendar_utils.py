from calendar_utils import is_leap_year


def test_divisible_by_400_is_leap():
    assert is_leap_year(2000) is True
    assert is_leap_year(2400) is True


def test_century_is_not_leap():
    assert is_leap_year(1900) is False
    assert is_leap_year(2100) is False


def test_ordinary_years():
    assert is_leap_year(2024) is True
    assert is_leap_year(2023) is False
