def char_histogram(lines):
    """Count of every character across all lines."""
    counts = {}
    for line in lines:
        for ch in line:
            counts[ch] = counts.get(ch, 0) + 1
    return counts
