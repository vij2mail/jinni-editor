"""The DEV runner wires the workflow to DEV, the reviewed decisions files and the laptop checks."""

from __future__ import annotations

import sys
from pathlib import Path

from shree_jobs.runtime import LocalStorage
from shree_orchestrator.jobs import CloudRunJobs

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dev"))
import orchestrate


def test_names_follow_the_existing_runs() -> None:
    assert orchestrate.run_id("Virgo", "50438455cd25495ebbaa22239500c9d6") == "dev-virgo-50438455"
    assert orchestrate.final_name("Virgo") == "Virgo-2027-HQ1080.mp4"


def test_build_targets_dev_with_the_checks(tmp_path: Path) -> None:
    flow = orchestrate.build(LocalStorage(tmp_path), original=None, name="Virgo", out_dir=tmp_path,
                             tasks=4, max_cost=2.0)  # fmt: skip
    assert isinstance(flow.jobs, CloudRunJobs) and flow.jobs.project == "jinni-editor-dev"
    assert flow.work_bucket == "gs://jinni-editor-dev-shree-work"
    assert flow.library_prefix == "gs://jinni-editor-dev-shree-library"
    assert [n for n, _ in flow.preflight] == ["rules", "cut"] and [n for n, _ in flow.qc] == ["qc"]
    assert flow.render_tasks == 4 and flow.max_cost_usd == 2.0
    # the reviewed decisions file, with the newest confirmed card-drawing review on top (Dec 31)
    assert flow.decisions.authority.folder == orchestrate.DECISIONS_DIR  # type: ignore[attr-defined]
    assert flow.decisions.reviews.project == "jinni-editor-dev"  # type: ignore[attr-defined]
    # QC never passes without the original recording to compare against
    result = flow.qc[0][1]("50438455cd25495ebbaa22239500c9d6", "dev-virgo-50438455")
    assert not result.passed and "--original" in result.summary


def test_cloud_smoke_names_a_new_run_and_uses_virgo() -> None:
    from datetime import UTC, datetime

    import cloud_smoke

    assert cloud_smoke.smoke_run_id(datetime(2026, 12, 25, 6, 5, tzinfo=UTC)) == "smoke-20261225-0605"
    assert cloud_smoke.VIRGO == ("50438455cd25495ebbaa22239500c9d6", "dev-virgo-50438455")
    assert cloud_smoke.SWEEP_JOB.endswith("/jinni-editor-dev/locations/us-central1/jobs/orchestrator-sweep")


def test_smoke_checks_and_retire(tmp_path: Path) -> None:
    import cloud_smoke
    from shree_contracts import OrchestrationState
    from shree_orchestrator.state import MemoryMirror

    class Doc:
        def __init__(self, d: dict) -> None:
            self.d = d

        def get(self):  # type: ignore[no-untyped-def]
            return self

        def to_dict(self) -> dict:
            return self.d

    class Db:
        def __init__(self, d: dict) -> None:
            self.d = d

        def collection(self, name: str):  # type: ignore[no-untyped-def]
            return self

        def document(self, run: str) -> Doc:
            return Doc(self.d)

    s = LocalStorage(tmp_path)
    v, run = "50438455cd25495ebbaa22239500c9d6", "smoke-20261225-0549"
    prefix = f"gs://jinni-editor-dev-shree-work/{v}/{run}"
    s.write_bytes(f"{prefix}/5-assets/manifest.json", b"{}")
    s.write_bytes(f"{prefix}/5-assets/attempt-1.orchestrator.json", b"{}")
    s.write_bytes(f"{prefix}/5-assets/attempt-1.execution.json", b"{}")
    db = Db({"state": "waiting", "step": "preflight", "cloud": True})
    old = cloud_smoke.checks(s, db, v, run, [])  # a run from before the ledger kept run ids
    assert [ok for _, ok, _ in old] == [True] * 6 + [None]
    new = cloud_smoke.checks(s, db, v, run, [{"job": "assets", "handled": "advanced"}])
    assert all(ok for _, ok, _ in new)
    twice = cloud_smoke.checks(s, db, v, run, [{"job": "assets", "handled": "advanced"}] * 2)
    assert twice[-1][1] is False
    mirror = MemoryMirror()
    mirror.activate(v, run)
    assert orchestrate.retire(v, run, "cloud smoke test", storage=s, mirror=mirror) == 0
    doc = mirror.docs[run]
    assert doc.state is OrchestrationState.RETIRED and doc.cloud and not doc.active
    assert s.stat(f"{prefix}/retired.json") is not None
    assert orchestrate.retire(v, run, "again", storage=s, mirror=mirror) == 0  # idempotent, marker kept
