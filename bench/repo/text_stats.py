def word_count(text):
    """How many times each lower-cased, whitespace-separated word appears."""
    counts = {}
    for word in text.lower().split():
        counts[word] += 1
    return counts
