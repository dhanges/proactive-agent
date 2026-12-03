import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("OPENAI_API_KEY", "test-key")


@pytest.fixture(autouse=True)
def _no_real_llm_calls(monkeypatch):
    """
    Tests never reach a real model. A test that needs LLM output sets
    MODEL_<AGENT>=fake:canned (or monkeypatches complete); anything that
    falls through to OpenAI or Anthropic fails here instead of spending tokens.
    """
    import llm

    def refuse(model, *args, **kwargs):
        raise RuntimeError(f"real LLM call in tests (model {model!r}); "
                           f"set MODEL_<AGENT>=fake:canned")

    for provider in ("openai", "anthropic"):
        monkeypatch.setitem(llm._ADAPTERS, provider, refuse)
