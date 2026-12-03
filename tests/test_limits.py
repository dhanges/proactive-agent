import pytest
import limits
from limits import SlidingWindowLimiter, RateLimited


def test_sliding_window():
    lim = SlidingWindowLimiter(limit=2, window=60)
    lim.record("a", now=100)
    lim.record("a", now=110)
    assert lim.retry_after("a", now=120) == 41
    assert lim.retry_after("b", now=120) == 0
    assert lim.retry_after("a", now=161) == 0


def test_prompt_limit_per_minute(monkeypatch):
    monkeypatch.setattr(limits, "_prompt_minute", SlidingWindowLimiter(5, 60))
    monkeypatch.setattr(limits, "_prompt_day", SlidingWindowLimiter(50, 86400))
    for _ in range(5):
        limits.check_prompt("1.2.3.4", "optimise find_duplicates")
    with pytest.raises(RateLimited) as e:
        limits.check_prompt("1.2.3.4", "again")
    assert e.value.retry_after > 0
    limits.check_prompt("5.6.7.8", "another user is unaffected")


def test_prompt_too_long():
    with pytest.raises(ValueError):
        limits.check_prompt("x", "a" * (limits.MAX_PROMPT_CHARS + 1))
