from histogram import char_histogram


def test_counts_across_lines():
    assert char_histogram(["ab", "ba", "c"]) == {"a": 2, "b": 2, "c": 1}


def test_empty():
    assert char_histogram([]) == {}
    assert char_histogram(["", ""]) == {}
