"""Shadow mode in a run: the reviewed decisions stay the authority; enabled nodes propose next to them.

``ShadowDecisions`` wraps the run's real ``DecisionSource``. When that source has the decisions, each
enabled node reads the run's analysis (2-analysis words/sentences/pauses, 1-intake sections), proposes,
and its proposal is written create-only to ``4-decisions/shadow/<node>.json``. A node failure never blocks
the run (it is recorded instead), and its spend is added to the decisions phase's cost so the spend cap
sees it. Nodes are off unless listed in ``SHREE_SHADOW_NODES`` (each call is paid: owner approval first).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from shree_contracts import Pauses, Phase, Sections, Sentences, Words
from shree_contracts.analysis import SectionKind

from shree_orchestrator.decisions import Decided, DecisionContext, DecisionSource
from shree_orchestrator.layout import join, manifest_uri, phase_dir, read_manifest
from shree_orchestrator.nodes import chapters, retakes
from shree_orchestrator.nodes.llm import Llm
from shree_orchestrator.nodes.timeline import NodeInput

NODES = {retakes.NODE: retakes.propose, chapters.NODE: chapters.propose}
ENV = "SHREE_SHADOW_NODES"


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


def shadow_uri(ctx: DecisionContext, node: str) -> str:
    return join(phase_dir(ctx.work_prefix, Phase.DECISIONS), "shadow", f"{node}.json")


@dataclass
class ShadowDecisions:
    authority: DecisionSource
    llm: Llm
    nodes: list[str] = field(default_factory=enabled_nodes)

    def decide(self, ctx: DecisionContext) -> Decided | None:
        decided = self.authority.decide(ctx)
        if decided is None or not self.nodes:
            return decided
        try:
            inp = load_input(ctx)
        except Exception as e:
            decided.notes.append(f"shadow: inputs unavailable ({e})")
            return decided
        for node in self.nodes:
            uri = shadow_uri(ctx, node)
            if ctx.storage.stat(uri) is not None:  # already proposed for this run (resume)
                continue
            record: dict[str, Any] = {"node": node, "run": ctx.run_id, "at": datetime.now(UTC).isoformat()}
            try:
                p = NODES[node](inp, self.llm)
                record |= p.as_dict()
                if p.usage.cost_usd is not None:
                    decided.cost_usd = round(decided.cost_usd + p.usage.cost_usd, 6)
                decided.notes.append(
                    f"shadow {node}: {len(p.retakes)} retakes, {len(p.card_drawing)} card spans"
                )
            except Exception as e:
                record["error"] = f"{type(e).__name__}: {e}"[:500]
                decided.notes.append(f"shadow {node}: failed ({record['error'][:120]})")
            ctx.storage.write_bytes(
                uri, json.dumps(record, ensure_ascii=False, indent=1).encode(), "application/json"
            )
        return decided
