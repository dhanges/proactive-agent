from stats_median import median


def test_odd_length():
    assert median([5, 1, 3]) == 3


def test_even_length_averages_the_middle_pair():
    assert median([4, 1, 3, 2]) == 2.5


def test_single_value():
    assert median([7]) == 7


def test_input_not_mutated():
    values = [3, 1, 2]
    median(values)
    assert values == [3, 1, 2]
