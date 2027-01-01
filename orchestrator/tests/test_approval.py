# ruff: noqa: E501
"""The final approval node (M5-03) and delivery (M5-05) on the jobs' real runtime (LocalStorage, create-only)
and the Firestore classes on the fake client: approve -> delivered (verified, create-only, idempotent,
conflicts refused), stale reviews ignored, reject stops with notes, reprocess forks a NEW run, holds and a
failed or ACCEPTED QC block an approval, and there is no publish or delete path."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from shree_contracts import JobName, OrchestrationState, Phase, PhaseManifest, ReviewAction, ReviewDoc
from shree_jobs.runtime import LocalStorage
from shree_orchestrator import approval as approval_mod
from shree_orchestrator import delivery as delivery_mod
from shree_orchestrator.approval import ApprovalNode, FirestoreReviews, reprocess_run_id
from shree_orchestrator.budget import PHASE_ESTIMATE_USD, budget_refusal, reprocess_estimate
from shree_orchestrator.delivery import output_uris
from shree_orchestrator.fakes import Client
from shree_orchestrator.fork import ForkError, fork_run
from shree_orchestrator.host import Host
from shree_orchestrator.layout import manifest_uri
from shree_orchestrator.local import DEMO_VIDEO, LocalJobs, StaticDecisions, demo_decisions
from shree_orchestrator.state import FirestoreLedger, FirestoreMirror, doc_for
from shree_orchestrator.workflow import Advance, GateResult, Outcome, Workflow

V, RUN = DEMO_VIDEO, "auto-approval-01"
WORK, RAW, OUT = "gs://t-shree-work", "gs://t-shree-raw", "gs://t-shree-output"
PREFIX = f"{WORK}/{V}/{RUN}"
T0 = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
RENDER_BYTES = b"final"  # what LocalJobs' final render writes
RENDER_SHA = hashlib.sha256(RENDER_BYTES).hexdigest()


class World:
    def __init__(self, tmp: Path, **jobs_kw: Any) -> None:
        self.storage = LocalStorage(tmp)
        self.jobs = LocalJobs(self.storage, **jobs_kw)
        self.db = Client()
        self.mirror = FirestoreMirror(self.db)
        self.board = FirestoreReviews(self.db, mirror=self.mirror)
        self.logs: list[str] = []
        self.node = ApprovalNode(self.board, OUT, log=self.logs.append, now=lambda: T0)
        self.flow = Workflow(
            self.storage, self.jobs, StaticDecisions(demo_decisions()), work_bucket=WORK, raw_bucket=RAW,
            preflight=[("rules", lambda v, r: GateResult(True, "ok")), ("cut", lambda v, r: GateResult(True, "ok"))],
            qc=[("qc", lambda v, r: GateResult(True, "ok"))], render_tasks=2, approval=self.node,
            log=self.logs.append,
        )  # fmt: skip
        self.db.collection("videos").document(V).set(
            {
                "video_id": V,
                "source_uri": f"{RAW}/{V}/x.mov",
                "source_sha256": "b" * 64,
                "status": "running",
                "current_run": RUN,
                "created_at": T0,
                "updated_at": T0,
            }
        )
        self.db.collection("runs").document(RUN).set({"run_id": RUN, "video_id": V, "created_at": T0})

    def render_to_approval(self, run: str = RUN) -> Advance:
        report = self.flow.run(V, run, sleep=lambda s: None)
        assert report.outcome is Outcome.AWAITING_APPROVAL, report.to_dict()
        return self.flow.advance(V, run)

    def review(
        self, action: str, *, minutes: int = 0, sha: str = RENDER_SHA, run: str = RUN, **kw: Any
    ) -> ReviewDoc:
        at = T0 + timedelta(minutes=minutes)
        doc = ReviewDoc(review_id=f"{run}.{at:%Y%m%dT%H%M%S}.{action}", video_id=V, run_id=run,
                        action=ReviewAction(action), reviewer="owner@example.com",
                        render_uri=f"{WORK}/{V}/{run}/6-render/attempt-1.0/{V}_edited.mp4" if sha else None,
                        render_sha256=sha,
                        qc_result=kw.pop("qc_result", "PASS"), at=at, **kw)  # fmt: skip
        self.db.collection("reviews").document(doc.review_id).create(doc.model_dump(mode="python"))
        return doc

    def put(self, uri: str, data: bytes | dict[str, Any]) -> None:
        self.storage.write_bytes(uri, data if isinstance(data, bytes) else json.dumps(data).encode())

    def files(self, prefix: str) -> list[str]:
        return self.storage.list(prefix)


def outcome(w: World, review: ReviewDoc, run: str = RUN) -> dict[str, Any]:
    """The review's one recorded outcome (work bucket), which Firestore review_actions mirrors."""
    rec: dict[str, Any] = json.loads(
        w.storage.read_bytes(f"{WORK}/{V}/{run}/approval/reviews/{review.review_id}.json")
    )
    fs = w.db.collection("review_actions").document(review.review_id).get().to_dict()
    assert fs["outcome"] == rec["outcome"] and fs["run_id"] == run
    return rec


# ---- approve -> delivered -----------------------------------------------------------------------------
def test_approve_delivers_the_exact_bytes_create_only_and_records_it(tmp_path: Path) -> None:
    w = World(tmp_path)
    waiting = w.render_to_approval()
    assert waiting.outcome is Outcome.AWAITING_APPROVAL and waiting.step == "approval"
    assert doc_for(V, RUN, waiting).active  # the sweep keeps looking for a review
    assert not w.files(OUT)

    review = w.review("approve", notes="lovely")
    a = w.flow.advance(V, RUN)
    assert a.outcome is Outcome.DELIVERED and a.delivery is not None
    video_uri, report_uri = output_uris(OUT, V, RUN)
    assert video_uri == f"{OUT}/{V}/completed/{V}_{RUN}_edited.mp4"
    assert w.storage.read_bytes(video_uri) == RENDER_BYTES  # byte for byte
    assert (
        a.delivery.uri == video_uri
        and a.delivery.sha256 == RENDER_SHA
        and a.delivery.report_uri == report_uri
    )
    assert a.delivery.review_id == review.review_id and a.delivery.approved_by == "owner@example.com"
    report = json.loads(w.storage.read_bytes(report_uri))
    assert report["render"]["sha256"] == RENDER_SHA and report["approval"]["review_id"] == review.review_id
    assert report["final_qc"] == "PASS" and report["render_report"]["nb_frames"] == 27293
    assert report["cost"]["api_usd"] == pytest.approx(0.15) and report["delivered_as"] == video_uri
    assert sorted(w.files(OUT)) == sorted([video_uri, report_uri])  # nothing else in the output bucket
    approved = json.loads(w.storage.read_bytes(f"{PREFIX}/approval/approved.json"))
    assert approved["review_id"] == review.review_id and approved["render_sha256"] == RENDER_SHA
    assert w.storage.stat(f"{PREFIX}/delivery/delivered.json") is not None

    # the mirror: run delivered (inactive), the video delivered with where it went
    w.mirror.put(doc_for(V, RUN, a))
    doc = w.mirror.col.store[RUN]
    assert doc["state"] == OrchestrationState.DELIVERED and doc["active"] is False
    video = w.db.collection("videos").document(V).get().to_dict()
    assert video["status"] == "delivered" and video["delivery"]["uri"] == video_uri
    assert video["delivery"]["sha256"] == RENDER_SHA


def test_delivery_is_idempotent_on_resume(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    w.review("approve")
    first = w.flow.advance(V, RUN)
    before = {u: w.storage.read_bytes(u) for u in w.files(OUT)}
    again = w.flow.advance(V, RUN)
    assert again.outcome is Outcome.DELIVERED and again.delivery == first.delivery
    # a crash after the copy, before the record: the same bytes already there count as delivered
    (tmp_path / "t-shree-work" / V / RUN / "delivery" / "delivered.json").unlink()
    resumed = w.flow.advance(V, RUN)
    assert resumed.outcome is Outcome.DELIVERED
    assert {u: w.storage.read_bytes(u) for u in w.files(OUT)} == before
    # a later review changes nothing once approved (approved outputs are never replaced)
    w.review("reject", minutes=5, notes="changed my mind")
    assert w.flow.advance(V, RUN).outcome is Outcome.DELIVERED


def test_other_bytes_at_the_destination_are_refused_never_overwritten(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    video_uri, _ = output_uris(OUT, V, RUN)
    w.put(video_uri, b"an older, different file")
    w.review("approve")
    a = w.flow.advance(V, RUN)
    assert a.outcome is Outcome.FAILED and a.step == "delivery" and "permanent" in (a.detail or "")
    assert "never overwritten" in (a.detail or "")
    assert w.storage.read_bytes(video_uri) == b"an older, different file"
    assert w.storage.stat(f"{PREFIX}/delivery/delivered.json") is None
    assert not doc_for(V, RUN, a).active


def test_a_source_that_is_not_the_approved_file_is_not_delivered(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    w.review("approve")
    render = next(u for u in w.files(f"{PREFIX}/6-render/") if u.endswith("_edited.mp4"))
    p = tmp_path / render[5:]
    p.chmod(0o644)
    p.write_bytes(b"tampered")  # cannot happen through create-only writes; delivery checks anyway
    a = w.flow.advance(V, RUN)
    assert a.outcome is Outcome.FAILED and "not the approved" in (a.detail or "")
    assert not w.files(OUT)


def test_a_transient_delivery_error_leaves_the_run_approved_and_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    w.review("approve")
    real = delivery_mod.copy_verified
    calls = {"n": 0}

    def flaky(*args: Any, **kw: Any) -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("503 from storage")
        return real(*args, **kw)

    monkeypatch.setattr(delivery_mod, "copy_verified", flaky)
    a = w.flow.advance(V, RUN)
    assert a.outcome is Outcome.APPROVED and "retried by the sweep" in (a.detail or "")
    assert doc_for(V, RUN, a).active
    assert w.flow.advance(V, RUN).outcome is Outcome.DELIVERED


# ---- which review counts ------------------------------------------------------------------------------
def test_reviews_of_another_render_are_ignored(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    w.review("approve", sha="c" * 64)  # an approval of an earlier render
    a = w.flow.advance(V, RUN)
    assert a.outcome is Outcome.AWAITING_APPROVAL and "1 review(s) of another render ignored" in (
        a.detail or ""
    )
    assert not w.files(OUT) and w.storage.stat(f"{PREFIX}/approval/approved.json") is None
    # reviews of another run are not this run's either
    w.review("approve", run="auto-other-run-02")
    assert w.flow.advance(V, RUN).outcome is Outcome.AWAITING_APPROVAL


def test_the_newest_review_of_this_render_counts(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    w.review("approve", minutes=0)
    w.review("reject", minutes=3, notes="music too loud at 2:10")
    a = w.flow.advance(V, RUN)
    assert a.outcome is Outcome.REJECTED and not w.files(OUT)


# ---- reject -------------------------------------------------------------------------------------------
def test_reject_records_the_notes_and_stops(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    review = w.review("reject", notes="B-roll over the card reveal at 4:10")
    a = w.flow.advance(V, RUN)
    assert a.outcome is Outcome.REJECTED and "B-roll over the card reveal at 4:10" in (a.detail or "")
    rec = outcome(w, review)
    assert (
        rec["outcome"] == "rejected"
        and rec["notes"] == "B-roll over the card reveal at 4:10"
        and rec["reviewer"] == "owner@example.com"
    )
    doc = doc_for(V, RUN, a)
    assert doc.state is OrchestrationState.REJECTED and not doc.active  # stopped: the sweep leaves it
    w.mirror.put(doc)
    video = w.db.collection("videos").document(V).get().to_dict()
    assert video["status"] == "rejected" and "4:10" in video["status_detail"]
    assert not w.files(OUT)
    n = len(w.jobs.calls)
    assert w.flow.advance(V, RUN).outcome is Outcome.REJECTED and len(w.jobs.calls) == n  # nothing re-runs


# ---- reprocess ----------------------------------------------------------------------------------------
def test_reprocess_forks_a_new_run_at_the_chosen_phase(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    review = w.review(
        "reprocess", notes="redo the subtitles", reprocess_from=Phase.ASSETS, reprocess_confirmed=True
    )
    a = w.flow.advance(V, RUN)
    new = reprocess_run_id(RUN, review.review_id)
    assert a.outcome is Outcome.REPROCESSED and new in (a.detail or "") and "5-assets" in (a.detail or "")
    assert len(new) <= 64 and new.startswith(RUN + "-rp-")
    new_prefix = f"{WORK}/{V}/{new}"
    for phase in (Phase.INTAKE, Phase.ANALYSIS, Phase.DECISIONS):  # reused: new manifests, same files
        old = PhaseManifest.model_validate_json(w.storage.read_bytes(manifest_uri(PREFIX, phase)))
        m = PhaseManifest.model_validate_json(w.storage.read_bytes(manifest_uri(new_prefix, phase)))
        assert m.run_id == new and m.outputs == old.outputs and m.attempt.startswith(f"fork:{RUN}:")
    for phase in (Phase.ASSETS, Phase.RENDER, Phase.QC):  # start empty in the new run
        assert w.storage.stat(manifest_uri(new_prefix, phase)) is None
    # Firestore: the new run exists, is handed to the cloud flow, and is the video's current run
    assert w.db.collection("runs").document(new).get().to_dict()["video_id"] == V
    assert w.mirror.is_cloud(new) and (V, new) in w.mirror.active()
    video = w.db.collection("videos").document(V).get().to_dict()
    assert video["current_run"] == new and video["status"] == "queued"
    # the old run: inactive, its render and folder untouched; the old run's state no longer speaks for the video
    w.mirror.put(doc_for(V, RUN, a))
    assert w.mirror.col.store[RUN]["active"] is False
    assert w.db.collection("videos").document(V).get().to_dict()["current_run"] == new
    rec = outcome(w, review)
    assert rec["outcome"] == "reprocessed" and rec["new_run"] == new and rec["start"] == "5-assets"
    assert (
        w.db.collection("review_actions").document(review.review_id).get().to_dict()["outcome"]
        == "reprocessed"
    )
    # idempotent: advancing the old run again forks nothing new
    assert w.flow.advance(V, RUN).outcome is Outcome.REPROCESSED
    assert len([u for u in w.db.collection("runs").store if u.startswith(RUN + "-rp-")]) == 1

    # the new run continues at assets; the reused phases cost it nothing and run no job
    n = len(w.jobs.calls)
    report = w.flow.run(V, new, sleep=lambda s: None)
    assert report.outcome is Outcome.AWAITING_APPROVAL
    assert next(c.job for c in w.jobs.calls[n:]) is JobName.ASSETS
    assert JobName.INTAKE not in [c.job for c in w.jobs.calls[n:]] and JobName.ANALYZE not in [
        c.job for c in w.jobs.calls[n:]
    ]
    assert report.api_usd == 0  # transcribe.so is not paid again


def test_reprocess_without_a_start_phase_or_confirmation_is_refused_and_recorded(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    first = w.review("reprocess", notes="something is off")
    a = w.flow.advance(V, RUN)
    assert a.outcome is Outcome.AWAITING_APPROVAL and "no start phase" in (a.detail or "")
    assert outcome(w, first)["outcome"] == "refused"
    second = w.review("reprocess", minutes=1, notes="redo B-roll", reprocess_from=Phase.DECISIONS)
    a = w.flow.advance(V, RUN)
    assert "not confirmed" in (a.detail or "") and outcome(w, second)["outcome"] == "refused"
    assert list(w.db.collection("runs").store) == [RUN]  # no new run


def test_fork_rules(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    with pytest.raises(ForkError):
        fork_run(w.storage, WORK, V, RUN, RUN, Phase.ASSETS)
    with pytest.raises(ForkError):
        fork_run(w.storage, WORK, V, RUN, "auto-new-run-1", Phase.QC)
    with pytest.raises(ForkError):
        fork_run(w.storage, WORK, V, "auto-missing-1", "auto-new-run-1", Phase.ANALYSIS)
    assert len(fork_run(w.storage, WORK, V, RUN, "auto-new-run-1", Phase.DECISIONS)) == 2
    assert fork_run(w.storage, WORK, V, RUN, "auto-new-run-1", Phase.DECISIONS) == []  # idempotent
    # a new run whose analysis lists other files is refused, never replaced
    other = PhaseManifest.model_validate_json(w.storage.read_bytes(manifest_uri(PREFIX, Phase.INTAKE)))
    w.put(manifest_uri(f"{WORK}/{V}/auto-new-run-2", Phase.INTAKE),
          other.model_copy(update={"outputs": []}).model_dump(mode="json"))  # fmt: skip
    with pytest.raises(ForkError):
        fork_run(w.storage, WORK, V, RUN, "auto-new-run-2", Phase.ANALYSIS)


# ---- owner rules: QC and holds (defence in depth) -----------------------------------------------------
def _qc_report(w: World, result: str) -> None:
    uri = f"{PREFIX}/7-qc/attempt-9.0/qc_report.json"
    data = json.dumps({"result": result, "checks": []}).encode()
    w.put(uri, data)
    m = PhaseManifest(video_id=V, run_id=RUN, phase=Phase.QC, job=JobName.QC, attempt="9.0", seconds=1,
                      outputs=[{"uri": uri, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}],
                      finished_at=T0)  # fmt: skip
    w.put(manifest_uri(PREFIX, Phase.QC), m.model_dump(mode="json"))


@pytest.mark.parametrize("result", ["FAIL", "ACCEPTED"])
def test_a_failed_or_accepted_qc_blocks_an_approve_review(tmp_path: Path, result: str) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    _qc_report(w, result)
    review = w.review("approve")
    a = w.flow.advance(V, RUN)
    assert a.outcome is Outcome.AWAITING_APPROVAL and f"final QC is {result}" in (a.detail or "")
    assert w.storage.stat(f"{PREFIX}/approval/approved.json") is None and not w.files(OUT)
    assert (
        outcome(w, review)["outcome"] == "refused" and f"final QC is {result}" in outcome(w, review)["detail"]
    )


def test_warn_qc_may_be_approved(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    _qc_report(w, "WARN")
    w.review("approve", qc_result="WARN")
    assert w.flow.advance(V, RUN).outcome is Outcome.DELIVERED


@pytest.mark.parametrize(
    "hold",
    [
        "6-render/attempt-1.audio-held-task-000.json",
        "5-assets/attempt-1.timing-held-task-000.json",
        "6-render/shimmer/attempt-1.audio-held-task-001.json",
    ],
)
def test_an_unresolved_hold_blocks_an_approve_review(tmp_path: Path, hold: str) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    w.put(f"{PREFIX}/{hold}", {"qc": {"problems": ["residual -21 dB at 3:10"]}})
    w.review("approve")
    a = w.flow.advance(V, RUN)
    assert (
        a.outcome is Outcome.AWAITING_APPROVAL
        and f"unresolved {'timing' if 'timing' in hold else 'audio'} hold" in (a.detail or "")
    )
    assert not w.files(OUT)


def test_a_hold_resolved_by_a_later_attempt_does_not_block(tmp_path: Path) -> None:
    w = World(tmp_path, fail={(JobName.ASSETS, None): 1})  # assets attempt 1 fails, attempt 2 finishes
    w.render_to_approval()
    assert PhaseManifest.model_validate_json(
        w.storage.read_bytes(manifest_uri(PREFIX, Phase.ASSETS))
    ).attempt.startswith("2.")
    w.put(f"{PREFIX}/5-assets/attempt-1.timing-held-task-000.json", {"held": []})  # held at attempt 1
    w.review("approve")
    assert w.flow.advance(V, RUN).outcome is Outcome.DELIVERED


# ---- the cloud flow end to end (ADK host, Firestore mirror) -------------------------------------------
def test_the_sweep_picks_up_an_approval_and_delivers(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    host = Host(w.flow, w.mirror, FirestoreLedger(w.db))

    async def scenario() -> None:
        await host.start(V, RUN)
        assert w.mirror.col.store[RUN]["state"] == OrchestrationState.AWAITING_APPROVAL
        assert (V, RUN) in w.mirror.active()  # the sweep looks again
        assert (await host.sweep())[RUN] == "awaiting_approval"
        w.review("approve")
        assert (await host.sweep())[RUN] == "delivered"
        assert w.mirror.active() == []

    asyncio.run(scenario())
    video = w.db.collection("videos").document(V).get().to_dict()
    assert video["status"] == "delivered" and video["delivery"]["uri"] == output_uris(OUT, V, RUN)[0]


def test_without_the_node_the_run_stops_at_awaiting_approval(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.flow.approval = None
    w.review("approve")
    a = w.flow.run(V, RUN, sleep=lambda s: None)
    assert a.outcome is Outcome.AWAITING_APPROVAL and not w.files(OUT)
    assert not doc_for(V, RUN, Advance(Outcome.AWAITING_APPROVAL)).active


# ---- no publish or delete path ------------------------------------------------------------------------
def test_no_publish_or_delete_path_exists() -> None:
    """No name or attribute in the approval and delivery code publishes, changes access or deletes."""
    import ast

    forbidden = {"make_public", "acl", "default_object_acl", "iam_policy", "set_iam_policy", "delete",
                 "delete_blob", "delete_blobs", "publish", "upload"}  # fmt: skip
    for mod in (approval_mod, delivery_mod):
        tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
        names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        names |= {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        assert not names & forbidden, f"{mod.__name__}: {names & forbidden}"
        assert not any("youtube" in n.lower() for n in names)


def test_gcs_copy_is_server_side_and_create_only() -> None:
    from google.api_core.exceptions import PreconditionFailed
    from shree_orchestrator.gcs import GcsStore

    calls: list[dict[str, Any]] = []

    class Blob:
        def __init__(self, bucket: str, name: str) -> None:
            self.bucket, self.name = bucket, name

        def rewrite(
            self, source: Blob, token: str | None = None, if_generation_match: int | None = None
        ) -> tuple[str | None, int, int]:
            calls.append({"dst": f"{self.bucket}/{self.name}", "src": f"{source.bucket}/{source.name}",
                          "token": token, "if_generation_match": if_generation_match})  # fmt: skip
            if self.name == "exists.mp4":
                raise PreconditionFailed("exists")
            return (None, 10, 10) if token else ("t1", 5, 10)

    class Bucket:
        def __init__(self, name: str) -> None:
            self.name = name

        def blob(self, name: str) -> Blob:
            return Blob(self.name, name)

    class FakeClient:
        def bucket(self, name: str) -> Bucket:
            return Bucket(name)

    store = GcsStore(FakeClient())
    st = store.copy("gs://w/v/r/6-render/a.mp4", "gs://o/v/completed/a.mp4")
    assert st.bytes == 10 and [c["token"] for c in calls] == [None, "t1"]
    assert all(c["if_generation_match"] == 0 for c in calls)
    with pytest.raises(FileExistsError):
        store.copy("gs://w/a.mp4", "gs://o/exists.mp4")


# ==== owner decisions of Dec 30 (16:13) ===============================================================
# reprocess of failed, held and rejected runs (confirmed, with notes, budget-checked, always a NEW run,
# acted on by the sweep without a laptop), rejected runs closed for good, one recorded outcome per review
def failed_world(tmp: Path, held: bool = False) -> World:
    """A run stopped by a deterministic assets failure (a timing hold when ``held``), before any render."""
    w = World(tmp, permanent={(JobName.ASSETS, None)})
    report = w.flow.run(V, RUN, sleep=lambda s: None)
    assert report.outcome is Outcome.FAILED and report.failed_step == "assets"
    if held:
        w.put(
            f"{PREFIX}/5-assets/attempt-1.timing-held-task-000.json", {"held": [{"start": 70.1, "end": 70.2}]}
        )
    return w


# ---- reprocess of failed / held / rejected runs -------------------------------------------------------
@pytest.mark.parametrize("held", [False, True])
def test_a_failed_or_held_run_can_be_reprocessed_into_a_new_run(tmp_path: Path, held: bool) -> None:
    w = failed_world(tmp_path, held)
    approve = w.review(
        "reprocess", sha=None, notes="x", reprocess_from=Phase.DECISIONS, reprocess_confirmed=True
    )
    a = w.flow.advance(V, RUN)
    new = reprocess_run_id(RUN, approve.review_id)
    assert a.outcome is Outcome.REPROCESSED and new in (a.detail or "")
    assert w.storage.stat(f"{w.flow.work_bucket}/{V}/{new}/2-analysis/manifest.json") is not None
    assert w.storage.stat(f"{w.flow.work_bucket}/{V}/{new}/4-decisions/manifest.json") is None
    assert w.db.collection("videos").document(V).get().to_dict()["current_run"] == new
    # the old run's failure records are untouched
    assert any(".failed-task-" in u for u in w.files(f"{PREFIX}/5-assets/"))


def test_an_approve_on_a_failed_run_is_refused_and_recorded(tmp_path: Path) -> None:
    w = failed_world(tmp_path, held=True)
    review = w.review("approve", sha="c" * 64)  # stale (no render) -> ignored
    a = w.flow.advance(V, RUN)
    assert a.outcome is Outcome.FAILED and outcome(w, review)["outcome"] == "ignored"
    assert w.storage.stat(f"{PREFIX}/approval/approved.json") is None and not w.files(OUT)


def test_the_sweep_acts_on_a_reprocess_of_a_failed_run_without_a_laptop(tmp_path: Path) -> None:
    w = World(tmp_path, permanent={(JobName.ASSETS, None)})
    host = Host(w.flow, w.mirror, FirestoreLedger(w.db))

    async def scenario() -> None:
        await host.start(V, RUN)
        while w.mirror.state(RUN) is OrchestrationState.RUNNING:
            await host.sweep()
        assert w.mirror.state(RUN) is OrchestrationState.FAILED and (V, RUN) not in w.mirror.active()
        assert await host.sweep() == {}  # a failed run without reviews is left alone
        review = w.review("reprocess", sha=None, notes="retimed words.json", reprocess_from=Phase.ASSETS,
                          reprocess_confirmed=True)  # fmt: skip
        assert (await host.sweep())[RUN] == "reprocessed"
        new = reprocess_run_id(RUN, review.review_id)
        assert w.mirror.state(RUN) is OrchestrationState.REPROCESSED and (V, new) in w.mirror.active()
        assert RUN not in await host.sweep()  # handled: not looked at again
        assert outcome(w, review)["outcome"] == "reprocessed"

    asyncio.run(scenario())


def test_a_laptop_run_is_never_touched_by_the_review_sweep(tmp_path: Path) -> None:
    w = failed_world(tmp_path)  # run on the laptop: never handed to the cloud flow
    host = Host(w.flow, w.mirror, FirestoreLedger(w.db))
    w.review("reprocess", sha=None, notes="x", reprocess_from=Phase.ASSETS, reprocess_confirmed=True)
    assert asyncio.run(host.sweep()) == {}
    assert list(w.db.collection("runs").store) == [RUN]


# ---- rejected runs stay closed ------------------------------------------------------------------------
def test_a_rejected_run_is_never_approved_even_after_a_resume(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    reject = w.review("reject", notes="wrong card text at 3:02")
    late = w.review("approve", minutes=10, notes="looks fine now")  # newer than the reject
    a = w.flow.advance(V, RUN)
    assert a.outcome is Outcome.REJECTED and "wrong card text" in (a.detail or "")
    assert outcome(w, reject)["outcome"] == "rejected"
    rec = outcome(w, late)
    assert rec["outcome"] == "refused" and "closed" in rec["detail"]
    for manual in (False, True):  # the sweep and a person's resume alike
        assert w.flow.advance(V, RUN, manual=manual).outcome is Outcome.REJECTED
    assert w.storage.stat(f"{PREFIX}/approval/approved.json") is None and not w.files(OUT)


def test_a_late_approve_on_a_rejected_cloud_run_is_recorded_by_the_sweep(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    host = Host(w.flow, w.mirror, FirestoreLedger(w.db))

    async def scenario() -> None:
        await host.start(V, RUN)
        w.review("reject", notes="music too loud")
        assert (await host.sweep())[RUN] == "rejected"
        assert w.mirror.state(RUN) is OrchestrationState.REJECTED and (V, RUN) not in w.mirror.active()
        late = w.review("approve", minutes=30)
        assert (await host.sweep())[RUN] == "rejected"
        assert outcome(w, late)["outcome"] == "refused"
        assert await host.sweep() == {}

    asyncio.run(scenario())
    assert not w.files(OUT)


def test_only_a_reprocess_moves_on_from_a_reject(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    w.review("reject", notes="redo the B-roll")
    rp = w.review("reprocess", minutes=2, notes="B-roll from the new library", reprocess_from=Phase.DECISIONS,
                  reprocess_confirmed=True)  # fmt: skip
    a = w.flow.advance(V, RUN)
    assert a.outcome is Outcome.REPROCESSED and reprocess_run_id(RUN, rp.review_id) in (a.detail or "")
    assert not w.files(OUT)


# ---- budget -------------------------------------------------------------------------------------------
def test_the_estimate_is_the_old_runs_cost_or_the_dev_figure_whichever_is_larger(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    est = reprocess_estimate(w.storage, PREFIX, Phase.ANALYSIS)
    assert list(est.phases) == ["2-analysis", "4-decisions", "5-assets", "6-render", "7-qc"]
    assert est.phases["6-render"] == PHASE_ESTIMATE_USD[Phase.RENDER]  # the stub render cost ~nothing
    assert est.usd == pytest.approx(sum(est.phases.values()), abs=0.01)
    assert reprocess_estimate(w.storage, PREFIX, Phase.RENDER).usd < est.usd


def test_a_reprocess_over_the_per_run_cap_is_refused_with_the_estimate(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    w.flow.max_cost_usd = 1.0
    review = w.review("reprocess", notes="x", reprocess_from=Phase.RENDER, reprocess_confirmed=True)
    a = w.flow.advance(V, RUN)
    assert a.outcome is Outcome.AWAITING_APPROVAL and "per-run cap of $1.00" in (a.detail or "")
    rec = outcome(w, review)
    assert rec["outcome"] == "refused" and rec["estimate_usd"] == pytest.approx(3.25)
    assert list(w.db.collection("runs").store) == [RUN]  # nothing forked


def test_a_reprocess_over_the_videos_remaining_budget_is_refused(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    w.node.max_video_usd = 3.3  # $0.15+ already spent by this run: $3.25 does not fit
    review = w.review("reprocess", notes="x", reprocess_from=Phase.RENDER, reprocess_confirmed=True)
    a = w.flow.advance(V, RUN)
    assert "budget left" in (a.detail or "") and outcome(w, review)["outcome"] == "refused"
    assert budget_refusal(reprocess_estimate(w.storage, PREFIX, Phase.RENDER), 10.0, 0.0, 10.0) is None


# ---- audit history ------------------------------------------------------------------------------------
def test_every_review_gets_one_outcome_that_never_changes(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.render_to_approval()
    stale = w.review("approve", sha="d" * 64)
    old = w.review("approve", minutes=1)
    new = w.review("reject", minutes=2, notes="no")
    w.flow.advance(V, RUN)
    uris = sorted(w.files(f"{PREFIX}/approval/reviews/"))
    before = {u: w.storage.read_bytes(u) for u in uris}
    assert [outcome(w, r)["outcome"] for r in (stale, old, new)] == ["ignored", "refused", "rejected"]
    for _ in range(3):
        w.flow.advance(V, RUN, manual=True)
    assert {u: w.storage.read_bytes(u) for u in sorted(w.files(f"{PREFIX}/approval/reviews/"))} == before
    assert json.loads(before[uris[0]])["reviewer"] == "owner@example.com"


def test_a_card_drawing_reprocess_needs_a_confirmed_version_and_a_reader(tmp_path: Path) -> None:
    """Owner decision Dec 31, 2026 (19:54): "Save and reprocess" carries this run's decisions with the newest
    confirmed card-drawing version into the new run; without a reader or a version nothing is forked."""
    from shree_contracts import CardDrawingReview, EditDecisions
    from shree_orchestrator.card_drawing import MemoryCardDrawingReviews

    w = World(tmp_path)
    w.render_to_approval()
    kw: dict[str, Any] = {"notes": "card drawing changed", "reprocess_from": Phase.DECISIONS,
                          "reprocess_confirmed": True, "card_drawing_review": "x" * 12}  # fmt: skip
    first = w.review("reprocess", **kw)
    a = w.flow.advance(V, RUN)
    assert "cannot be read here" in (a.detail or "") and outcome(w, first)["outcome"] == "refused"
    w.node.card_drawing = MemoryCardDrawingReviews([])
    second = w.review("reprocess", minutes=1, **kw)
    a = w.flow.advance(V, RUN)
    assert (
        "no confirmed card-drawing version" in (a.detail or "") and outcome(w, second)["outcome"] == "refused"
    )
    assert list(w.db.collection("runs").store) == [RUN]  # no new run
    version = CardDrawingReview(
        review_id="v" * 12, video_id=V, run_id=RUN, source_sha256="0" * 64, spans=[], reading_start=15.0,
        reading_end=80.0, source="manual", confirmed=True, no_card_drawing_confirmed=True,
        reviewer="owner@example.com", notes="no card drawing here", at=T0,
    )  # fmt: skip
    w.node.card_drawing = MemoryCardDrawingReviews([version])
    old = w.storage.read_bytes(f"{PREFIX}/4-decisions/attempt-orchestrator/decisions.json")
    third = w.review("reprocess", minutes=2, **kw)
    a = w.flow.advance(V, RUN)
    assert a.outcome is Outcome.REPROCESSED and outcome(w, third)["card_drawing_review"] == version.review_id
    new = outcome(w, third)["new_run"]
    carried = EditDecisions.model_validate_json(
        w.storage.read_bytes(f"{WORK}/{V}/{new}/4-decisions/attempt-orchestrator/decisions.json")
    )
    assert carried.card_drawing == [] and carried.card_drawing_review == version.review_id
    assert w.storage.read_bytes(f"{PREFIX}/4-decisions/attempt-orchestrator/decisions.json") == old
