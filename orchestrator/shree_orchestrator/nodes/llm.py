"""The model behind the nodes: one call that returns JSON, behind a small protocol.

``VertexGemini`` calls Gemini on Vertex AI through google-genai. The model id is configuration, not a
default guessed here (``SHREE_LLM_MODEL_PRO`` / ``SHREE_LLM_MODEL_FLASH``), and so is its price
(``SHREE_LLM_PRICE_<TIER>`` = "input,output" USD per 1M tokens): with no price the cost is unknown and the
run says so instead of guessing. ``RecordedLlm`` replays saved answers (tests, re-scoring without paying).
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None  # None: no price configured for this model


@dataclass(frozen=True)
class LlmAnswer:
    data: dict[str, Any]
    model: str
    usage: Usage = field(default_factory=Usage)


class LlmError(RuntimeError):
    pass


class Llm(Protocol):
    def generate_json(self, *, tier: str, system: str, prompt: str, schema: dict[str, Any]) -> LlmAnswer: ...


def prompt_key(system: str, prompt: str) -> str:
    return hashlib.sha256((system + "\n\x00\n" + prompt).encode()).hexdigest()


def model_for(tier: str) -> str:
    name = os.environ.get(f"SHREE_LLM_MODEL_{tier.upper()}", "").strip()
    if not name:
        raise LlmError(f"no model configured: set SHREE_LLM_MODEL_{tier.upper()}")
    return name


def price_for(tier: str) -> tuple[float, float] | None:
    raw = os.environ.get(f"SHREE_LLM_PRICE_{tier.upper()}", "").strip()
    if not raw:
        return None
    a, b = (float(x) for x in raw.split(","))
    return a, b


@dataclass
class VertexGemini:
    """Gemini on Vertex AI (paid: every call is billed to the project)."""

    project: str
    location: str = "global"  # Gemini 3.x Pro previews are served on the global endpoint only
    temperature: float | None = None  # None = the model's default (Gemini 3: keep 1.0, lower can loop)
    thinking_level: str | None = None  # e.g. "MEDIUM" / "HIGH" (Gemini 3); None = the model's default
    max_output_tokens: int = 16384  # response + reasoning: bounds the worst-case cost of one call

    def generate_json(self, *, tier: str, system: str, prompt: str, schema: dict[str, Any]) -> LlmAnswer:
        from google import genai
        from google.genai import types

        model = model_for(tier)
        client = genai.Client(vertexai=True, project=self.project, location=self.location)
        extra: dict[str, Any] = {}
        if self.temperature is not None:
            extra["temperature"] = self.temperature
        if self.thinking_level:
            extra["thinking_config"] = types.ThinkingConfig(thinking_level=self.thinking_level)
        cfg = types.GenerateContentConfig(
            system_instruction=system,
            max_output_tokens=self.max_output_tokens,
            response_mime_type="application/json",
            response_schema=schema,
            **extra,
        )
        r = client.models.generate_content(model=model, contents=prompt, config=cfg)
        try:
            data = json.loads(r.text or "")
        except json.JSONDecodeError as e:
            raise LlmError(f"{model} did not return JSON: {(r.text or '')[:200]}") from e
        meta = r.usage_metadata
        n_in = int(getattr(meta, "prompt_token_count", 0) or 0)
        n_out = int(getattr(meta, "candidates_token_count", 0) or 0) + int(
            getattr(meta, "thoughts_token_count", 0) or 0
        )
        price = price_for(tier)
        cost = None if price is None else round((n_in * price[0] + n_out * price[1]) / 1e6, 6)
        return LlmAnswer(data, model, Usage(n_in, n_out, cost))


@dataclass
class RecordedLlm:
    """Answers saved by ``Recorder`` (one JSON file per prompt), or given directly (tests)."""

    folder: Path | None = None
    answers: dict[str, dict[str, Any]] = field(default_factory=dict)

    def generate_json(self, *, tier: str, system: str, prompt: str, schema: dict[str, Any]) -> LlmAnswer:
        key = prompt_key(system, prompt)
        if key in self.answers:
            return LlmAnswer(self.answers[key], "recorded")
        if self.folder is not None and (p := self.folder / f"{key}.json").exists():
            saved = json.loads(p.read_text(encoding="utf-8"))
            u = saved.get("usage", {})
            usage = Usage(u.get("input_tokens", 0), u.get("output_tokens", 0), u.get("cost_usd"))
            return LlmAnswer(saved["data"], saved.get("model", "recorded"), usage)
        raise LlmError(f"no recorded answer for prompt {key[:12]}")


@dataclass
class Recorder:
    """Wraps a live model and saves each answer (create-only) so a scoring change never pays twice."""

    inner: Llm
    folder: Path

    def generate_json(self, *, tier: str, system: str, prompt: str, schema: dict[str, Any]) -> LlmAnswer:
        a = self.inner.generate_json(tier=tier, system=system, prompt=prompt, schema=schema)
        self.folder.mkdir(parents=True, exist_ok=True)
        p = self.folder / f"{prompt_key(system, prompt)}.json"
        if not p.exists():
            body = {"model": a.model, "data": a.data, "usage": a.usage.__dict__}
            p.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
        return a
