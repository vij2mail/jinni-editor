# ruff: noqa: E501
"""whisper_parity.py: two new runs from a finished intake, analysis only, compared byte for byte."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from shree_jobs.runtime import LocalStorage
from shree_orchestrator.local import LocalJobs

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dev"))
import orchestrate
import whisper_parity
from dev_run import WORK

VIDEO = "fd8bc9bdad744be4b90b29f5220e784a"


class Mirror:
    def __init__(self) -> None:
        self.docs: list[Any] = []

    def put(self, doc: Any) -> None:
        self.docs.append(doc)


def test_parity_runs_analysis_twice_and_compares(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path / "gcs")
    jobs = LocalJobs(storage)
    src = orchestrate.build(
        storage, original=None, name="", out_dir=tmp_path, tasks=2, max_cost=None, jobs=jobs
    )
    src.run(VIDEO, "dev-gemini-01", through="intake")
    before = sorted(storage.list(f"{WORK}/{VIDEO}/dev-gemini-01/"))

    rc = whisper_parity.main([VIDEO, "--tasks", "3", "--out-dir", str(tmp_path)], storage=storage, jobs=jobs,
                             mirror=Mirror())  # fmt: skip
    assert rc == 0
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
