"""One cost model for a run (#34): compute estimate + paid APIs, per step.

Before this, two numbers disagreed for Virgo: the delivery report said $2.06 (Cloud Run compute
estimate + paid APIs) and the orchestrator said $0.13 ("recorded spend": the paid APIs in the
manifests' ``cost_usd`` only, i.e. transcribe.so). Both now come from here:

- ``compute_usd``: the task-seconds a manifest records x the job's vCPU and memory (the Terraform
  limits, kept in step by a test) x Cloud Run's list price. An estimate: it leaves out container
  start-up and image pull, so the bill can be a little higher; it ignores the free tier.
- ``api_usd``: what the job recorded as charged by a paid API (transcribe.so, later Gemini).
- Phases a run reuses from another run (``fork-run``) cost that run nothing.
- Failed task attempts leave no manifest; their seconds come from the runner's ``spent-task`` records
  (``failed_cost``). A task killed from outside (timeout, out of memory) leaves none: only the bill has it.

The spend cap compares ``total_usd`` (both), so a render loop cannot run up compute unseen.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from shree_contracts import JobName

#: vCPU and GiB per job and environment: infra/modules/jobs/main.tf, with each env's module inputs
#: (infra/envs/<env>/main.tf, e.g. render_memory) over the module defaults. test_cost keeps them equal.
JOB_RESOURCES_BY_ENV: dict[str, dict[JobName, tuple[int, int]]] = {
    "prd": {
        JobName.INTAKE: (4, 8),
        JobName.ANALYZE: (4, 8),
        JobName.ASSETS: (2, 4),
        JobName.RENDER: (8, 16),
        JobName.QC: (2, 4),
    },
    "dev": {
        JobName.INTAKE: (4, 8),
        JobName.ANALYZE: (4, 8),
        JobName.ASSETS: (2, 4),
        JobName.RENDER: (8, 24),  # render_memory = "24Gi" (urgent batch, Dec 2026)
        JobName.QC: (2, 4),
    },
}
#: the orchestrator and the delivery report work on jinni-editor-dev
DEFAULT_ENV = "dev"
JOB_RESOURCES = JOB_RESOURCES_BY_ENV[DEFAULT_ENV]
#: Cloud Run (instance-based, us-central1, tier 1) list prices per second
VCPU_S, GIB_S = 0.000018, 0.000002


@dataclass(frozen=True)
class Cost:
    seconds: float = 0.0
    compute_usd: float = 0.0
    api_usd: float = 0.0
    reused: bool = False

    @property
    def total_usd(self) -> float:
        return self.compute_usd + self.api_usd

    def __add__(self, other: Cost) -> Cost:
        return Cost(self.seconds + other.seconds, self.compute_usd + other.compute_usd,
                    self.api_usd + other.api_usd, self.reused and other.reused)  # fmt: skip


def manifest_cost(m: Any, env: str = DEFAULT_ENV) -> Cost:
    """Cost of one phase/task manifest (``PhaseManifest``) at ``env``'s job limits."""
    if str(m.attempt).startswith("fork:"):
        return Cost(reused=True)
    cpu, gib = JOB_RESOURCES_BY_ENV[env][JobName(m.job)]
    seconds = float(m.seconds)
    return Cost(seconds, seconds * (cpu * VCPU_S + gib * GIB_S), float(m.cost_usd))


def total(manifests: list[Any], env: str = DEFAULT_ENV) -> Cost:
    out = Cost(reused=bool(manifests))
    for m in manifests:
        out = out + manifest_cost(m, env)
    return out


def failed_cost(records: list[dict[str, Any]], env: str = DEFAULT_ENV) -> Cost:
    """Compute of failed task attempts (``layout.spent_records``): seconds x the job's limits."""
    out = Cost()
    for r in records:
        cpu, gib = JOB_RESOURCES_BY_ENV[env][JobName(r["job"])]
        sec = float(r.get("seconds") or 0.0)
        out = out + Cost(sec, sec * (cpu * VCPU_S + gib * GIB_S), 0.0)
    return out
