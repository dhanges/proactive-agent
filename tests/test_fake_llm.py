"""The fake LLM provider: deterministic per-agent fixtures, loud when one is missing."""
import ast
import json
import os

import pytest

import llm

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "llm", "canned")
PIPELINE_AGENTS = ["analyst", "architect", "testgen", "complexity", "prompt_router"]


def test_fake_provider_returns_the_agents_fixture_verbatim(monkeypatch):
    monkeypatch.setenv("MODEL_ANALYST", "fake:canned")
    with open(os.path.join(FIXTURES, "analyst.txt")) as f:
        expected = f.read()
    first = llm.complete("analyst", "any prompt")
    second = llm.complete("analyst", "a different prompt")
    assert first.text == expected
    assert second.text == expected
    assert (first.provider, first.model) == ("fake", "canned")


@pytest.mark.parametrize("agent", PIPELINE_AGENTS)
def test_every_pipeline_agent_has_a_parseable_canned_fixture(monkeypatch, agent):
    monkeypatch.setenv(f"MODEL_{agent.upper()}", "fake:canned")
    text = llm.strip_fences(llm.complete(agent, "prompt").text)
    if agent == "testgen":
        ast.parse(text)
    elif agent == "prompt_router":
        assert isinstance(json.loads(text), list)
    else:
        assert isinstance(json.loads(text), dict)


def test_architect_fixture_has_the_fields_the_architect_reads(monkeypatch):
    monkeypatch.setenv("MODEL_ARCHITECT", "fake:canned")
    data = json.loads(llm.complete("architect", "prompt").text)
    assert {"fixed_function", "complexity_after", "explanation",
            "improvement_summary"} <= data.keys()
    ast.parse(data["fixed_function"])


def test_missing_fixture_fails_loudly_naming_agent_and_path(monkeypatch):
    monkeypatch.setenv("MODEL_JUDGE", "fake:canned")  # no judge fixture exists
    with pytest.raises(llm.FakeFixtureMissing) as e:
        llm.complete("judge", "prompt")
    msg = str(e.value)
    assert "judge" in msg
    assert os.path.join("canned", "judge.txt") in msg


def test_unknown_fixture_set_fails_loudly(monkeypatch):
    monkeypatch.setenv("MODEL_ANALYST", "fake:no-such-set")
    with pytest.raises(llm.FakeFixtureMissing, match="no-such-set"):
        llm.complete("analyst", "prompt")


def test_fixture_dir_can_be_overridden(monkeypatch, tmp_path):
    (tmp_path / "mine").mkdir()
    (tmp_path / "mine" / "analyst.txt").write_text('{"issue_found": true}')
    monkeypatch.setenv("FAKE_LLM_DIR", str(tmp_path))
    monkeypatch.setenv("MODEL_ANALYST", "fake:mine")
    assert llm.complete("analyst", "prompt").text == '{"issue_found": true}'


def test_fake_calls_count_toward_the_token_budget(monkeypatch):
    monkeypatch.setenv("MODEL_ANALYST", "fake:canned")
    monkeypatch.setitem(llm._usage, "tokens", 0)
    result = llm.complete("analyst", "three word prompt")
    assert result.input_tokens == 3
    assert llm._usage["tokens"] == result.input_tokens + result.output_tokens


def test_real_providers_are_blocked_in_tests(monkeypatch):
    # conftest replaces the OpenAI/Anthropic adapters so a test that forgets
    # MODEL_<AGENT>=fake:... fails instead of spending tokens
    monkeypatch.delenv("MODEL_ANALYST", raising=False)
    with pytest.raises(RuntimeError, match="real LLM call"):
        llm.complete("analyst", "prompt")


# ── routed fixtures: <set>/<agent>/*.txt, picked by a "#match:" regex ─────

def _routed(tmp_path, files):
    folder = tmp_path / "routed" / "analyst"
    folder.mkdir(parents=True)
    for name, body in files.items():
        (folder / name).write_text(body)
    return tmp_path


def test_routed_fixture_is_picked_by_the_prompt(monkeypatch, tmp_path):
    root = _routed(tmp_path, {
        "a.txt": "#match: FILE: \\S*alpha\\.py\nalpha answer\n",
        "b.txt": "#match: FILE: \\S*beta\\.py\nbeta answer\n",
    })
    monkeypatch.setenv("FAKE_LLM_DIR", str(root))
    monkeypatch.setenv("MODEL_ANALYST", "fake:routed")
    assert llm.complete("analyst", "FILE: /x/beta.py\n...").text == "beta answer\n"
    assert llm.complete("analyst", "FILE: /x/alpha.py\n...").text == "alpha answer\n"


def test_routed_fixture_substitutes_named_groups(monkeypatch, tmp_path):
    root = _routed(tmp_path, {
        "a.txt": '#match: FILE: (?P<file>\\S+)\n{"affected_file": "${file}"}\n'})
    monkeypatch.setenv("FAKE_LLM_DIR", str(root))
    monkeypatch.setenv("MODEL_ANALYST", "fake:routed")
    text = llm.complete("analyst", "FILE: /tmp/run-1/alpha.py\n").text
    assert json.loads(text) == {"affected_file": "/tmp/run-1/alpha.py"}


def test_routed_fixture_with_no_matching_file_fails_loudly(monkeypatch, tmp_path):
    root = _routed(tmp_path, {"a.txt": "#match: alpha\nanswer\n"})
    monkeypatch.setenv("FAKE_LLM_DIR", str(root))
    monkeypatch.setenv("MODEL_ANALYST", "fake:routed")
    with pytest.raises(llm.FakeFixtureMissing, match="analyst"):
        llm.complete("analyst", "nothing relevant here")


def test_routed_fixture_without_a_match_header_fails_loudly(monkeypatch, tmp_path):
    root = _routed(tmp_path, {"a.txt": "answer with no header\n"})
    monkeypatch.setenv("FAKE_LLM_DIR", str(root))
    monkeypatch.setenv("MODEL_ANALYST", "fake:routed")
    with pytest.raises(llm.FakeFixtureMissing, match="#match"):
        llm.complete("analyst", "anything")
