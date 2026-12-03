from pairs import has_pair_with_sum


def test_pair_exists():
    assert has_pair_with_sum([8, 3, 5, 1], 9) is True


def test_no_pair():
    assert has_pair_with_sum([1, 2, 4], 8) is False


def test_same_position_not_used_twice():
    assert has_pair_with_sum([4, 1], 8) is False
    assert has_pair_with_sum([4, 4], 8) is True


def test_empty_and_single():
    assert has_pair_with_sum([], 0) is False
    assert has_pair_with_sum([5], 5) is False
