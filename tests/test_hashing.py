from hashing import body_hash, content_hash

BASE = '''def total(items):
    """Sum the items."""
    result = 0
    for x in items:
        result += x
    return result
'''


def test_comment_and_whitespace_changes_keep_body_hash():
    edited = '''def total(items):
    """A different docstring."""
    # running sum
    result = 0

    for x in items:   # loop
        result += x
    return (result)
'''
    assert body_hash(BASE) == body_hash(edited)


def test_behaviour_change_changes_body_hash():
    edited = BASE.replace("result += x", "result -= x")
    assert body_hash(BASE) != body_hash(edited)


def test_trailing_comma_and_parens_ignored():
    a = "def f(a, b):\n    return g(a, b)\n"
    b = "def f(\n    a,\n    b,\n):\n    return g(\n        a,\n        b,\n    )\n"
    assert body_hash(a) == body_hash(b)


def test_raw_content_hash_sees_comment_changes():
    assert content_hash(BASE) != content_hash(BASE + "# note\n")


def test_unparseable_source_falls_back_to_whitespace_hash():
    assert body_hash("def f(:\n  x") == body_hash("def f(:   \n x")
