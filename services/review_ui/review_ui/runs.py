# ruff: noqa: E501
"""What the review page shows about one run, read from Firestore and the work bucket (read-only).

Sources (nothing here writes anywhere):

- ``videos/{id}``, ``runs/{run}``, ``orchestrations/{run}``: status, step and why (mirrors, for people);
- the run's folder in the work bucket (the source of truth): phase manifests (``<phase>/manifest.json``),
  the final render (6-render manifest), the final QC report and its stills (7-qc manifest), holds a person
  must act on (``5-assets/attempt-<n>.timing-held-task-<i>.json``, ``6-render[/<stage>]/attempt-<n>.
  audio-held-task-<i>.json``) and deterministic failures (``attempt-<n>.failed-task-<i>.json``);
- ``reviews/`` (``ReviewDoc``): what reviewers decided before;
- the output bucket (M5-05, read-only): the delivered copy of this run's render, if delivery made one.

Only files a phase manifest of this run lists are ever offered for viewing (QC stills, the render).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import quote

from pydantic import ValidationError
from shree_contracts import (
    REPROCESS_PHASES,
    OutputFile,
    Phase,
    PhaseManifest,
    QcReport,
    QcStatus,
    ReviewAction,
    ReviewDoc,
)
from shree_orchestrator.budget import Estimate, reprocess_estimate
from shree_orchestrator.delivery import output_uris
from shree_orchestrator.layout import Storage, join, manifest_uri

RUN_ID = re.compile(r"[A-Za-z0-9._-]{6,64}")  # use with fullmatch: "$" would also accept a trailing newline


def run_path(run_id: str) -> str:
    """Same-site path of a run page; refuses anything but a well-formed run id (no open redirect)."""
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("bad run id")
    return "/runs/" + quote(run_id, safe="")


VIDEO_ID = re.compile(r"^[0-9a-f]{32}$")
#: ``<phase>[/<stage>]/attempt-<n>.<kind>-task-<i>.json`` directly in a phase or stage folder
_RECORD = re.compile(
    r"^(?P<phase>\d-[a-z]+)/(?:(?P<stage>[a-z]{2,16})/)?attempt-(?P<n>\d+)\."
    r"(?P<kind>timing-held|audio-held|failed|orchestrator)(?:-task-(?P<task>\d+))?\.json$"
)
QC_PASSED = (QcStatus.PASS, QcStatus.WARN)
IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}


def mmss(t: float) -> str:
    m, s = divmod(max(0.0, float(t)), 60.0)
    return f"{int(m)}:{s:04.1f}"


@dataclass(frozen=True)
class HoldItem:
    kind: str
    start: float
    end: float
    reason: str
    words: str
    action: str

    @property
    def span(self) -> str:
        return f"{mmss(self.start)}-{mmss(self.end)}"


@dataclass
class Hold:
    """A run held on purpose until a person decides (never retried by the orchestrator)."""

    kind: str  # timing | audio
    phase: str
    stage: str | None
    attempt: int
    task: int
    uri: str
    active: bool
    items: list[HoldItem] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def title(self) -> str:
        return "Word timing / subtitles" if self.kind == "timing" else "Audio QC"

    @property
    def next_step(self) -> str:
        if self.kind == "timing":
            return ("Retime the words in words.json, or add timing_accepts (start, end, approved_by) to "
                    "decisions.json for moments that are fine, then resume the run.")  # fmt: skip
        return ("Listen to each moment in the original, then add an audio_ride (start, end, gain_db) or an "
                "audio_accept (start, end) to decisions.json, then resume the run.")  # fmt: skip


@dataclass(frozen=True)
class Failure:
    phase: str
    stage: str | None
    attempt: int
    task: int
    error: str


@dataclass(frozen=True)
class PhaseRow:
    phase: str
    status: str  # done | held | failed | started | not started
    attempts: int


@dataclass(frozen=True)
class QcImage:
    name: str  # path relative to the report's folder: what the image route takes
    label: str


@dataclass
class QcView:
    result: QcStatus | None
    source: str  # "qc-job" (report) or "gate" (a passed laptop gate record without a report)
    report_name: str | None = None
    checks: list[dict[str, Any]] = field(default_factory=list)
    images: list[QcImage] = field(default_factory=list)
    problem: str | None = None

    @property
    def passed(self) -> bool:
        return self.result in QC_PASSED


@dataclass
class RunView:
    run_id: str
    video_id: str
    prefix: str
    video: dict[str, Any]
    orchestration: dict[str, Any]
    phases: list[PhaseRow]
    holds: list[Hold]
    failures: list[Failure]
    render: OutputFile | None
    qc: QcView | None
    reviews: list[ReviewDoc]
    other_runs: list[str]
    delivered_uri: str | None = None  # the output bucket copy (M5-05), when delivery made one
    #: what a NEW run from each start phase is expected to cost (shree_orchestrator.budget)
    estimates: dict[str, Estimate] = field(default_factory=dict)
    #: review_id -> the approval node's ONE recorded outcome (review_actions/): approved, refused, ...
    outcomes: dict[str, str] = field(default_factory=dict)

    @property
    def delivery(self) -> dict[str, Any] | None:
        """videos/{id}.delivery when it is this run's (who approved, when, where)."""
        d = self.video.get("delivery")
        return d if isinstance(d, dict) and d.get("run_id") == self.run_id else None

    @property
    def active_holds(self) -> list[Hold]:
        return [h for h in self.holds if h.active]

    def _approve_of_render(self) -> list[ReviewDoc]:
        if self.render is None:
            return []
        sha = self.render.sha256
        return [r for r in self.reviews if r.action is ReviewAction.APPROVE and r.render_sha256 == sha]

    @property
    def approved(self) -> ReviewDoc | None:
        """The approval of the CURRENT render that the approval node ACCEPTED (review_actions outcome
        "approved"). An approve record the node refused, or has not judged yet, never counts: it must not
        unlock a download or hide reprocess (owner rule: approval only with QC PASS/WARN, no holds)."""
        return next(
            (r for r in self._approve_of_render() if self.outcomes.get(r.review_id) == "approved"), None
        )

    @property
    def pending_approval(self) -> ReviewDoc | None:
        """An approve of the current render the approval node has not judged yet."""
        return next((r for r in self._approve_of_render() if r.review_id not in self.outcomes), None)

    @property
    def rejected(self) -> ReviewDoc | None:
        """A reject of the CURRENT render: the run is closed for good (owner decision Dec 30); only a
        reprocess (a NEW run) moves on from it."""
        sha = self.render.sha256 if self.render else None
        return next(
            (r for r in self.reviews if r.action is ReviewAction.REJECT and r.render_sha256 == sha), None
        )

    @property
    def state(self) -> str:
        return str(self.orchestration.get("state") or "")

    @property
    def can_approve(self) -> bool:
        return (
            self.render is not None
            and self.qc is not None
            and self.qc.passed
            and not self.active_holds
            and self.approved is None
            and self.pending_approval is None
            and self.rejected is None
            and self.state not in ("rejected", "failed", "reprocessed")
        )

    @property
    def can_reject(self) -> bool:
        return (
            self.render is not None
            and self.approved is None
            and self.pending_approval is None
            and self.rejected is None
        )

    @property
    def stopped(self) -> bool:
        """Failed, held, rejected or waiting for approval: where a reprocess may start a new run."""
        return (
            self.state in ("failed", "rejected", "awaiting_approval")
            or self.rejected is not None
            or bool(self.active_holds or self.failures)
        )

    @property
    def can_reprocess(self) -> bool:
        return (
            self.approved is None
            and self.pending_approval is None
            and self.delivered_uri is None
            and self.stopped
        )

    def blocked_reason(self) -> str | None:
        if self.delivered_uri is not None:
            return "This render is approved and delivered. Nothing more to decide."
        if self.approved is not None:
            return "This render is approved. Delivery takes it from here; nothing more to decide."
        if self.pending_approval is not None:
            return "An approval was recorded; the approval node is checking it (QC, holds) before delivery."
        if self.rejected is not None:
            return (
                "This run was rejected and is closed: it can never be approved. Reprocess starts a NEW run."
            )
        if self.state == "reprocessed":
            return "This run was reprocessed: a new run continues (see the video's other runs)."
        if self.render is None:
            return "No final render yet: nothing to approve."
        if self.active_holds:
            return "The run is held: a person must act on the holds first."
        if self.qc is None:
            return "The final QC has not run yet."
        if not self.qc.passed:
            return f"The final QC did not pass ({self.qc.result})."
        return None


def _doc(db: Any, col: str, key: str) -> dict[str, Any] | None:
    snap = db.collection(col).document(key).get()
    return (snap.to_dict() or {}) if snap.exists else None


def _where(db: Any, col: str, field_name: str, value: str) -> list[dict[str, Any]]:
    from google.cloud.firestore_v1.base_query import FieldFilter

    query = db.collection(col).where(filter=FieldFilter(field_name, "==", value))
    return [s.to_dict() or {} for s in query.stream()]


def list_videos(db: Any, limit: int = 200) -> list[dict[str, Any]]:
    """Every video, most recently updated first (a channel's worth: a few hundred at most)."""
    rows = [s.to_dict() or {} for s in db.collection("videos").stream()]
    rows = [r for r in rows if r.get("video_id")]
    rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    for r in rows:
        src = str(r.get("source_uri") or "")
        r["source_name"] = src.rsplit("/", 1)[-1]
    return rows[:limit]


def outcomes_for(db: Any, reviews: list[ReviewDoc]) -> dict[str, str]:
    """The approval node's recorded outcome of each review (review_actions/{review_id}), when it has one."""
    out: dict[str, str] = {}
    for r in reviews:
        doc = _doc(db, "review_actions", r.review_id)
        if doc and doc.get("outcome"):
            out[r.review_id] = str(doc["outcome"])
    return out


def reviews_for(db: Any, run: str) -> list[ReviewDoc]:
    docs = []
    for row in _where(db, "reviews", "run_id", run):
        try:
            docs.append(ReviewDoc.model_validate(row))
        except ValidationError:
            continue  # not a review-ui record: never shown as a decision
    return sorted(docs, key=lambda r: r.at, reverse=True)


def _manifest(storage: Storage, uri: str) -> PhaseManifest | None:
    if storage.stat(uri) is None:
        return None
    return PhaseManifest.model_validate_json(storage.read_bytes(uri))


def _hold(storage: Storage, uri: str, kind: str, m: re.Match[str], active: bool) -> Hold:
    hold = Hold(kind="timing" if kind == "timing-held" else "audio", phase=m["phase"], stage=m["stage"],
                attempt=int(m["n"]), task=int(m["task"] or 0), uri=uri, active=active)  # fmt: skip
    try:
        data = json.loads(storage.read_bytes(uri))
    except (ValueError, OSError) as e:
        hold.problems.append(f"hold report unreadable: {e}")
        return hold
    if hold.kind == "timing":
        for h in data.get("held") or []:
            hold.items.append(HoldItem(str(h.get("kind", "")), float(h.get("start", 0)), float(h.get("end", 0)),
                                       str(h.get("reason", "")), str(h.get("words", "")),
                                       str(h.get("action", ""))))  # fmt: skip
        return hold
    qc = data.get("qc") or {}
    hold.problems = [str(p) for p in qc.get("problems") or []]
    for r in qc.get("suggested_rides") or []:
        start, end = float(r.get("start", 0)), float(r.get("end", 0))
        reason = (f"{float(r.get('seconds', 0)):.2f} s, {r.get('over_ceiling_db')} dB over the ceiling, "
                  f"local residual {r.get('local_residual_db')} dB")  # fmt: skip
        action = (f"{r.get('why') or 'listen to the original here'}. Suggested ride: {start:.3f}-{end:.3f} s, "
                  f"gain_db {r.get('gain_db')}; or accept the moment ({start:.3f}-{end:.3f} s).")  # fmt: skip
        hold.items.append(HoldItem("audio_moment", start, end, reason, "", action))
    return hold


def _qc(storage: Storage, prefix: str, names: set[str]) -> QcView | None:
    m = _manifest(storage, manifest_uri(prefix, Phase.QC))
    if m is None:
        for name in sorted(names):  # a laptop QC gate (no qc-job report)
            if name.startswith("gates/qc.attempt-") and name.endswith(".json"):
                rec = json.loads(storage.read_bytes(join(prefix, name)))
                if rec.get("passed") is True:
                    return QcView(QcStatus.PASS, "gate", checks=[{"name": "qc", "status": "PASS",
                                                                  "detail": str(rec.get("summary", ""))}])  # fmt: skip
        return None
    outputs = {o.uri: o for o in m.outputs}
    report_uri = next((u for u in outputs if u.endswith("/qc_report.json")), None)
    if report_uri is None:
        return QcView(None, "qc-job", problem="the 7-qc manifest lists no qc_report.json")
    try:
        report = QcReport.model_validate_json(storage.read_bytes(report_uri))
    except ValidationError as e:
        return QcView(None, "qc-job", problem=f"qc_report.json is not a valid QcReport: {e.errors()[:2]}")
    folder = report_uri.rsplit("/", 1)[0]
    view = QcView(report.result, "qc-job", report_name=report_uri.rsplit("/", 1)[-1],
                  checks=[c.model_dump(mode="json") for c in report.checks])  # fmt: skip
    wanted: list[tuple[str | None, str]] = [(report.stills_sheet, "Stills: original left, edit right"),
              (report.contact_sheet, "Contact sheet of the whole edit")]  # fmt: skip
    wanted += [(c.file, f"{c.moment} / {c.region} (frame {c.edit_frame}, 1:1)") for c in report.crops]
    for name, label in wanted:
        if name and image_type(name) and f"{folder}/{name}" in outputs:
            view.images.append(QcImage(name, label))
    return view


def image_type(name: str) -> str | None:
    if ".." in name.split("/") or name.startswith("/"):
        return None
    return IMAGE_TYPES.get("." + name.rsplit(".", 1)[-1].lower()) if "." in name else None


def qc_image_uri(storage: Storage, prefix: str, name: str) -> str | None:
    """The gs:// URI of a QC image IF the 7-qc manifest of this run lists it (else None)."""
    if image_type(name) is None:
        return None
    m = _manifest(storage, manifest_uri(prefix, Phase.QC))
    if m is None:
        return None
    report = next((o.uri for o in m.outputs if o.uri.endswith("/qc_report.json")), None)
    if report is None:
        return None
    uri = f"{report.rsplit('/', 1)[0]}/{name}"
    return uri if any(o.uri == uri for o in m.outputs) else None


def final_render(storage: Storage, prefix: str) -> OutputFile | None:
    m = _manifest(storage, manifest_uri(prefix, Phase.RENDER))
    if m is None:
        return None
    return next((o for o in m.outputs if o.uri.endswith(".mp4")), None)


def delivered_copy(storage: Storage, output_bucket: str, video_id: str, run: str,
                   render: OutputFile | None) -> str | None:  # fmt: skip
    """The output bucket copy of this run's render (delivery writes it create-only and verifies its SHA-256;
    nothing else writes there). None until delivered, or when its size is not the render's."""
    uri = output_uris(f"gs://{output_bucket}", video_id, run)[0]
    st = storage.stat(uri)
    if st is None or (render is not None and st.bytes != render.bytes):
        return None
    return uri


def load_run(
    db: Any, storage: Storage, work_bucket: str, run: str, output_bucket: str | None = None
) -> RunView | None:
    """Everything the run page shows. None when there is no ``runs/{run}`` document."""
    doc = _doc(db, "runs", run)
    if doc is None or not VIDEO_ID.match(str(doc.get("video_id", ""))):
        return None
    video_id = str(doc["video_id"])
    prefix = f"gs://{work_bucket}/{video_id}/{run}"
    root = prefix + "/"
    names = {u[len(root) :] for u in storage.list(root) if u.startswith(root)}

    latest: dict[tuple[str, str | None], int] = {}  # latest attempt claimed (or recorded) per folder
    records: list[tuple[str, re.Match[str]]] = []
    for name in names:
        if (m := _RECORD.match(name)) is not None:
            key = (m["phase"], m["stage"])
            latest[key] = max(latest.get(key, 0), int(m["n"]))
            records.append((name, m))
    done = {p.value: "manifest.json" in {n.split("/", 1)[1] for n in names if n.startswith(p.value + "/")}
            for p in Phase}  # fmt: skip

    def stage_done(m: re.Match[str]) -> bool:
        if m["stage"] is None:
            return done[m["phase"]]
        sp = f"{m['phase']}/{m['stage']}/"
        return any(n.startswith(sp + "manifest") and "/" not in n[len(sp) :] for n in names)

    holds, failures = [], []
    for name, m in sorted(records):
        kind = m["kind"]
        current = int(m["n"]) == latest[(m["phase"], m["stage"])] and not stage_done(m)
        if kind in ("timing-held", "audio-held"):
            holds.append(_hold(storage, join(prefix, name), kind, m, current))
        elif kind == "failed" and current:
            try:
                error = str(json.loads(storage.read_bytes(join(prefix, name))).get("error", ""))
            except (ValueError, OSError):
                error = "(unreadable failure record)"
            failures.append(Failure(m["phase"], m["stage"], int(m["n"]), int(m["task"] or 0), error[:2000]))

    phases = []
    for p in Phase:
        attempts = len([1 for n, m in records if m["phase"] == p.value and m["kind"] == "orchestrator"])
        if done[p.value]:
            status = "done"
        elif any(h.active and h.phase == p.value for h in holds):
            status = "held"
        elif any(f.phase == p.value for f in failures):
            status = "failed"
        elif any(n.startswith(p.value + "/") for n in names):
            status = "started"
        elif p is Phase.UNDERSTAND:
            continue  # not a step of the workflow today (its LLM nodes come later)
        else:
            status = "not started"
        phases.append(PhaseRow(p.value, status, attempts))

    others = sorted(str(r.get("run_id")) for r in _where(db, "runs", "video_id", video_id) if r.get("run_id"))
    render = final_render(storage, prefix)
    delivered = delivered_copy(storage, output_bucket, video_id, run, render) if output_bucket else None
    estimates = {p.value: reprocess_estimate(storage, prefix, p) for p in REPROCESS_PHASES}
    reviews = reviews_for(db, run)
    return RunView(
        run_id=run, video_id=video_id, prefix=prefix, video=_doc(db, "videos", video_id) or {},
        orchestration=_doc(db, "orchestrations", run) or {}, phases=phases, holds=holds, failures=failures,
        render=render, qc=_qc(storage, prefix, names), reviews=reviews,
        other_runs=[r for r in others if r != run], delivered_uri=delivered, estimates=estimates,
        outcomes=outcomes_for(db, reviews),
    )  # fmt: skip


def fmt_time(value: Any) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M UTC")
    return str(value or "")
