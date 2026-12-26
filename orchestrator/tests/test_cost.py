"""One cost model (#34): compute estimate + paid APIs; resources equal the Terraform job limits."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from shree_contracts import JobName, Phase, PhaseManifest
from shree_orchestrator.cost import (
    GIB_S,
    JOB_RESOURCES,
    JOB_RESOURCES_BY_ENV,
    VCPU_S,
    manifest_cost,
    total,
)

INFRA = Path(__file__).resolve().parents[2] / "infra"
TF = INFRA / "modules" / "jobs" / "main.tf"
VARS = INFRA / "modules" / "jobs" / "variables.tf"
JOB = r'(\w+) = \{\s*description[^\n]*\n\s*cpu\s*= "(\d+)"[^\n]*\n\s*memory\s*= ("\d+Gi"|var\.\w+)'


def _gib(value: str, env: str) -> int:
    """A job's memory in GiB: a literal, or a module variable set by the env's ``module "jobs"`` block
    (else the variable's default). Anything else fails: the test never guesses."""
    if m := re.fullmatch(r'"(\d+)Gi"', value):
        return int(m.group(1))
    var = re.fullmatch(r"var\.(\w+)", value)
    assert var, f"unexpected memory value {value}"
    env_tf = (INFRA / "envs" / env / "main.tf").read_text(encoding="utf-8")
    block = re.search(r'module "jobs" \{(.*?)\n\}', env_tf, re.S)
    assert block, f'no module "jobs" in envs/{env}'
    if m := re.search(rf"^\s*{var.group(1)}\s*=\s*(\S+)", block.group(1), re.M):
        got = re.fullmatch(r'"(\d+)Gi"', m.group(1))
        assert got, f"envs/{env} sets {var.group(1)} to {m.group(1)}, not a literal Gi value"
        return int(got.group(1))
    decl = re.search(rf'variable "{var.group(1)}" \{{(.*?)\n\}}', VARS.read_text(encoding="utf-8"), re.S)
    assert decl, f"no variable {var.group(1)} in {VARS.name}"
    default = re.search(r'default\s*=\s*"(\d+)Gi"', decl.group(1))
    assert default, f"variable {var.group(1)} has no Gi default"
    return int(default.group(1))


def manifest(job: JobName, seconds: float, api: float = 0.0, attempt: str = "1.0") -> PhaseManifest:
    return PhaseManifest(video_id="a" * 32, run_id="cost-run", phase=Phase.RENDER, job=job, attempt=attempt,
                         seconds=seconds, cost_usd=api, finished_at=datetime.now(UTC))  # fmt: skip


@pytest.mark.parametrize("env", ["dev", "prd"])
def test_resources_match_terraform(env: str) -> None:
    jobs = list(re.finditer(JOB, TF.read_text(encoding="utf-8")))
    found = {m.group(1): (int(m.group(2)), _gib(m.group(3), env)) for m in jobs}
    # every job of the module is matched (none silently skipped) and priced, and nothing else
    assert sorted(found) == sorted(j.value for j in JobName if j in JOB_RESOURCES_BY_ENV[env])
    assert len(jobs) == len(found) == len(JOB_RESOURCES_BY_ENV[env])
    assert found == {j.value: r for j, r in JOB_RESOURCES_BY_ENV[env].items()}


def test_render_memory_per_env() -> None:
    # the urgent-batch DEV change (#136): render 24 GiB in DEV, prd keeps the module default
    assert JOB_RESOURCES_BY_ENV["dev"][JobName.RENDER] == (8, 24)
    assert JOB_RESOURCES_BY_ENV["prd"][JobName.RENDER] == (8, 16)
    assert JOB_RESOURCES_BY_ENV["dev"] == JOB_RESOURCES
    m = manifest(JobName.RENDER, 600)
    assert manifest_cost(m).compute_usd == pytest.approx(600 * (8 * VCPU_S + 24 * GIB_S))
    assert manifest_cost(m, "prd").compute_usd == pytest.approx(600 * (8 * VCPU_S + 16 * GIB_S))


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
