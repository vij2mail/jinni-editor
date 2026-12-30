# ruff: noqa: E501
"""The final approval node (M5-03): what happens to a run once its render passed final QC.

``Workflow.advance`` calls ``ApprovalNode.advance`` when every step of the run is done. The node never
waits: it reads the reviews recorded in review-ui (``reviews/``, ``ReviewDoc``, create-only) and acts on
the newest one for THIS run's current final render:

- **no review** for this render -> ``awaiting_approval`` (step ``approval``). The run stays active, so the
  10-minute sweep looks again; a review is picked up within one sweep (or at once by ``POST /runs``).
- **approve** -> the owner rules are checked again here (defence in depth: review-ui checks them too):
  the final QC must be PASS or WARN (a blanket ``ACCEPTED`` never counts) and no hold may be unresolved
  (timing ``5-assets/attempt-<n>.timing-held-task-<i>.json``, audio ``6-render[/<stage>]/attempt-<n>.
  audio-held-task-<i>.json``; a hold is resolved only when a LATER attempt of the same task finished).
  If they pass: ``approval/approved.json`` (create-only; from then on the approval is final, later
  reviews change nothing), then delivery (``delivery.py``) -> ``delivered``. A transient delivery error
  leaves the run ``approved`` (active: the sweep retries); a conflict (other bytes already delivered, or
  a source that is not the approved file) fails the run permanently. If the rules do not pass, nothing
  is approved: ``approval/refused.<review_id>.json`` records why and the run keeps waiting.
- **reject** -> ``approval/rejected.<review_id>.json`` with the notes -> ``rejected``: the run stops
  (inactive). Nothing is deleted. A later review only counts after a person's resume (``POST /runs``).
- **reprocess** -> a NEW run (``<run>-rp-<hash of the review id>``) reusing this run's phases before the
  chosen one (``fork.py``: new manifests, nothing copied), registered in Firestore (``runs/{new}``,
  ``orchestrations/{new}`` handed to the cloud flow, ``videos/{id}.current_run`` moved from this run to
  the new one) -> this run ``reprocessed``. Recorded first in ``approval/reprocess.<review_id>.json``, so a
  resume forks the same run again (idempotent). This run, its render and any approved output are never
  touched. A reprocess without a start phase (older records) waits for a person.

A review counts only if its ``render_sha256`` equals the SHA-256 of the render in this run's 6-render
manifest: reviews of another render (stale) are ignored. Approval is never automatic: only an approve
record written by a person (IAP-verified in review-ui) leads to delivery, and nothing is ever published.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from pydantic import ValidationError
from shree_contracts import OutputFile, Phase, PhaseManifest, ReviewAction, ReviewDoc, RunDoc

from shree_orchestrator.delivery import DeliveryConflictError, deliver, output_uris
from shree_orchestrator.fork import ForkError, fork_run
from shree_orchestrator.layout import Storage, create_json, join, manifest_uri, read_json, read_manifest
from shree_orchestrator.state import FirestoreMirror, RunMirror
from shree_orchestrator.workflow import Advance, Outcome, Workflow

APPROVED = "approval/approved.json"
#: final QC results that allow an approval (owner rule, Dec 30). ACCEPTED is never one of them.
QC_OK = ("PASS", "WARN")
_HOLD = re.compile(
    r"^(?P<phase>\d-[a-z]+)/(?:(?P<stage>[a-z]{2,16})/)?attempt-(?P<n>\d+)\."
    r"(?P<kind>timing-held|audio-held)-task-(?P<task>\d+)\.json$"
)


def _now() -> datetime:
    return datetime.now(UTC)


# ---- what the run holds ------------------------------------------------------------------------------
def final_render(storage: Storage, prefix: str) -> OutputFile | None:
    """The final render the 6-render manifest lists (the same file review-ui shows and reviewers judge)."""
    m = read_manifest(storage, manifest_uri(prefix, Phase.RENDER))
    if m is None:
        return None
    return next((o for o in m.outputs if o.uri.endswith(".mp4")), None)


def final_qc(storage: Storage, prefix: str) -> str | None:
    """The final QC result: qc-job's ``7-qc/qc_report.json``, else a passed laptop QC gate (PASS)."""
    m = read_manifest(storage, manifest_uri(prefix, Phase.QC))
    if m is not None:
        report = next((o.uri for o in m.outputs if o.uri.endswith("/qc_report.json")), None)
        if report is None:
            return None
        result = json.loads(storage.read_bytes(report)).get("result")
        return str(result) if result is not None else None
    for uri in storage.list(join(prefix, "gates", "qc.attempt-")):
        rec = json.loads(storage.read_bytes(uri))
        if rec.get("passed") is True and rec.get("by") != "qc-job":
            return "PASS"
    return None


def _task_attempts(storage: Storage, folder: str) -> dict[int, int | None]:
    """task index -> the orchestrator attempt of its manifest in ``folder`` (None: not a number, e.g. a fork)."""
    out: dict[int, int | None] = {}
    root = folder + "/"
    for uri in storage.list(root):
        rel = uri[len(root) :]
        if "/" in rel or not rel.startswith("manifest") or not rel.endswith(".json"):
            continue
        m = PhaseManifest.model_validate_json(storage.read_bytes(uri))
        head = m.attempt.split(".", 1)[0]
        out[m.task_index] = int(head) if head.isdigit() else None
    return out


def unresolved_holds(storage: Storage, prefix: str) -> list[str]:
    """Holds a person has not resolved: a hold of attempt n of a task is resolved only when that task has a
    manifest from a LATER attempt (the person's resume ran it again, with rides/accepts, and it passed)."""
    root = prefix + "/"
    found = []
    attempts: dict[str, dict[int, int | None]] = {}
    for uri in storage.list(root):
        m = _HOLD.match(uri[len(root) :])
        if m is None:
            continue
        folder = join(prefix, m["phase"], *([m["stage"]] if m["stage"] else []))
        if folder not in attempts:
            attempts[folder] = _task_attempts(storage, folder)
        done = attempts[folder].get(int(m["task"]))
        if done is None or done <= int(m["n"]):
            kind = "timing" if m["kind"] == "timing-held" else "audio"
            found.append(f"{kind} hold {uri[len(root) :]}")
    return found


def blockers(storage: Storage, prefix: str) -> list[str]:
    """Why this run's render may NOT be approved (empty: it may). The owner rules of Dec 30."""
    why = []
    qc = final_qc(storage, prefix)
    if qc not in QC_OK:
        why.append(f"final QC is {qc or 'missing'} (approval needs PASS or WARN; ACCEPTED never counts)")
    why += [f"unresolved {h}" for h in unresolved_holds(storage, prefix)]
    return why


def reprocess_run_id(run: str, review_id: str) -> str:
    """The new run of a reprocess: the same for the same review (a resume forks nothing twice)."""
    return f"{run[:50]}-rp-{hashlib.sha256(review_id.encode()).hexdigest()[:8]}"


# ---- Firestore ---------------------------------------------------------------------------------------
class ReviewBoard(Protocol):
    def reviews(self, run: str) -> list[ReviewDoc]:
        """Valid review records of this run (records that are not ReviewDocs are skipped)."""
        ...

    def register_fork(self, video: str, src_run: str, dst_run: str, detail: str) -> None:
        """``runs/{dst}`` (create-only), ``orchestrations/{dst}`` handed to the cloud flow and active,
        ``videos/{video}.current_run`` moved from ``src_run`` to ``dst_run`` (only if it was ``src_run``)."""
        ...


class FirestoreReviews:
    def __init__(
        self, client: Any = None, project: str | None = None, mirror: RunMirror | None = None
    ) -> None:
        if client is None:
            from google.cloud import firestore

            client = firestore.Client(project=project)
        self.client = client
        self.mirror = mirror or FirestoreMirror(client)

    def reviews(self, run: str) -> list[ReviewDoc]:
        from google.cloud.firestore_v1.base_query import FieldFilter

        out = []
        for snap in self.client.collection("reviews").where(filter=FieldFilter("run_id", "==", run)).stream():
            try:
                out.append(ReviewDoc.model_validate(snap.to_dict() or {}))
            except ValidationError:
                continue  # not a review-ui record: never a decision
        return out

    def register_fork(self, video: str, src_run: str, dst_run: str, detail: str) -> None:
        from google.api_core.exceptions import AlreadyExists

        now = datetime.now(UTC)
        with contextlib.suppress(AlreadyExists):  # a resume of the same reprocess
            self.client.collection("runs").document(dst_run).create(
                RunDoc(run_id=dst_run, video_id=video, created_at=now).model_dump(mode="python")
            )
        self.mirror.activate(video, dst_run)
        ref = self.client.collection("videos").document(video)
        snap = ref.get()
        if snap.exists and (snap.to_dict() or {}).get("current_run") == src_run:
            ref.update({"current_run": dst_run, "status": "queued", "step": None, "status_detail": detail[:2000],
                        "updated_at": now})  # fmt: skip


# ---- the node ----------------------------------------------------------------------------------------
@dataclass
class ApprovalNode:
    board: ReviewBoard
    output_bucket: str  # gs://<project>-shree-output
    log: Callable[[str], None] = print
    now: Callable[[], datetime] = _now

    def advance(self, wf: Workflow, video: str, run: str) -> Advance:
        prefix = wf.work_prefix(video, run)
        cost = wf.spent(video, run)
        render = final_render(wf.storage, prefix)
        if render is None:
            return Advance(
                Outcome.FAILED,
                "approval",
                detail="the 6-render manifest lists no final render",
                cost_usd=cost,
            )
        approved = read_json(wf.storage, join(prefix, APPROVED))
        if approved is None:
            reviews = [r for r in self.board.reviews(run) if r.run_id == run and r.video_id == video]
            current = [r for r in reviews if r.render_sha256 == render.sha256]
            if not current:
                stale = f" ({len(reviews)} review(s) of another render ignored)" if reviews else ""
                return Advance(Outcome.AWAITING_APPROVAL, "approval",
                               detail=f"waiting for a review of render {render.sha256[:12]}…{stale}", cost_usd=cost)  # fmt: skip
            review = max(current, key=lambda r: (r.at, r.review_id))
            if review.action is ReviewAction.REJECT:
                return self._reject(wf, prefix, review, cost)
            if review.action is ReviewAction.REPROCESS:
                return self._reprocess(wf, video, run, prefix, review, cost)
            why = blockers(wf.storage, prefix)
            if why:
                return self._refuse(wf, prefix, review, why, cost)
            record = {"review_id": review.review_id, "reviewer": review.reviewer, "notes": review.notes,
                      "render_uri": render.uri, "render_sha256": render.sha256,
                      "qc_result": final_qc(wf.storage, prefix), "reviewed_at": review.at.isoformat(),
                      "at": self.now().isoformat()}  # fmt: skip
            create_json(wf.storage, join(prefix, APPROVED), record)  # a racing advance: theirs is the same
            approved = read_json(wf.storage, join(prefix, APPROVED)) or record
            self.log(f"approval: {run} approved by {review.reviewer} ({review.review_id})")
        return self._deliver(wf, video, run, prefix, render, approved, cost)

    # ---- actions -------------------------------------------------------------------------------------
    def _reject(self, wf: Workflow, prefix: str, review: ReviewDoc, cost: float) -> Advance:
        create_json(wf.storage, join(prefix, "approval", f"rejected.{review.review_id}.json"),
                    {"review_id": review.review_id, "reviewer": review.reviewer, "notes": review.notes,
                     "render_sha256": review.render_sha256, "reviewed_at": review.at.isoformat(),
                     "at": self.now().isoformat()})  # fmt: skip
        return Advance(Outcome.REJECTED, "approval", detail=f"rejected by {review.reviewer}: {review.notes}",
                       cost_usd=cost)  # fmt: skip

    def _refuse(self, wf: Workflow, prefix: str, review: ReviewDoc, why: list[str], cost: float) -> Advance:
        create_json(wf.storage, join(prefix, "approval", f"refused.{review.review_id}.json"),
                    {"review_id": review.review_id, "reviewer": review.reviewer, "why": why,
                     "at": self.now().isoformat()})  # fmt: skip
        self.log(f"approval: {review.review_id} not accepted: {'; '.join(why)}")
        return Advance(Outcome.AWAITING_APPROVAL, "approval",
                       detail=f"approval by {review.reviewer} not accepted: {'; '.join(why)}"[:2000], cost_usd=cost)  # fmt: skip

    def _reprocess(
        self, wf: Workflow, video: str, run: str, prefix: str, review: ReviewDoc, cost: float
    ) -> Advance:
        if review.reprocess_from is None:
            return Advance(Outcome.AWAITING_APPROVAL, "approval",
                           detail=f"reprocess requested by {review.reviewer} without a start phase: record one "
                                  f"with a phase in review-ui ({review.notes})"[:2000], cost_usd=cost)  # fmt: skip
        uri = join(prefix, "approval", f"reprocess.{review.review_id}.json")
        record = read_json(wf.storage, uri)
        if record is None:
            record = {"review_id": review.review_id, "reviewer": review.reviewer, "notes": review.notes,
                      "from": review.reprocess_from.value, "new_run": reprocess_run_id(run, review.review_id),
                      "at": self.now().isoformat()}  # fmt: skip
            create_json(wf.storage, uri, record)
            record = read_json(wf.storage, uri) or record
        new_run, start = str(record["new_run"]), Phase(record["from"])
        try:
            fork_run(wf.storage, wf.work_bucket, video, run, new_run, start, self.now)
        except ForkError as e:
            return Advance(Outcome.FAILED, "approval", detail=f"reprocess not started: {e}", cost_usd=cost)
        detail = (
            f"reprocessing as {new_run} from {start.value} (requested by {review.reviewer}: {review.notes})"
        )
        self.board.register_fork(video, run, new_run, detail)
        self.log(f"approval: {run} -> {detail}")
        return Advance(Outcome.REPROCESSED, "approval", detail=detail[:2000], cost_usd=cost)

    def _deliver(self, wf: Workflow, video: str, run: str, prefix: str, render: OutputFile,
                 approved: dict[str, Any], cost: float) -> Advance:  # fmt: skip
        if approved.get("render_sha256") != render.sha256:
            return Advance(Outcome.FAILED, "delivery", detail="the approved render is not this run's render",
                           cost_usd=cost)  # fmt: skip
        why = blockers(wf.storage, prefix)  # cannot change after approval; checked again before any copy
        if why:
            return Advance(
                Outcome.FAILED, "delivery", detail="not delivered: " + "; ".join(why), cost_usd=cost
            )
        try:
            record = deliver(
                wf.storage, work_prefix=prefix, output_bucket=self.output_bucket, video=video, run=run,
                render=render, review_id=str(approved["review_id"]), approved_by=str(approved["reviewer"]),
                report=self._report(wf, video, run, prefix, render, approved), now=self.now, log=self.log,
            )  # fmt: skip
        except DeliveryConflictError as e:
            return Advance(Outcome.FAILED, "delivery", detail=f"permanent: {e}", cost_usd=cost)
        except Exception as e:  # transient (network, quota): the run stays approved and active
            self.log(f"delivery of {run} not finished: {type(e).__name__}: {e}")
            return Advance(Outcome.APPROVED, "delivery",
                           detail=f"approved; delivery not finished, retried by the sweep: {type(e).__name__}: {e}"[:2000],
                           cost_usd=cost)  # fmt: skip
        return Advance(Outcome.DELIVERED, "delivery", detail=f"delivered to {record.uri}", cost_usd=cost,
                       delivery=record)  # fmt: skip

    def _report(self, wf: Workflow, video: str, run: str, prefix: str, render: OutputFile,
                approved: dict[str, Any]) -> dict[str, Any]:  # fmt: skip
        """The delivery report: what, who approved it, final QC, the render's own report, cost."""
        m = read_manifest(wf.storage, manifest_uri(prefix, Phase.RENDER))
        rr = next((o.uri for o in (m.outputs if m else []) if o.uri.endswith("/render_report.json")), None)
        rep = wf.report(video, run, Advance(Outcome.APPROVED)).to_dict()
        return {
            "schemaVersion": 1,
            "video_id": video,
            "run_id": run,
            "render": render.model_dump(mode="json"),
            "delivered_as": output_uris(self.output_bucket, video, run)[0],
            "approval": {k: approved.get(k) for k in ("review_id", "reviewer", "notes", "reviewed_at", "at")},
            "final_qc": approved.get("qc_result"),
            "render_report": json.loads(wf.storage.read_bytes(rr)) if rr else None,
            "cost": {k: rep[k] for k in ("cost_usd", "compute_usd", "api_usd")} | {"steps": rep["steps"]},
            "created_at": self.now().isoformat(),
        }
