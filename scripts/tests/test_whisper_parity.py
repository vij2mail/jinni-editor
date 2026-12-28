# ruff: noqa: E501
"""whisper_parity.py: two new runs from a finished intake, analysis only, compared byte for byte."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from shree_jobs.runtime import LocalStorage
from shree_orchestrator.local import LocalJobs

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dev"))
import orchestrate
import whisper_parity
from dev_run import WORK

VIDEO = "fd8bc9bdad744be4b90b29f5220e784a"


class Mirror:
    def __init__(self, cloud: tuple[str, ...] = ()) -> None:
        self.docs: list[Any] = []
        self.cloud = cloud

    def put(self, doc: Any) -> None:
        self.docs.append(doc)

    def is_cloud(self, run: str) -> bool:
        return run in self.cloud


class Runs:
    """runs/{run} documents; records when each was created (before or after the first job started)."""

    def __init__(self, jobs: Any, create: bool = True) -> None:
        self.jobs, self.make, self.docs, self.jobs_started_at_create = jobs, create, set(), []

    def create(self, video: str, run: str) -> None:
        self.jobs_started_at_create.append(len(self.jobs.calls))
        if self.make:
            self.docs.add(run)

    def exists(self, run: str) -> bool:
        return run in self.docs


def _source(tmp_path: Path) -> tuple[LocalStorage, LocalJobs]:
    storage = LocalStorage(tmp_path / "gcs")
    jobs = LocalJobs(storage)
    src = orchestrate.build(
        storage, original=None, name="", out_dir=tmp_path, tasks=2, max_cost=None, jobs=jobs
    )
    src.run(VIDEO, "dev-gemini-01", through="intake")
    jobs.calls.clear()
    return storage, jobs


def test_parity_runs_analysis_twice_and_compares(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path / "gcs")
    jobs = LocalJobs(storage)
    src = orchestrate.build(
        storage, original=None, name="", out_dir=tmp_path, tasks=2, max_cost=None, jobs=jobs
    )
    src.run(VIDEO, "dev-gemini-01", through="intake")
    before = sorted(storage.list(f"{WORK}/{VIDEO}/dev-gemini-01/"))

    runs = Runs(jobs)
    n_before = len(jobs.calls)
    rc = whisper_parity.main([VIDEO, "--tasks", "3", "--out-dir", str(tmp_path)], storage=storage, jobs=jobs,
                             mirror=Mirror(), runs=runs)  # fmt: skip
    assert rc == 0
    # both runs/ documents created the canonical way, before any job was started
    assert len(runs.docs) == 2 and runs.jobs_started_at_create == [n_before, n_before]
    report = json.loads(next(tmp_path.glob("whisper-parity-*.json")).read_text())
    assert report["verdict"] == "PASS" and report["runs"]["source"] == "dev-gemini-01"
    assert set(report["single_vs_parallel"].values()) == {"identical"}
    assert (
        report["numbers"]["single"]["whisper_tasks"] == 1
        and report["numbers"]["parallel"]["whisper_tasks"] == 3
    )
    assert (
        report["numbers"]["single"]["paid_api_usd"] == report["numbers"]["parallel"]["paid_api_usd"]
    )  # counted once each
    stages = [(a.stage, a.task_count) for a in jobs.calls if a.job.value == "analyze"]
    assert sorted(stages, key=str) == sorted([(None, 1), ("whisper", 3), (None, 1)], key=str)
    for run in (report["runs"]["single"], report["runs"]["parallel"]):
        assert storage.stat(f"{WORK}/{VIDEO}/{run}/retired.json") is not None  # never advanced again
    assert sorted(storage.list(f"{WORK}/{VIDEO}/dev-gemini-01/")) == before  # the source run is only read


def test_check_only_flags_a_difference(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path / "gcs")
    jobs = LocalJobs(storage)
    flow = orchestrate.build(
        storage, original=None, name="", out_dir=tmp_path, tasks=2, max_cost=None, jobs=jobs
    )
    flow.run(VIDEO, "run-aaaa", through="analysis")
    flow.analyze_tasks = 2
    flow.run(VIDEO, "run-bbbb", through="analysis")
    m = json.loads(storage.read_bytes(f"{WORK}/{VIDEO}/run-bbbb/2-analysis/manifest.json"))
    whisper = next(o["uri"] for o in m["outputs"] if o["uri"].endswith("/whisper.json"))
    storage.path(whisper).write_text("[1]")  # a different decode
    rc = whisper_parity.main([VIDEO, "--check-only", "--single", "run-aaaa", "--parallel", "run-bbbb", "--out-dir", str(tmp_path)],
                             storage=storage)  # fmt: skip
    assert rc == 1
    report = json.loads(next(tmp_path.glob("whisper-parity-*.json")).read_text())
    assert report["single_vs_parallel"]["whisper.json"] == "DIFFERENT" and report["verdict"] == "FAIL"


def test_a_run_document_that_cannot_be_created_stops_before_anything_is_paid(tmp_path: Path) -> None:
    storage, jobs = _source(tmp_path)
    with pytest.raises(SystemExit, match="not found after creating it"):
        whisper_parity.main([VIDEO, "--tasks", "4", "--out-dir", str(tmp_path)], storage=storage, jobs=jobs,
                            mirror=Mirror(), runs=Runs(jobs, create=False))  # fmt: skip
    assert jobs.calls == []  # no Cloud Run execution started


def test_a_run_in_the_cloud_flow_is_refused_before_anything_is_paid(tmp_path: Path) -> None:
    """A parity run must never be driven by callback-api's full workflow (assets, render, ...)."""
    storage, jobs = _source(tmp_path)

    class CloudMirror(Mirror):
        def is_cloud(self, run: str) -> bool:
            return run.startswith("parity-")

    with pytest.raises(SystemExit, match="handed to the cloud flow"):
        whisper_parity.main([VIDEO, "--tasks", "4", "--out-dir", str(tmp_path)], storage=storage, jobs=jobs,
                            mirror=CloudMirror(), runs=Runs(jobs))  # fmt: skip
    assert jobs.calls == []


def test_failed_attempts_are_costed_and_the_verdict_fails(tmp_path: Path) -> None:
    """Dec 2026: the failed single-task analysis reported $0 (no manifest). Its spent-task records count."""
    storage, _ = _source(tmp_path)
    for run in ("parity-x1", "parity-x4"):
        for a in (0, 1):
            storage.write_bytes(f"{WORK}/{VIDEO}/{run}/2-analysis/attempt-1.spent-task-000.{a}.json",
                                json.dumps({"job": "analyze", "task_index": 0, "task_attempt": a, "seconds": 100.0,
                                            "error": "RunDocMissingError: ...", "permanent": True}).encode(), "application/json")  # fmt: skip
    rep = whisper_parity.check(storage, VIDEO, "parity-x1", "parity-x4", None)
    n = rep["numbers"]["single"]
    assert not n["complete"] and n["failed_attempts"] == 2 and n["failed_task_seconds"] == 200.0
    assert n["cost_usd"] == pytest.approx(200 * (4 * 0.000018 + 8 * 0.000002), abs=1e-4) and n["cost_usd"] > 0
    assert rep["verdict"] == "FAIL"
