from dedupe import find_duplicates


def test_order_of_first_appearance():
    assert find_duplicates([3, 1, 3, 2, 1, 3]) == [3, 1]


def test_order_is_first_appearance_not_second():
    assert find_duplicates([1, 2, 2, 1]) == [1, 2]


def test_no_duplicates():
    assert find_duplicates([1, 2, 3]) == []


def test_empty():
    assert find_duplicates([]) == []


def test_strings():
    assert find_duplicates(["b", "a", "b", "a", "c"]) == ["b", "a"]
