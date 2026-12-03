def moving_average(values, k):
    """Average of every window of k consecutive values."""
    if k <= 0:
        raise ValueError("k must be positive")
    averages, window = [], 0
    for i, value in enumerate(values):
        window += value
        if i >= k:
            window -= values[i - k]
        if i >= k - 1:
            averages.append(window / k)
    return averages
