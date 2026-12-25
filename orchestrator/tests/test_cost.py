"""One cost model (#34): compute estimate + paid APIs; resources equal the Terraform job limits."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from shree_contracts import JobName, Phase, PhaseManifest
from shree_orchestrator.cost import GIB_S, JOB_RESOURCES, VCPU_S, manifest_cost, total

TF = Path(__file__).resolve().parents[2] / "infra" / "modules" / "jobs" / "main.tf"


def manifest(job: JobName, seconds: float, api: float = 0.0, attempt: str = "1.0") -> PhaseManifest:
    return PhaseManifest(video_id="a" * 32, run_id="cost-run", phase=Phase.RENDER, job=job, attempt=attempt,
                         seconds=seconds, cost_usd=api, finished_at=datetime.now(UTC))  # fmt: skip


def test_resources_match_terraform() -> None:
    text = TF.read_text(encoding="utf-8")
    found = {
        m.group(1): (int(m.group(2)), int(m.group(3)))
        for m in re.finditer(
            r'(\w+) = \{\s*description[^\n]*\n\s*cpu\s*= "(\d+)"[^\n]*\n\s*memory\s*= "(\d+)Gi"', text
        )
    }
    assert found == {j.value: r for j, r in JOB_RESOURCES.items()}


def test_compute_plus_api_and_reuse() -> None:
    analyze = manifest_cost(manifest(JobName.ANALYZE, 2883, api=0.13))
    assert analyze.compute_usd == pytest.approx(2883 * (4 * VCPU_S + 8 * GIB_S))
    assert analyze.api_usd == 0.13 and analyze.total_usd == pytest.approx(analyze.compute_usd + 0.13)
    assert manifest_cost(manifest(JobName.INTAKE, 60, attempt="fork:dev-x:1.0")).total_usd == 0
    run = total(
        [manifest(JobName.RENDER, 600) for _ in range(8)] + [manifest(JobName.ANALYZE, 100, api=0.13)]
    )
    # the API charge alone (the old "recorded spend") is a small part of the run's cost
    assert run.api_usd == pytest.approx(0.13) and run.total_usd > 5 * run.api_usd
