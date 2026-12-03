"""
Provider-agnostic LLM entry point. Every agent calls complete(agent, prompt)
instead of a vendor SDK, so models can be swapped per agent (models.yaml or
MODEL_<AGENT> env vars), benchmarked, and traced with TTFT / total latency.
"""
import os
import re
import time
import threading
from dataclasses import dataclass
from datetime import date

import yaml
from dotenv import load_dotenv

load_dotenv()

_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models.yaml")
_DEFAULT = {"provider": "openai", "model": "gpt-4o"}


@dataclass
class LLMResult:
    text: str
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    ttft_ms: float = None    # time to first streamed delta
    total_ms: float = None
    stop_reason: str = None


class LLMError(RuntimeError):
    """An LLM call could not be made; the pipeline fails the run cleanly."""


class BudgetExceeded(LLMError):
    pass


class ProviderError(LLMError):
    """The provider call failed: auth, rate limit, network, bad request, ..."""



def _load_config():
    try:
        with open(_CONFIG_PATH) as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        return {}


def model_for(agent: str) -> dict:
    """models.yaml entry for an agent; MODEL_<AGENT>=provider:model overrides."""
    override = os.getenv(f"MODEL_{agent.upper()}")
    if override and ":" in override:
        provider, model = override.split(":", 1)
        return {"provider": provider, "model": model}
    cfg = _load_config()
    return {**_DEFAULT, **cfg.get("default", {}), **cfg.get("agents", {}).get(agent, {})}


# ── daily token budget (guardrail G1) ────────────────────────────────────
_usage_lock = threading.Lock()
_usage = {"day": date.today(), "tokens": 0}
DAILY_TOKEN_BUDGET = int(os.getenv("LLM_DAILY_TOKEN_BUDGET", "0"))  # 0 = unlimited


def _check_budget():
    with _usage_lock:
        if _usage["day"] != date.today():
            _usage.update(day=date.today(), tokens=0)
        if DAILY_TOKEN_BUDGET and _usage["tokens"] >= DAILY_TOKEN_BUDGET:
            raise BudgetExceeded(
                f"daily LLM token budget of {DAILY_TOKEN_BUDGET} reached")


def _record_usage(result: LLMResult):
    with _usage_lock:
        _usage["tokens"] += result.input_tokens + result.output_tokens


def usage_today() -> dict:
    with _usage_lock:
        return {"tokens": _usage["tokens"], "budget": DAILY_TOKEN_BUDGET}


# ── adapters ─────────────────────────────────────────────────────────────
_clients = {}


def _openai_complete(model, prompt, max_tokens, temperature, opts):
    from openai import OpenAI
    client = _clients.setdefault("openai", OpenAI())
    start = time.perf_counter()
    ttft, parts, usage, finish = None, [], None, None
    stream = client.chat.completions.create(
        model=model,
        max_tokens=max_tokens,
        temperature=temperature,
        messages=[{"role": "user", "content": prompt}],
        stream=True,
        stream_options={"include_usage": True},
    )
    for chunk in stream:
        if chunk.usage:
            usage = chunk.usage
        if not chunk.choices:
            continue
        delta = chunk.choices[0].delta.content
        if delta:
            if ttft is None:
                ttft = (time.perf_counter() - start) * 1000
            parts.append(delta)
        finish = chunk.choices[0].finish_reason or finish
    return LLMResult(
        text="".join(parts), provider="openai", model=model,
        input_tokens=usage.prompt_tokens if usage else 0,
        output_tokens=usage.completion_tokens if usage else 0,
        ttft_ms=ttft, total_ms=(time.perf_counter() - start) * 1000,
        stop_reason=finish,
    )


def _anthropic_complete(model, prompt, max_tokens, temperature, opts):
    # current Claude models reject sampling params, so temperature is not sent;
    # depth is controlled with effort instead
    import anthropic
    client = _clients.setdefault("anthropic", anthropic.Anthropic())
    start = time.perf_counter()
    ttft = None
    with client.beta.messages.stream(
        model=model,
        max_tokens=max(max_tokens, opts.get("min_max_tokens", 16000)),
        output_config={"effort": opts.get("effort", "medium")},
        # on a safety refusal the API re-runs the request on a fallback model
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        messages=[{"role": "user", "content": prompt}],
    ) as stream:
        for event in stream:
            if ttft is None and event.type == "content_block_delta":
                ttft = (time.perf_counter() - start) * 1000
        message = stream.get_final_message()
    text = "".join(b.text for b in message.content if b.type == "text")
    return LLMResult(
        text=text, provider="anthropic", model=message.model,
        input_tokens=message.usage.input_tokens,
        output_tokens=message.usage.output_tokens,
        ttft_ms=ttft, total_ms=(time.perf_counter() - start) * 1000,
        stop_reason=message.stop_reason,
    )


class FakeFixtureMissing(LookupError):
    """The fake provider has no fixture for this agent; never silently improvise."""


# fake:<set> reads <FAKE_LLM_DIR>/<set>/<agent>.txt
_FAKE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tests", "fixtures", "llm")


def _routed_fixture(folder, agent, model, prompt):
    """
    <set>/<agent>/*.txt: each file starts with "#match: <regex>"; the first file
    (by name) whose regex matches the prompt wins, and ${name} in its body is
    replaced by the regex's named groups. Lets one fixture set answer
    differently per file or function, e.g. for the bench.
    """
    from string import Template
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name)
        if not name.endswith(".txt") or not os.path.isfile(path):
            continue
        with open(path) as f:
            header, _, body = f.read().partition("\n")
        if not header.startswith("#match:"):
            raise FakeFixtureMissing(
                f"fake LLM provider: {path} has no '#match: <regex>' first line")
        m = re.search(header[len("#match:"):].strip(), prompt)
        if m:
            return Template(body).safe_substitute(m.groupdict())
    raise FakeFixtureMissing(
        f"fake LLM provider: no fixture in {folder} matches this {agent} prompt "
        f"(set '{model}')")


def _fake_complete(model, prompt, max_tokens, temperature, opts):
    """
    Deterministic offline provider for tests and CI: MODEL_<AGENT>=fake:<set>
    returns <set>/<agent>.txt verbatim whatever the prompt, or, if <set>/<agent>/
    is a folder, the fixture in it whose #match regex fits the prompt.
    """
    agent = opts.get("_agent", "unknown")
    base = os.path.join(os.getenv("FAKE_LLM_DIR", _FAKE_DIR), model)
    path = os.path.join(base, f"{agent}.txt")
    folder = os.path.join(base, agent)
    if os.path.isfile(path):
        with open(path) as f:
            text = f.read()
        if text.startswith("#raise:"):  # simulate a provider failure in tests
            raise RuntimeError(text[len("#raise:"):].strip())
    elif os.path.isdir(folder):
        text = _routed_fixture(folder, agent, model, prompt)
    else:
        raise FakeFixtureMissing(
            f"fake LLM provider: no fixture for agent '{agent}' in set '{model}' "
            f"(expected {path})")
    return LLMResult(
        text=text, provider="fake", model=model,
        input_tokens=len(prompt.split()), output_tokens=len(text.split()),
        ttft_ms=0.0, total_ms=0.0, stop_reason="end_turn",
    )


_ADAPTERS = {"openai": _openai_complete, "anthropic": _anthropic_complete,
             "fake": _fake_complete}


def complete(agent: str, prompt: str, max_tokens: int = 2000,
             temperature: float = 0.1, **opts) -> LLMResult:
    """Run one prompt through the model configured for `agent`."""
    _check_budget()
    cfg = model_for(agent)
    adapter = _ADAPTERS.get(cfg["provider"])
    if not adapter:
        raise ValueError(f"unknown LLM provider '{cfg['provider']}' for {agent}")
    try:
        result = adapter(cfg["model"], prompt, max_tokens, temperature,
                         {**cfg.get("options", {}), **opts, "_agent": agent})
    except FakeFixtureMissing:
        raise  # a broken test setup, not an outage
    except Exception as e:
        raise ProviderError(
            f"{cfg['provider']}/{cfg['model']}: {type(e).__name__}: {e}") from e
    _record_usage(result)
    import timings
    timings.record_llm(result)  # attributed to the pipeline stage running now, if any
    print(f"  [LLM] {agent}: {result.provider}/{result.model} "
          f"ttft={result.ttft_ms and round(result.ttft_ms)}ms "
          f"total={round(result.total_ms)}ms "
          f"tokens={result.input_tokens}+{result.output_tokens}")
    return result


def strip_fences(text: str) -> str:
    """Remove markdown code fences models sometimes wrap JSON/code in."""
    return re.sub(r"```[a-zA-Z]*", "", text).strip()
