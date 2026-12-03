import llm
from complexity_analyzer import normalize_complexity, COMPLEXITY_SCORE
from parser import parse_file


def test_model_for_reads_yaml_and_env_override(monkeypatch):
    monkeypatch.delenv("MODEL_ANALYST", raising=False)
    assert llm.model_for("analyst")["provider"] == "openai"
    assert llm.model_for("judge") == {"provider": "anthropic", "model": "claude-opus-5-5",
                                      "options": {"effort": "high"}}
    monkeypatch.setenv("MODEL_ANALYST", "anthropic:claude-sonnet-5-5")
    assert llm.model_for("analyst") == {"provider": "anthropic", "model": "claude-sonnet-5-5"}


def test_budget_blocks_when_exhausted(monkeypatch):
    import pytest
    monkeypatch.setattr(llm, "DAILY_TOKEN_BUDGET", 10)
    monkeypatch.setitem(llm._usage, "tokens", 10)
    with pytest.raises(llm.BudgetExceeded):
        llm._check_budget()


def test_normalize_complexity_matches_score_table():
    cases = {"O(n^2)": "O(n\u00b2)", "O(N**3)": "O(n\u00b3)", "O(nlogn)": "O(n log n)",
             "O(log n)": "O(log n)", "O(2^n)": "O(2^n)", "O(1)": "O(1)", "O(n!)": "unknown"}
    for raw, want in cases.items():
        assert normalize_complexity(raw) == want, raw
        assert want in COMPLEXITY_SCORE


def test_strip_fences():
    assert llm.strip_fences('```json\n{"a": 1}\n```') == '{"a": 1}'


def test_parser_emits_hashes(tmp_path):
    src = tmp_path / "m.py"
    src.write_text("class A:\n    def m(self):\n        return helper()\n\n"
                   "def helper():\n    # c\n    return 1\n")
    out = parse_file(str(src))
    assert out["hash"] and out["functions"][0]["body_hash"]
    assert out["classes"][0]["methods"][0]["calls"] == ["helper"]
    before = out["functions"][0]["body_hash"]
    src.write_text(src.read_text().replace("# c", "# changed comment"))
    assert parse_file(str(src))["functions"][0]["body_hash"] == before
