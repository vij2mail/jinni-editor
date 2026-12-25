"""Phase 4 (decisions): where a run's EditDecisions come from, and committing them.

The LLM judgment nodes (M3-03..M3-06: chapters + sun sign, retakes + card-drawing spans, card text,
B-roll moments) will implement ``DecisionSource``. Until then ``FileDecisions`` reads the reviewed
file in ``scripts/dev/decisions/<video>.json``, which is what ``dev_run seed-decisions`` commits today.

Whatever the source, code validates the result before it is committed: the contract (EditDecisions),
the video id, and every B-roll clip present in the library. Committed decisions are never replaced: a
run that already has different decisions is refused (fork a new run to change them).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from shree_contracts import EditDecisions, JobName, OutputFile, Phase, PhaseManifest

from shree_orchestrator.layout import Storage, join, manifest_uri, read_manifest


@dataclass
class DecisionContext:
    video_id: str
    run_id: str
    work_prefix: str
    storage: Storage


@dataclass
class Decided:
    decisions: EditDecisions
    source: str  # e.g. "file:<path>" or "llm:<node versions>"
    cost_usd: float = 0.0
    notes: list[str] = field(default_factory=list)


class DecisionSource(Protocol):
    def decide(self, ctx: DecisionContext) -> Decided | None:
        """The run's decisions, or None when they are not available yet (the run waits)."""
        ...


class DecisionError(RuntimeError):
    """The decisions are invalid for this run; retrying will not help."""


@dataclass
class FileDecisions:
    folder: Path

    def decide(self, ctx: DecisionContext) -> Decided | None:
        path = self.folder / f"{ctx.video_id}.json"
        if not path.exists():
            return None
        return Decided(
            EditDecisions.model_validate_json(path.read_text(encoding="utf-8")), f"file:{path.name}"
        )


@dataclass
class NoDecisions:
    """The cloud flow before the LLM nodes: decisions are committed from the laptop
    (``dev_run seed-decisions`` or ``orchestrate.py resume``); until then the run waits."""

    def decide(self, ctx: DecisionContext) -> Decided | None:
        return None


def _sha256(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def commit(ctx: DecisionContext, decided: Decided, library_prefix: str | None) -> PhaseManifest:
    """Validate and write ``4-decisions`` (the decisions file, then its manifest, both create-only)."""
    d = decided.decisions
    if d.videoId != ctx.video_id:
        raise DecisionError(f"decisions are for video {d.videoId}, not {ctx.video_id}")
    if library_prefix is not None:
        missing = [b.clip for b in d.broll if ctx.storage.stat(join(library_prefix, b.clip)) is None]
        if missing:
            raise DecisionError("B-roll clips not in the library: " + ", ".join(missing))
    data = (d.model_dump_json(indent=2) + "\n").encode()
    uri = manifest_uri(ctx.work_prefix, Phase.DECISIONS)
    existing = read_manifest(ctx.storage, uri)
    if existing is not None:
        if existing.outputs and existing.outputs[0].sha256 == _sha256(data):
            return existing
        raise DecisionError(f"{ctx.run_id} already has different decisions ({uri}); fork a new run")
    attempt = "orchestrator"
    out_uri = join(ctx.work_prefix, Phase.DECISIONS.value, f"attempt-{attempt}", "decisions.json")
    if ctx.storage.stat(out_uri) is None:
        ctx.storage.write_bytes(out_uri, data, "application/json")
    elif _sha256(ctx.storage.read_bytes(out_uri)) != _sha256(data):
        raise DecisionError(f"{out_uri} holds other decisions from an unfinished commit; fork a new run")
    m = PhaseManifest(
        video_id=ctx.video_id,
        run_id=ctx.run_id,
        phase=Phase.DECISIONS,
        job=JobName.ASSETS,  # the phase's consumer; no job writes decisions
        attempt=f"{attempt}:{decided.source}"[:200],
        outputs=[OutputFile(uri=out_uri, sha256=_sha256(data), bytes=len(data))],
        seconds=0,
        cost_usd=decided.cost_usd,
        finished_at=datetime.now(UTC),
    )
    ctx.storage.write_bytes(uri, m.model_dump_json(indent=2).encode(), "application/json")
    return m
