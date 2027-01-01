"""shadow_eval's paid path without paying (owner request Dec 31, 2026, before the $1.50 retakes run): real
prompt token counts decide the budget, and failed calls are counted, never free."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, ClassVar

import pytest
from shree_contracts import Pauses, Sentences, Words
from shree_contracts.analysis import Pause, Sentence, Word, WordSource
from shree_orchestrator.nodes.llm import LlmAnswer, LlmError, Usage
from shree_orchestrator.nodes.timeline import NodeInput

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dev"))
import shadow_eval

CANCER = "806f84b81b9a403ba2d08a430cd56f2c"
IDS = {"videoId": CANCER, "sourceSha256": "a" * 64}


def node_input() -> NodeInput:
    words, sentences, pauses, t = [], [], [], 20.0
    for text in ("आज हम कर्क राशि की रीडिंग देखेंगे", "चलिए कार्ड निकालते हैं", "द स्टार कार्ड आया है"):
        first = len(words)
        for w in text.split():
            words.append(Word(text=w, start=round(t, 3), end=round(t + 0.3, 3), source=WordSource.WHISPER))
            t += 0.35
        sentences.append(Sentence(start=words[first].start, end=words[-1].end, text=text,
                                  first_word=first, last_word=len(words) - 1))  # fmt: skip
        pauses.append(Pause(start=round(words[-1].end, 3), end=round(words[-1].end + 1.2, 3)))
        t = words[-1].end + 1.25
    w = Words(**IDS, asr="t:1", aligner="t", words=words)
    return NodeInput(
        CANCER, w, Sentences(**IDS, sentences=sentences), Pauses(**IDS, pauses=pauses), (15.0, 80.0)
    )


class FakeGemini:
    tokens = 1_000
    answers: ClassVar[list[Any]] = []
    generated = 0

    def __init__(self, project: str, **kw: Any) -> None:
        self.max_output_tokens = kw.get("max_output_tokens", 16384)

    def count_tokens(self, **_: Any) -> int:
        return FakeGemini.tokens

    def generate_json(self, **_: Any) -> LlmAnswer:
        FakeGemini.generated += 1
        step = FakeGemini.answers.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


@pytest.fixture
def paid(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(shadow_eval, "_inputs", lambda timing, golden: [("cancer", node_input())])
    monkeypatch.setattr(shadow_eval, "VertexGemini", FakeGemini)
    monkeypatch.setenv("SHREE_LLM_MODEL_PRO", "gemini-4-argon")
    monkeypatch.setenv("SHREE_LLM_PRICE_PRO", "4,20")
    FakeGemini.tokens, FakeGemini.answers, FakeGemini.generated = 1_000, [], 0
    return tmp_path


def run(tmp: Path, *extra: str) -> tuple[int, dict[str, Any]]:
    out = tmp / "summary.json"
    rc = shadow_eval.main(["retakes", "--set", "dev", "--project", "p", "--max-output-tokens", "12000",
                           "--answers", str(tmp / "answers"), "--out", str(out), *extra])  # fmt: skip
    return rc, (json.loads(out.read_text()) if out.exists() else {})


def test_a_failed_billed_call_is_counted_and_fails_the_set(paid: Path) -> None:
    FakeGemini.answers = [LlmError("not JSON (finish MAX_TOKENS)", Usage(1_000, 12_000, 0.244))]
    rc, s = run(paid, "--max-usd", "1.50")
    assert rc == 0 and s["spent_usd"] == 0.244 and s["calls"] == {"total": 1, "failed": 1}
    assert s["cases"]["cancer"]["calls"][0]["cost_basis"] == "billed tokens"
    assert s["judgement"]["PASS"] is False


def test_a_failed_call_with_unknown_usage_counts_its_worst_case(paid: Path) -> None:
    FakeGemini.answers = [TimeoutError("deadline exceeded")]
    _, s = run(paid, "--max-usd", "1.50")
    call = s["cases"]["cancer"]["calls"][0]
    assert call["cost_basis"] == "worst case (usage unknown)" and call["cost_usd"] >= 12_000 * 20 / 1e6
    assert s["spent_usd"] == call["cost_usd"]


def test_real_token_counts_decide_the_budget(paid: Path, capsys: pytest.CaptureFixture[str]) -> None:
    FakeGemini.tokens = 40_000  # far more than the character estimate: $0.16 + $0.24 output budget
    rc, _ = run(paid, "--max-usd", "0.35")
    assert rc == 3 and FakeGemini.generated == 0  # refused before any paid call
    assert "40000 tokens" in capsys.readouterr().out


def test_count_tokens_only_counts(paid: Path) -> None:
    rc, s = run(paid, "--max-usd", "1.50", "--count-tokens")
    assert rc == 0 and FakeGemini.generated == 0 and s == {}


def test_each_paid_run_keeps_its_own_answers(paid: Path) -> None:
    FakeGemini.answers = [LlmAnswer({"retakes": [], "card_drawing": []}, "m", Usage(1_000, 100, 0.006))]
    _, s = run(paid, "--max-usd", "1.50")
    folder = Path(s["answers"])
    assert folder.parent == paid / "answers" and folder.name.startswith("retakes-dev-")
    assert len(list(folder.glob("*.json"))) == 1


def test_the_fingerprint_covers_the_shared_timeline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    before = shadow_eval.node_fingerprint("retakes")
    fake = tmp_path / "timeline.py"
    fake.write_text("# changed\n")
    monkeypatch.setattr(shadow_eval.timeline_mod, "__file__", str(fake))
    assert shadow_eval.node_fingerprint("retakes") != before
