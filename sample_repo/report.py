from utils import find_duplicates, average


def summarize(orders):
    """Build a short summary of a list of order amounts."""
    return {
        "count": len(orders),
        "mean": average(orders),
        "repeated_amounts": find_duplicates(orders),
    }
def build(a, b):
    return a+b
