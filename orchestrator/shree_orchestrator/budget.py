"""What a reprocess (a NEW run from a chosen phase) is expected to cost, and whether the budget allows it.

The same cost model as everything else (``cost.py``: compute estimate from task-seconds x the job's limits
+ paid APIs). The estimate of each phase the new run does again is the larger of:

- what the old run's finished manifests of that phase cost (one clean pass; failed attempts are left out,
  reused/forked phases cost nothing), and
- ``PHASE_ESTIMATE_USD``, a conservative DEV figure for a phase the old run never finished (a run that
  failed at assets has no render cost to go by).

The phases before the start are reused (``fork.py``) and cost the new run nothing. Final QC always runs
again. review-ui shows this estimate before a reviewer confirms; the approval node computes it again and
refuses the fork when it would pass the per-run cap (the workflow's ``max_cost_usd``, the same spend cap
that stops a run) or, if one is set, the video's total budget.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from pydantic import ValidationError
from shree_contracts import Phase, PhaseManifest

from shree_orchestrator.cost import manifest_cost
from shree_orchestrator.layout import Storage, join

#: conservative DEV figures per phase (USD) for a phase the old run has no finished manifest of:
#: render ~8 tasks x 30 min x (8 vCPU, 24 GiB); analysis includes a transcribe.so transcription
PHASE_ESTIMATE_USD: dict[Phase, float] = {
    Phase.INTAKE: 0.10,
    Phase.ANALYSIS: 0.80,
    Phase.DECISIONS: 0.0,
    Phase.ASSETS: 0.15,
    Phase.RENDER: 3.00,
    Phase.QC: 0.25,
}
#: the phases a run goes through, in order
PHASES = (Phase.INTAKE, Phase.ANALYSIS, Phase.DECISIONS, Phase.ASSETS, Phase.RENDER, Phase.QC)


@dataclass(frozen=True)
class Estimate:
    start: Phase
    usd: float
    phases: dict[str, float] = field(default_factory=dict)  # phase -> its estimate


def _finished_cost(storage: Storage, prefix: str, phase: Phase) -> float:
    """Cost of the finished manifests (phase and stage, every task) of one phase of a run."""
    root = join(prefix, phase.value) + "/"
    usd = 0.0
    for uri in storage.list(root):
        name = uri.rsplit("/", 1)[-1]
        rel = uri[len(root) :]
        if not (name.startswith("manifest") and name.endswith(".json")) or rel.count("/") > 1:
            continue  # only <phase>/manifest*.json and <phase>/<stage>/manifest*.json
        try:
            m = PhaseManifest.model_validate_json(storage.read_bytes(uri))
        except ValidationError:
            continue  # unreadable: the phase's DEV figure stands in
        usd += manifest_cost(m).total_usd
    return usd


def reprocess_estimate(storage: Storage, prefix: str, start: Phase) -> Estimate:
    """The expected cost of a new run of the run at ``prefix`` that starts at ``start``."""
    redo = PHASES[PHASES.index(start) :]
    per = {p.value: round(max(_finished_cost(storage, prefix, p), PHASE_ESTIMATE_USD[p]), 4) for p in redo}
    return Estimate(start, round(sum(per.values()), 2), per)


def budget_refusal(
    estimate: Estimate,
    max_run_usd: float | None,
    video_spent_usd: float | None = None,
    max_video_usd: float | None = None,
) -> str | None:
    """Why the budget does not allow this new run (None: it does)."""
    if max_run_usd is not None and estimate.usd > max_run_usd:
        return (
            f"a new run from {estimate.start.value} is estimated at ${estimate.usd:.2f}, over the per-run "
            f"cap of ${max_run_usd:.2f}"
        )
    if max_video_usd is not None and video_spent_usd is not None:
        remaining = max_video_usd - video_spent_usd
        if estimate.usd > remaining:
            return (
                f"a new run from {estimate.start.value} is estimated at ${estimate.usd:.2f}; the video has "
                f"${max(remaining, 0):.2f} of its ${max_video_usd:.2f} budget left "
                f"(spent ${video_spent_usd:.2f})"
            )
    return None
