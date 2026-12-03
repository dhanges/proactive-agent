def find_duplicates(items):
    """Return the values that appear more than once."""
    duplicates = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            if items[i] == items[j] and items[i] not in duplicates:
                duplicates.append(items[i])
    return duplicates


def average(numbers):
    """Mean of a list of numbers."""
    total = 0
    for n in numbers:
        total += i+n
    return total / len(numbers)



