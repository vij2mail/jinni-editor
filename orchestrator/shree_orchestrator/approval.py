# ruff: noqa: E501
"""The final approval node (M5-03): what a person's review does to a run. Owner rules of Dec 30.

``Workflow.advance`` calls the node when every step of the run is done (``advance``) and when the run has
stopped on a failure, a held run included (``after_failure``). The node never waits: it reads the reviews
recorded in review-ui (``reviews/``, ``ReviewDoc``, create-only) and decides. Every review gets exactly ONE
recorded outcome, create-only and never changed (audit history): ``approval/reviews/<review_id>.json`` in
the run's work folder and ``review_actions/{review_id}`` in Firestore (approved, refused, rejected,
reprocessed, superseded or ignored, with why). The sweep also looks at runs with a review that has no
outcome yet (``Host.sweep``), so a review on a failed, held or rejected run is acted on without a laptop.

Which reviews count: those of THIS run whose ``render_sha256`` equals the SHA-256 of the render in the
run's 6-render manifest (None when the run has no render yet). Others are ``ignored`` (stale).

- **approved run** (``approval/approved.json`` exists): final. Delivery (``delivery.py``) -> ``delivered``;
  a transient delivery error leaves it ``approved`` (active, the sweep retries); a conflict fails it
  permanently. Every later review is ``refused``: approved outputs are never replaced.
- **rejected run** (any reject of this render): CLOSED for good. It is never approved, however recent an
  approve review is, even after a resume: each one is ``refused`` and recorded. Only a reprocess (a NEW
  run) moves on from a reject.
- **failed / held run**: nothing can be approved (``refused``); a reprocess may start a new run.
- **awaiting approval**: the newest review counts (older ones are ``superseded``):
  approve -> the owner rules are checked again here (defence in depth; review-ui checks them too): final
  QC PASS or WARN (a blanket ``ACCEPTED`` never counts) and no unresolved hold (timing
  ``5-assets/attempt-<n>.timing-held-task-<i>.json``, audio ``6-render[/<stage>]/attempt-<n>.audio-held-
  task-<i>.json``; resolved only when a LATER attempt of the same task finished). Pass ->
  ``approval/approved.json`` -> delivery. Fail -> ``refused``, the run keeps waiting.
  No review -> ``awaiting_approval``; the run stays active, the sweep looks again.
- **reprocess** (from any of these states but an approved one): needs the start phase, the reviewer's
  explicit confirmation (``reprocess_confirmed``) and the budget (``budget.py``: estimate of the phases done
  again vs the per-run cap, the workflow's ``max_cost_usd``, and the video's budget if one is set). Then a
  NEW run ``<run>-rp-<hash of the review id>`` reuses this run's phases before the start (``fork.py``:
  new manifests, nothing copied), is registered (``runs/{new}``, ``orchestrations/{new}`` handed to the
  cloud flow, ``videos/{id}.current_run`` moved) and this run is ``reprocessed``. This run, its render and
  any output are never touched. Refused (budget, no confirmation, no phase) -> recorded with why.
- **card drawing changed after the decisions were committed** (owner decision Dec 31, 2026, 19:54): review-ui's
  "Save and reprocess" records a new ``CardDrawingReview`` and a reprocess from ``4-decisions`` naming it
  (``ReviewDoc.card_drawing_review``). The new run reuses intake + analysis (``fork.py``) and gets THIS run's
  committed decisions with the NEWEST confirmed card-drawing version applied, committed create-only in the
  new run's own folder before it is handed over; assets, render and QC run again. This run's decisions are
  never changed.

Approval is never automatic: only an approve record written by a person (IAP-verified in review-ui) leads
to delivery. Nothing is ever published or deleted.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from pydantic import ValidationError
from shree_contracts import (
    EditDecisions,
    OutputFile,
    Phase,
    PhaseManifest,
    ReviewAction,
    ReviewDoc,
    RunDoc,
)

from shree_orchestrator.budget import budget_refusal, reprocess_estimate
from shree_orchestrator.card_drawing import CardDrawingReviews, apply_review, newest
from shree_orchestrator.decisions import Decided, DecisionContext, DecisionError, commit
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

    def record(self, review: ReviewDoc, outcome: str, detail: str, extra: dict[str, Any]) -> None:
        """``review_actions/{review_id}``: the review's one outcome, create-only (never changed)."""
        ...

    def unhandled(self) -> list[tuple[str, str]]:
        """(video, run) of every run with a review that has no recorded outcome yet."""
        ...

    def runs_of(self, video: str) -> list[str]:
        """Every run of a video (``runs/``), for the video's budget."""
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

    @staticmethod
    def _valid(rows: Any) -> list[ReviewDoc]:
        out = []
        for snap in rows:
            try:
                out.append(ReviewDoc.model_validate(snap.to_dict() or {}))
            except ValidationError:
                continue  # not a review-ui record: never a decision
        return out

    def reviews(self, run: str) -> list[ReviewDoc]:
        from google.cloud.firestore_v1.base_query import FieldFilter

        return self._valid(
            self.client.collection("reviews").where(filter=FieldFilter("run_id", "==", run)).stream()
        )

    def record(self, review: ReviewDoc, outcome: str, detail: str, extra: dict[str, Any]) -> None:
        from google.api_core.exceptions import AlreadyExists

        with contextlib.suppress(AlreadyExists):  # the first outcome stands
            self.client.collection("review_actions").document(review.review_id).create(
                {
                    "review_id": review.review_id,
                    "run_id": review.run_id,
                    "video_id": review.video_id,
                    "action": review.action.value,
                    "outcome": outcome,
                    "detail": detail[:2000],
                    **extra,
                    "at": datetime.now(UTC),
                }
            )

    def unhandled(self) -> list[tuple[str, str]]:
        done = {s.id for s in self.client.collection("review_actions").stream()}
        seen: dict[tuple[str, str], None] = {}
        for r in self._valid(self.client.collection("reviews").stream()):
            if r.review_id not in done:
                seen.setdefault((r.video_id, r.run_id), None)
        return list(seen)

    def runs_of(self, video: str) -> list[str]:
        from google.cloud.firestore_v1.base_query import FieldFilter

        rows = self.client.collection("runs").where(filter=FieldFilter("video_id", "==", video)).stream()
        return sorted(str((s.to_dict() or {}).get("run_id") or s.id) for s in rows)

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
def _order(r: ReviewDoc) -> tuple[datetime, str]:
    return (r.at, r.review_id)


@dataclass
class ApprovalNode:
    board: ReviewBoard
    output_bucket: str  # gs://<project>-shree-output
    max_video_usd: float | None = None  # the video's total budget over all its runs (None: per-run cap only)
    log: Callable[[str], None] = print
    now: Callable[[], datetime] = _now
    #: card_drawing_reviews/ (a reprocess that carries a new card-drawing version); None: such requests refused
    card_drawing: CardDrawingReviews | None = None

    def advance(self, wf: Workflow, video: str, run: str) -> Advance:
        """Every step of the run is done (rendered, final QC passed)."""
        return self._decide(wf, video, run, None)

    def after_failure(self, wf: Workflow, video: str, run: str, failed: Advance) -> Advance:
        """The run stopped on a failure (a hold included): only a reprocess can move on from here."""
        return self._decide(wf, video, run, failed)

    # ---- records -------------------------------------------------------------------------------------
    def _record_uri(self, prefix: str, review: ReviewDoc) -> str:
        return join(prefix, "approval", "reviews", f"{review.review_id}.json")

    def _outcome(self, wf: Workflow, prefix: str, review: ReviewDoc) -> dict[str, Any] | None:
        return read_json(wf.storage, self._record_uri(prefix, review))

    def _record(self, wf: Workflow, prefix: str, review: ReviewDoc, outcome: str, detail: str,
                **extra: Any) -> dict[str, Any]:  # fmt: skip
        """The review's ONE outcome (create-only in the work bucket and in Firestore). Returns the stored one."""
        rec = {"review_id": review.review_id, "action": review.action.value, "reviewer": review.reviewer,
               "notes": review.notes, "render_sha256": review.render_sha256, "reviewed_at": review.at.isoformat(),
               "outcome": outcome, "detail": detail[:2000], **extra, "at": self.now().isoformat()}  # fmt: skip
        uri = self._record_uri(prefix, review)
        if create_json(wf.storage, uri, rec):
            self.log(f"approval: {review.review_id} {review.action.value}: {outcome} ({detail})"[:500])
        stored = read_json(wf.storage, uri) or rec
        self.board.record(review, str(stored["outcome"]), str(stored.get("detail") or ""),
                          {k: v for k, v in extra.items() if isinstance(v, str | int | float | bool)})  # fmt: skip
        return stored

    # ---- deciding ------------------------------------------------------------------------------------
    def _decide(self, wf: Workflow, video: str, run: str, failed: Advance | None) -> Advance:
        prefix = wf.work_prefix(video, run)
        cost = wf.spent(video, run)
        render = final_render(wf.storage, prefix)
        if render is None and failed is None:
            return Advance(
                Outcome.FAILED,
                "approval",
                detail="the 6-render manifest lists no final render",
                cost_usd=cost,
            )
        sha = render.sha256 if render else None
        reviews = sorted(
            (r for r in self.board.reviews(run) if r.run_id == run and r.video_id == video), key=_order
        )
        current = [r for r in reviews if r.render_sha256 == sha]
        for r in reviews:
            if r.render_sha256 != sha:
                self._record(wf, prefix, r, "ignored", f"a review of another render ({(r.render_sha256 or 'none')[:12]}); "
                                                         f"this run's render is {(sha or 'none')[:12]}")  # fmt: skip

        approved = read_json(wf.storage, join(prefix, APPROVED))
        if approved is not None and render is not None:
            for r in current:
                if r.review_id != approved.get("review_id"):
                    self._record(
                        wf,
                        prefix,
                        r,
                        "refused",
                        "this render is approved; approved outputs are never replaced",
                    )
            return self._deliver(wf, video, run, prefix, render, approved, cost)

        rejects = [r for r in current if r.action is ReviewAction.REJECT]
        for r in rejects:
            self._record(wf, prefix, r, "rejected", f"rejected by {r.reviewer}: {r.notes}")
        reprocesses = [r for r in current if r.action is ReviewAction.REPROCESS]
        approves = [r for r in current if r.action is ReviewAction.APPROVE]

        if rejects or failed is not None:
            if rejects:
                first = rejects[0]
                why = "the run was rejected and is closed for good; only a reprocess (a NEW run) moves on"
                here = Advance(
                    Outcome.REJECTED,
                    "approval",
                    detail=f"rejected by {first.reviewer}: {first.notes}",
                    cost_usd=cost,
                )
            else:
                assert failed is not None
                why = f"the run failed at {failed.step}: {failed.detail}"
                here = failed
            for r in approves:
                self._record(wf, prefix, r, "refused", why)
            if reprocesses:
                for r in reprocesses[:-1]:
                    self._record(
                        wf,
                        prefix,
                        r,
                        "superseded",
                        f"a newer reprocess request counts ({reprocesses[-1].review_id})",
                    )
                return self._reprocess(wf, video, run, prefix, reprocesses[-1], here, cost)
            return here

        stale = len(reviews) - len(current)
        ignored = f" ({stale} review(s) of another render ignored)" if stale else ""
        waiting = Advance(Outcome.AWAITING_APPROVAL, "approval",
                          detail=f"waiting for a review of render {(sha or '')[:12]}{ignored}", cost_usd=cost)  # fmt: skip
        if not current:
            return waiting
        newest = current[-1]
        for r in current[:-1]:
            self._record(wf, prefix, r, "superseded", f"a newer review counts ({newest.review_id})")
        if newest.action is ReviewAction.REPROCESS:
            return self._reprocess(wf, video, run, prefix, newest, waiting, cost)
        assert render is not None
        why_not = blockers(wf.storage, prefix)
        if why_not:
            rec = self._record(wf, prefix, newest, "refused", "; ".join(why_not))
            return dataclasses.replace(
                waiting, detail=f"approval by {newest.reviewer} refused: {rec['detail']}"[:2000]
            )
        record = {"review_id": newest.review_id, "reviewer": newest.reviewer, "notes": newest.notes,
                  "render_uri": render.uri, "render_sha256": render.sha256, "qc_result": final_qc(wf.storage, prefix),
                  "reviewed_at": newest.at.isoformat(), "at": self.now().isoformat()}  # fmt: skip
        create_json(wf.storage, join(prefix, APPROVED), record)  # a racing advance: theirs is the same
        approved = read_json(wf.storage, join(prefix, APPROVED)) or record
        self._record(wf, prefix, newest, "approved", f"approved by {newest.reviewer}")
        return self._deliver(wf, video, run, prefix, render, approved, cost)

    def _reprocess(self, wf: Workflow, video: str, run: str, prefix: str, review: ReviewDoc,
                   otherwise: Advance, cost: float) -> Advance:  # fmt: skip
        done = self._outcome(wf, prefix, review)
        if done is not None and done.get("outcome") == "reprocessed":
            return Advance(Outcome.REPROCESSED, "approval", detail=str(done.get("detail")), cost_usd=cost)
        if done is not None:  # refused or superseded before: final
            return dataclasses.replace(
                otherwise, detail=f"reprocess {done['outcome']}: {done.get('detail')}"[:2000]
            )

        def refuse(why: str, **extra: Any) -> Advance:
            rec = self._record(wf, prefix, review, "refused", why, **extra)
            return dataclasses.replace(
                otherwise, detail=f"reprocess by {review.reviewer} refused: {rec['detail']}"[:2000]
            )

        if review.reprocess_from is None:
            return refuse("no start phase: record a new reprocess in review-ui with the phase to start from")
        if review.reprocess_confirmed is not True:
            return refuse(
                "not confirmed: a reprocess starts a NEW, paid run only with the reviewer's explicit confirmation"
            )
        start = review.reprocess_from
        est = reprocess_estimate(wf.storage, prefix, start)
        spent = None
        if self.max_video_usd is not None:
            spent = round(sum(wf.spent(video, r) for r in {*self.board.runs_of(video), run}), 4)
        refusal = budget_refusal(est, wf.max_cost_usd, spent, self.max_video_usd)
        if refusal:
            return refuse(f"budget: {refusal}", estimate_usd=est.usd)
        new_run = reprocess_run_id(run, review.review_id)
        carried: Decided | None = None
        if review.card_drawing_review is not None:
            carried_or_why = self._carried_decisions(wf, video, run, prefix)
            if isinstance(carried_or_why, str):
                return refuse(carried_or_why, estimate_usd=est.usd)
            carried = carried_or_why
        try:
            fork_run(wf.storage, wf.work_bucket, video, run, new_run, start, self.now)
        except ForkError as e:
            return refuse(f"the new run could not be made: {e}", estimate_usd=est.usd)
        extra: dict[str, Any] = {}
        detail = (f"reprocessing as {new_run} from {start.value}, estimated ${est.usd:.2f} "
                  f"(requested by {review.reviewer}: {review.notes})")  # fmt: skip
        if carried is not None:
            ctx = DecisionContext(video, new_run, wf.work_prefix(video, new_run), wf.storage)
            try:  # create-only in the NEW run's folder; a resume finds the same bytes (kept)
                commit(ctx, carried, wf.library_prefix)
            except DecisionError as e:
                return refuse(f"the new run's decisions could not be committed: {e}", estimate_usd=est.usd)
            used = carried.decisions.card_drawing_review
            extra["card_drawing_review"] = used
            detail += (f"; decisions carried from {run} with card-drawing version {used} "
                       f"({len(carried.decisions.card_drawing)} span(s))")  # fmt: skip
        self.board.register_fork(video, run, new_run, detail)
        self._record(
            wf,
            prefix,
            review,
            "reprocessed",
            detail,
            new_run=new_run,
            start=start.value,
            estimate_usd=est.usd,
            **extra,
        )
        return Advance(Outcome.REPROCESSED, "approval", detail=detail[:2000], cost_usd=cost)

    def _carried_decisions(self, wf: Workflow, video: str, run: str, prefix: str) -> Decided | str:
        """This run's committed decisions with the newest confirmed card-drawing version applied (for the
        new run of a "Save and reprocess"), or why that is not possible."""
        if self.card_drawing is None:
            return "card-drawing versions cannot be read here; record a plain reprocess instead"
        m = read_manifest(wf.storage, manifest_uri(prefix, Phase.DECISIONS))
        if m is None or not m.outputs:
            return f"{run} has no committed decisions to carry to the new run"
        try:
            old = EditDecisions.model_validate_json(wf.storage.read_bytes(m.outputs[0].uri))
        except ValidationError as e:
            return f"{run}'s committed decisions are unreadable: {e}"[:500]
        cdr = newest(self.card_drawing, video, old.sourceSha256)
        if cdr is None or not cdr.confirms_timing:
            return "no confirmed card-drawing version for this recording"
        try:
            merged = apply_review(old, cdr)
        except DecisionError as e:
            return str(e)
        note = (f"card drawing: {len(cdr.spans)} span(s) confirmed by {cdr.reviewer} ({cdr.review_id}) "
                f"replace {run}'s {len(old.card_drawing)} ({old.card_drawing_status})")  # fmt: skip
        return Decided(merged, f"reprocess:{run}+card-drawing:{cdr.review_id}", notes=[note])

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
