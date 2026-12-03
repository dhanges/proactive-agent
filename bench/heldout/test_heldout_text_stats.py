from text_stats import word_count


def test_counts_repeated_words():
    assert word_count("the cat and the hat") == {"the": 2, "cat": 1, "and": 1, "hat": 1}


def test_case_insensitive():
    assert word_count("Go go GO") == {"go": 3}


def test_empty_text():
    assert word_count("") == {}
