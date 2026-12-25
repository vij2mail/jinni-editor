# ruff: noqa: E501
"""qc-job preflight: the laptop's rule and cut checks in the cloud; a FAIL is a result, not a crash."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from shree_contracts import JobArgs, JobName, JobStatus, Phase
from shree_jobs import qc
from shree_jobs.runtime import LocalStorage, MemoryEvents, MemoryStatus, TaskEnv, run_task

FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "contracts"
    / "tests"
    / "fixtures"
    / "fd8bc9bdad744be4b90b29f5220e784a"
)
V, RUN = "a" * 32, "qc-run-0001"


def test_approved_shimmer_is_the_approved_package() -> None:
    approved = json.loads((FIXTURE / "effects-plan_v3.json").read_text(encoding="utf-8"))["beauty"]
    assert qc.approved_shimmer() == approved["parameters"] and approved["preset"] == "Shimmer"


@pytest.mark.parametrize(("rules", "cut", "result"), [("PASS", "PASS", "PASS"), ("FAIL", "PASS", "FAIL"),
                                                      ("PASS", "WARN", "WARN")])  # fmt: skip
def test_preflight_writes_reports_and_a_fail_is_not_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rules: str, cut: str, result: str
) -> None:
    monkeypatch.setattr(
        qc, "rules", lambda ctx: {"result": rules, "checks": [{"name": "x", "status": rules}]}
    )
    monkeypatch.setattr(qc, "cut", lambda ctx: {"result": cut, "joins": []})
    storage = LocalStorage(tmp_path)
    args = JobArgs(job=JobName.QC, video_id=V, run_id=RUN, phase=Phase.QC, stage="preflight",
                   work_prefix=f"gs://w/{V}/{RUN}")  # fmt: skip
    status = run_task(args, qc.work, storage=storage, status=MemoryStatus([RUN]), events=MemoryEvents(),
                      task=TaskEnv())  # fmt: skip
    assert status is JobStatus.SUCCEEDED
    files = {u.rsplit("/", 1)[-1]: u for u in storage.list(f"gs://w/{V}/{RUN}/7-qc/preflight/")}
    assert {"manifest.json", "preflight.json", "rules.json", "cut.json"} <= set(files)
    summary = json.loads(storage.read_bytes(files["preflight.json"]))
    assert summary["result"] == result and summary["checks"] == {"rules": rules, "cut": cut}
    assert bool(summary["failed"]) == (result == "FAIL")


def test_final_qc_is_not_there_yet(tmp_path: Path) -> None:
    args = JobArgs(job=JobName.QC, video_id=V, run_id=RUN, phase=Phase.QC, work_prefix=f"gs://w/{V}/{RUN}")
    with pytest.raises(NotImplementedError):
        run_task(args, qc.work, storage=LocalStorage(tmp_path), status=MemoryStatus([RUN]), events=MemoryEvents(),
                 task=TaskEnv())  # fmt: skip
