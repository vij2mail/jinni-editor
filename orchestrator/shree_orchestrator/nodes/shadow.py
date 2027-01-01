"""Shadow mode in a run: the reviewed decisions stay the authority; enabled nodes propose next to them.

``ShadowDecisions`` wraps the run's real ``DecisionSource``. When that source has the decisions, each
enabled node reads the run's analysis (2-analysis words/sentences/pauses, 1-intake sections), proposes,
and its proposal is written create-only to ``4-decisions/shadow/<node>.json``. A node failure never blocks
the run (it is recorded instead), and its spend is added to the decisions phase's cost so the spend cap
sees it. Nodes are off unless listed in ``SHREE_SHADOW_NODES`` (each call is paid: owner approval first).

Nodes see what the reviewed decisions already fix (card-drawing spans, B-roll, info cards, the sun-sign
panel) so card text and B-roll keep clear of it, and read the library (``SHREE_LIBRARY_PREFIX`` or
``gs://<GOOGLE_CLOUD_PROJECT>-shree-library``): ``channel/reference.md``, the only source of contact
details, and the ``broll/`` listing (the clips the B-roll node may pick).

Owner decision (Dec 31, 2026): B-roll and info cards only go where the card-drawing timing is confirmed.
When the decisions' ``card_drawing_status`` is not ``confirmed``, the card-text and B-roll nodes are not
called at all (no paid call; recorded as skipped): their proposals could not be placed anyway.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from shree_contracts import Pauses, Phase, Sections, Sentences, Words
from shree_contracts.analysis import SectionKind

from shree_orchestrator.decisions import Decided, DecisionContext, DecisionSource
from shree_orchestrator.layout import join, manifest_uri, phase_dir, read_manifest
from shree_orchestrator.nodes import broll, card_text, chapters, retakes
from shree_orchestrator.nodes.llm import Llm, Metered
from shree_orchestrator.nodes.timeline import NodeInput, with_decided

NODES: dict[str, Callable[[NodeInput, Llm], Any]] = {
    retakes.NODE: retakes.propose,
    chapters.NODE: chapters.propose,
    card_text.NODE: card_text.propose,
    broll.NODE: broll.propose,
}
ENV = "SHREE_SHADOW_NODES"
#: nodes that place overlays: they need confirmed card-drawing timing to keep clear of
NEEDS_CONFIRMED_CARD_DRAWING = frozenset({card_text.NODE, broll.NODE})


def enabled_nodes() -> list[str]:
    raw = os.environ.get(ENV, "")
    names = [n.strip() for n in raw.split(",") if n.strip()]
    unknown = [n for n in names if n not in NODES]
    if unknown:
        raise ValueError(f"{ENV}: unknown node(s) {unknown}; known: {sorted(NODES)}")
    return names


def load_input(ctx: DecisionContext) -> NodeInput:
    def outputs(phase: Phase) -> dict[str, str]:
        m = read_manifest(ctx.storage, manifest_uri(ctx.work_prefix, phase))
        if m is None:
            raise FileNotFoundError(f"{phase.value} has no manifest")
        return {o.uri.rsplit("/", 1)[-1]: o.uri for o in m.outputs}

    an, intake = outputs(Phase.ANALYSIS), outputs(Phase.INTAKE)
    read = ctx.storage.read_bytes
    sections = Sections.model_validate_json(read(intake["sections.json"]))
    reading = (sections.seconds(SectionKind.READING)[0], sections.seconds(SectionKind.END_CARD)[0])
    return NodeInput(
        ctx.video_id,
        Words.model_validate_json(read(an["words.json"])),
        Sentences.model_validate_json(read(an["sentences.json"])),
        Pauses.model_validate_json(read(an["pauses.json"])),
        reading,
    )


def library_prefix() -> str | None:
    if p := os.environ.get("SHREE_LIBRARY_PREFIX"):
        return p.rstrip("/")
    project = os.environ.get("GOOGLE_CLOUD_PROJECT")
    return f"gs://{project}-shree-library" if project else None


def library_context(
    ctx: DecisionContext, prefix: str | None, notes: list[str]
) -> tuple[str, tuple[broll.Clip, ...]]:
    """The channel reference text and the B-roll clips (empty, noted, when the library cannot be read)."""
    if not prefix:
        notes.append("shadow: no library prefix: no contact details allowed, B-roll by emotion only")
        return "", ()
    try:
        ref = ctx.storage.read_bytes(join(prefix, "channel/reference.md")).decode("utf-8")
    except Exception as e:
        notes.append(f"shadow: channel reference unavailable ({e}): no contact details allowed")
        ref = ""
    try:
        names = [
            u[len(prefix) + 1 :] if u.startswith(prefix) else u
            for u in ctx.storage.list(join(prefix, "broll/"))
        ]
        clips = tuple(broll.catalogue(names))
    except Exception as e:
        notes.append(f"shadow: B-roll listing unavailable ({e}): B-roll by emotion only")
        clips = ()
    return ref, clips


def shadow_uri(ctx: DecisionContext, node: str) -> str:
    return join(phase_dir(ctx.work_prefix, Phase.DECISIONS), "shadow", f"{node}.json")


@dataclass
class ShadowDecisions:
    authority: DecisionSource
    llm: Llm
    nodes: list[str] = field(default_factory=enabled_nodes)
    library: str | None = field(default_factory=library_prefix)

    def decide(self, ctx: DecisionContext) -> Decided | None:
        decided = self.authority.decide(ctx)
        if decided is None or not self.nodes:
            return decided
        nodes = list(self.nodes)
        if not decided.decisions.card_drawing_confirmed:  # overlays disabled: no paid call for them
            for node in [n for n in nodes if n in NEEDS_CONFIRMED_CARD_DRAWING]:
                nodes.remove(node)
                uri = shadow_uri(ctx, node)
                if ctx.storage.stat(uri) is None:
                    why = "card-drawing timing unverified: overlays disabled"
                    record = {"node": node, "run": ctx.run_id, "at": datetime.now(UTC).isoformat(),
                              "calls": 0, "skipped": why}  # fmt: skip
                    ctx.storage.write_bytes(
                        uri, json.dumps(record, ensure_ascii=False, indent=1).encode(), "application/json"
                    )
                decided.notes.append(f"shadow {node}: skipped (card-drawing timing unverified)")
            if not nodes:
                return decided
        try:
            inp = load_input(ctx)
        except Exception as e:
            decided.notes.append(f"shadow: inputs unavailable ({e})")
            return decided
        if {card_text.NODE, broll.NODE} & set(nodes):
            ref, clips = library_context(ctx, self.library, decided.notes)
            inp = replace(with_decided(inp, decided.decisions, ref), broll_clips=clips)
        for node in nodes:
            uri = shadow_uri(ctx, node)
            if ctx.storage.stat(uri) is not None:  # already proposed for this run (resume)
                continue
            record: dict[str, Any] = {"node": node, "run": ctx.run_id, "at": datetime.now(UTC).isoformat()}
            meter = Metered(self.llm)  # every call counts toward the run's cost, the failed ones too
            try:
                p = NODES[node](inp, meter)
                record |= p.as_dict()
                summary = getattr(p, "summary", None)
                decided.notes.append(
                    f"shadow {node}: "
                    + (
                        summary()
                        if summary
                        else f"{len(p.retakes)} retakes, {len(p.card_drawing)} card spans"
                    )
                )
            except Exception as e:
                record["error"] = f"{type(e).__name__}: {e}"[:500]
                decided.notes.append(f"shadow {node}: failed ({record['error'][:120]})")
            record["calls"] = meter.calls
            decided.cost_usd = round(decided.cost_usd + meter.spent_usd, 6)
            ctx.storage.write_bytes(
                uri, json.dumps(record, ensure_ascii=False, indent=1).encode(), "application/json"
            )
        return decided
