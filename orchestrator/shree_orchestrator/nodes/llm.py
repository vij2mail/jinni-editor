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
    """A call that gave no usable answer. ``usage`` is set when the model ran (and billed) anyway, e.g.
    an answer cut off at ``max_output_tokens`` or one that is not JSON: its tokens still count."""

    def __init__(self, message: str, usage: Usage | None = None) -> None:
        super().__init__(message)
        self.usage = usage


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
        usage = usage_of(r, tier)  # read BEFORE parsing: a bad answer is billed too
        try:
            data = json.loads(r.text or "")
        except json.JSONDecodeError as e:
            finish = getattr((r.candidates or [None])[0], "finish_reason", None)
            raise LlmError(
                f"{model} did not return JSON (finish {finish}): {(r.text or '')[:200]}", usage
            ) from e
        if not isinstance(data, dict):
            raise LlmError(f"{model} returned JSON that is not an object", usage)
        return LlmAnswer(data, model, usage)

    def count_tokens(self, *, tier: str, system: str, prompt: str) -> int:
        """Exact input tokens of one call (system instruction + prompt). Free: CountTokens has no charge."""
        from google import genai
        from google.genai import types

        client = genai.Client(vertexai=True, project=self.project, location=self.location)
        r = client.models.count_tokens(
            model=model_for(tier), contents=prompt, config=types.CountTokensConfig(system_instruction=system)
        )
        return int(r.total_tokens or 0)


def usage_of(response: Any, tier: str) -> Usage:
    """Billed tokens of one generate_content response; reasoning ("thoughts") is billed as output."""
    meta = getattr(response, "usage_metadata", None)
    n_in = int(getattr(meta, "prompt_token_count", 0) or 0)
    n_out = int(getattr(meta, "candidates_token_count", 0) or 0) + int(
        getattr(meta, "thoughts_token_count", 0) or 0
    )
    price = price_for(tier)
    cost = None if price is None else round((n_in * price[0] + n_out * price[1]) / 1e6, 6)
    return Usage(n_in, n_out, cost)


@dataclass
class Metered:
    """Counts EVERY call's usage, the failed ones included, whatever the node does with the answer.

    A failed call whose usage is unknown (the request errored after it may have been billed) is counted at
    its worst case, never as free: ``unknown_cost_usd`` when the caller set one, else the call's prompt at
    2 characters per token plus the whole ``max_output_tokens`` budget at the tier's price."""

    inner: Llm
    unknown_cost_usd: float | None = None
    max_output_tokens: int | None = None
    calls: list[dict[str, Any]] = field(default_factory=list)

    @property
    def spent_usd(self) -> float:
        return round(sum(c["cost_usd"] for c in self.calls), 6)

    def generate_json(self, *, tier: str, system: str, prompt: str, schema: dict[str, Any]) -> LlmAnswer:
        worst = self._worst(tier, len(system) + len(prompt) + len(json.dumps(schema)))
        try:
            a = self.inner.generate_json(tier=tier, system=system, prompt=prompt, schema=schema)
        except LlmError as e:
            self._add(e.usage, worst, ok=False, error=str(e))
            raise
        except Exception as e:  # network, quota, server: maybe billed, so counted at the worst case
            self._add(None, worst, ok=False, error=f"{type(e).__name__}: {e}")
            raise
        self._add(a.usage, worst, ok=True)
        return a

    def _worst(self, tier: str, chars: int) -> float:
        if self.unknown_cost_usd is not None:
            return self.unknown_cost_usd
        price = price_for(tier)
        max_out = self.max_output_tokens or getattr(self.inner, "max_output_tokens", None) or 16384
        return 0.0 if price is None else round((chars / 2 * price[0] + max_out * price[1]) / 1e6, 6)

    def _add(self, usage: Usage | None, worst: float, *, ok: bool, error: str | None = None) -> None:
        known = usage is not None and usage.cost_usd is not None
        self.calls.append(
            {
                "ok": ok,
                "input_tokens": usage.input_tokens if usage else None,
                "output_tokens": usage.output_tokens if usage else None,
                "cost_usd": usage.cost_usd if known else (0.0 if ok else worst),  # type: ignore[union-attr]
                "cost_basis": "billed tokens" if known else "worst case (usage unknown)",
                **({"error": error[:300]} if error else {}),
            }
        )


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
        body = {"model": a.model, "data": a.data, "usage": a.usage.__dict__}
        try:  # create-only: an answer is never replaced; a second answer to the same prompt gets its own file
            with p.open("x", encoding="utf-8") as f:
                f.write(json.dumps(body, ensure_ascii=False, indent=1))
        except FileExistsError:
            n = 2
            while (alt := p.with_name(f"{p.stem}.{n}.json")).exists():
                n += 1
            alt.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
        return a
