"""
In-process rate limits (guardrail G1). Keyed by client identity — the
client IP for now, the Vault token subject once auth lands. Swap the
storage for Redis when running more than one API instance.
"""
import os
import time
import threading
from collections import defaultdict, deque

PROMPTS_PER_MINUTE = int(os.getenv("PROMPTS_PER_MINUTE", "5"))
PROMPTS_PER_DAY    = int(os.getenv("PROMPTS_PER_DAY", "50"))
MAX_PROMPT_CHARS   = int(os.getenv("MAX_PROMPT_CHARS", "2000"))
MAX_PROMPT_FILES   = int(os.getenv("MAX_PROMPT_FILES", "3"))


class RateLimited(Exception):
    def __init__(self, message: str, retry_after: int):
        super().__init__(message)
        self.retry_after = retry_after


class SlidingWindowLimiter:
    """Allow at most `limit` events per `window` seconds per key."""

    def __init__(self, limit: int, window: int):
        self.limit = limit
        self.window = window
        self._events = defaultdict(deque)
        self._lock = threading.Lock()

    def retry_after(self, key: str, now: float = None) -> int:
        """0 if allowed now, else seconds until the next slot frees up."""
        now = now or time.time()
        with self._lock:
            q = self._events[key]
            while q and q[0] <= now - self.window:
                q.popleft()
            if len(q) < self.limit:
                return 0
            return int(q[0] + self.window - now) + 1

    def record(self, key: str, now: float = None):
        with self._lock:
            self._events[key].append(now or time.time())


_prompt_minute = SlidingWindowLimiter(PROMPTS_PER_MINUTE, 60)
_prompt_day    = SlidingWindowLimiter(PROMPTS_PER_DAY, 86400)


def check_prompt(client_key: str, prompt: str):
    """Raise RateLimited/ValueError if this prompt must be rejected; else record it."""
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError(f"prompt exceeds {MAX_PROMPT_CHARS} characters")
    now = time.time()
    wait = max(_prompt_minute.retry_after(client_key, now),
               _prompt_day.retry_after(client_key, now))
    if wait:
        raise RateLimited("prompt rate limit exceeded", wait)
    _prompt_minute.record(client_key, now)
    _prompt_day.record(client_key, now)
