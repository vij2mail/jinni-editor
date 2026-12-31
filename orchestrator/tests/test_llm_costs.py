"""Cost accounting of model calls (before the first paid evaluation, owner request Dec 31, 2026): every call
counts, the failed ones too; exact prompt tokens come from CountTokens (free)."""

from __future__ import annotations

import sys
import types
from typing import Any

import pytest
from shree_orchestrator.nodes.llm import LlmAnswer, LlmError, Metered, Usage, VertexGemini


class FakeResponse:
    def __init__(self, text: str, n_in: int, n_out: int, n_thought: int = 0, finish: str = "STOP") -> None:
        self.text = text
        self.usage_metadata = types.SimpleNamespace(
            prompt_token_count=n_in, candidates_token_count=n_out, thoughts_token_count=n_thought
        )
        self.candidates = [types.SimpleNamespace(finish_reason=finish)]


def fake_genai(
    monkeypatch: pytest.MonkeyPatch, response: FakeResponse, total_tokens: int = 0
) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    class Models:
        def generate_content(self, **kw: Any) -> FakeResponse:
            seen["generate"] = kw
            return response

        def count_tokens(self, **kw: Any) -> Any:
            seen["count"] = kw
            return types.SimpleNamespace(total_tokens=total_tokens)

    class Client:
        def __init__(self, **kw: Any) -> None:
            seen["client"] = kw
            self.models = Models()

    gtypes = types.SimpleNamespace(
        GenerateContentConfig=lambda **kw: kw,
        ThinkingConfig=lambda **kw: kw,
        CountTokensConfig=lambda **kw: kw,
    )
    genai = types.ModuleType("google.genai")
    genai.Client = Client  # type: ignore[attr-defined]
    genai.types = gtypes  # type: ignore[attr-defined]
    google = types.ModuleType("google")
    google.genai = genai  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.genai", genai)
    monkeypatch.setitem(sys.modules, "google.genai.types", gtypes)  # type: ignore[arg-type]
    monkeypatch.setenv("SHREE_LLM_MODEL_PRO", "gemini-4-argon")
    monkeypatch.setenv("SHREE_LLM_PRICE_PRO", "4,20")
    return seen


def call(gem: VertexGemini) -> LlmAnswer:
    return gem.generate_json(tier="pro", system="SYS", prompt="PROMPT", schema={"type": "object"})


def test_reasoning_tokens_are_billed_as_output(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_genai(monkeypatch, FakeResponse('{"retakes": []}', n_in=10_000, n_out=500, n_thought=1_500))
    a = call(VertexGemini("p", max_output_tokens=12000))
    assert a.usage == Usage(10_000, 2_000, round((10_000 * 4 + 2_000 * 20) / 1e6, 6))


def test_an_answer_cut_off_at_the_output_limit_is_an_error_that_still_carries_its_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = fake_genai(monkeypatch, FakeResponse('{"retakes": [{"sen', 9_000, 300, 11_700, "MAX_TOKENS"))
    with pytest.raises(LlmError) as e:
        call(VertexGemini("p", max_output_tokens=12000))
    assert "MAX_TOKENS" in str(e.value)
    assert e.value.usage == Usage(9_000, 12_000, round((9_000 * 4 + 12_000 * 20) / 1e6, 6))
    assert seen["generate"]["config"]["max_output_tokens"] == 12000


def test_count_tokens_includes_the_system_instruction(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = fake_genai(monkeypatch, FakeResponse("{}", 0, 0), total_tokens=8_123)
    assert VertexGemini("p").count_tokens(tier="pro", system="SYS", prompt="PROMPT") == 8_123
    assert seen["count"] == {
        "model": "gemini-4-argon",
        "contents": "PROMPT",
        "config": {"system_instruction": "SYS"},
    }


class Script:
    """A model that answers, fails with billed usage, or fails with nothing known, in turn."""

    def __init__(self, *steps: Any) -> None:
        self.steps = list(steps)

    def generate_json(self, **_: Any) -> LlmAnswer:
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def test_the_meter_counts_failed_calls_never_as_free() -> None:
    ok = LlmAnswer({}, "m", Usage(1000, 100, 0.006))
    billed = LlmError("not JSON", Usage(1000, 12000, 0.244))
    meter = Metered(Script(ok, billed, TimeoutError("deadline")), unknown_cost_usd=0.29)
    meter.generate_json(tier="pro", system="", prompt="", schema={})
    with pytest.raises(LlmError):
        meter.generate_json(tier="pro", system="", prompt="", schema={})
    with pytest.raises(TimeoutError):
        meter.generate_json(tier="pro", system="", prompt="", schema={})
    assert [c["ok"] for c in meter.calls] == [True, False, False]
    assert [c["cost_basis"] for c in meter.calls] == [
        "billed tokens",
        "billed tokens",
        "worst case (usage unknown)",
    ]
    assert meter.spent_usd == round(0.006 + 0.244 + 0.29, 6)


def test_the_recorder_never_drops_or_replaces_an_answer(tmp_path: Any) -> None:
    """Dec 31: a second paid run's answers were silently dropped because the first run's were saved."""
    import json

    from shree_orchestrator.nodes.llm import Recorder, prompt_key

    first, second = LlmAnswer({"n": 1}, "m", Usage(1, 1, 0.1)), LlmAnswer({"n": 2}, "m", Usage(1, 1, 0.2))
    rec = Recorder(Script(first, second), tmp_path)
    for _ in range(2):
        rec.generate_json(tier="pro", system="S", prompt="P", schema={})
    key = prompt_key("S", "P")
    assert json.loads((tmp_path / f"{key}.json").read_text())["data"] == {"n": 1}
    assert json.loads((tmp_path / f"{key}.2.json").read_text())["data"] == {"n": 2}
