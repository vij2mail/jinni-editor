"""review-ui (M5-02): the owner's approval page, behind IAP. Cloud Run service, DEV.

    GET  /                          videos with their processing status (newest first)
    GET  /videos/{video_id}         -> the video's current run
    GET  /runs/{run_id}             the run: status, phases, holds to act on, preview, QC + stills, history
    GET  /runs/{run_id}/qc/{name}   a QC image the run's 7-qc manifest lists (streamed, private)
    GET  /runs/{run_id}/download    -> a short-lived signed URL of the APPROVED render (attachment): the
                                    DELIVERED copy in the output bucket once delivery made one (owner
                                    decision Dec 30), the work bucket's render only before that
    POST /runs/{run_id}/review      approve | reject (notes) | reprocess (notes + start phase): one
                                    create-only record
    GET  /runs/{run_id}/card-drawing  the card-drawing spans to confirm (owner decision Dec 31, 2026:
                                    automatic detection parked): suggestions, earlier confirmed versions,
                                    the committed decisions' spans, a preview of the proxy
    POST /runs/{run_id}/card-drawing  add / remove / correct spans, note + "I checked these against the
                                    video": a NEW create-only card_drawing_reviews/ record (each save is a
                                    version; the newest is current; removing a span = a version without it;
                                    no spans needs "There is no card drawing in this recording" too). Once
                                    the run's decisions are committed: only "Save and reprocess from
                                    decisions" (the version + a reprocess reviews/ record: confirmation,
                                    estimate, budget); the committed decisions are never changed
    GET  /healthz                   (the only route without IAP: Cloud Run's startup probe)

Rules:

- Every request (but /healthz) must carry a valid IAP assertion (``iap.py``); its ``email`` claim is the
  reviewer. ``SHREE_REVIEW_DEV_USER`` skips IAP for local development only (refused on Cloud Run).
- Read-only on Cloud Storage (work and output buckets): review-ui never writes, copies, publishes or
  deletes an object. The preview and the download are V4 signed GET URLs, minutes long; objects are
  never made public. Delivery itself is the orchestrator's (``shree_orchestrator.delivery``).
- An action is a ``reviews/{review_id}`` document (``ReviewDoc``), created once (Firestore ``create``),
  never changed. Nothing else happens: no publishing, no delivery, no job is started. The final approval
  node (#42) and delivery (#44) read these records; a reprocess is a request a person acts on.
- No deletion of any kind exists here (owner decision, Dec 25, 2026: deletes only after an explicit
  confirmation; this app offers none).
- Forms are same-origin only (Origin / Sec-Fetch-Site checked): IAP's cookie must not let another site
  post an approval.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from importlib import resources
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from jinja2 import Environment, PackageLoader, select_autoescape
from pydantic import ValidationError
from shree_contracts import (
    CARD_DRAWING_MAX_S,
    CARD_DRAWING_MIN_S,
    REPROCESS_PHASES,
    CardDrawingReview,
    CardDrawingSource,
    Phase,
    ReviewAction,
    ReviewDoc,
)
from shree_contracts.card_drawing import MAX_SPANS, span_problems
from shree_orchestrator.budget import budget_refusal
from shree_orchestrator.layout import Storage

from review_ui import card_drawing as cdr
from review_ui import runs
from review_ui.iap import HEADER, IapError, IapVerifier, Identity
from review_ui.settings import Settings
from review_ui.signing import GcsSigner, Signer

log = logging.getLogger("review_ui")

MAX_FORM_BYTES = 16 * 1024
MAX_CARD_FORM_BYTES = 64 * 1024  # up to MAX_SPANS rows of start/end/reason
CSP = (
    "default-src 'none'; style-src 'self'; img-src 'self'; media-src https://storage.googleapis.com; "
    "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "Referrer-Policy": "no-referrer",  # signed URLs must not leak through Referer
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}
STATUS_LABELS = {
    "queued": "Queued", "running": "Processing", "waiting": "Waiting", "awaiting_approval": "Ready to review",
    "approved": "Approved", "rejected": "Rejected", "failed": "Failed", "retired": "Retired",
    "delivered": "Delivered",
}  # fmt: skip
#: what a reviewer picks as the start of a reprocess (the earlier phases are reused by the new run)
REPROCESS_LABELS = {
    Phase.ANALYSIS: "Analysis (transcript, words, pauses) and everything after",
    Phase.DECISIONS: "Editing decisions (retakes, cards, B-roll) and everything after",
    Phase.ASSETS: "Assets (plan, graphics, subtitles) and the render",
    Phase.RENDER: "Render only",
}


class Deps:
    """The cloud wiring, built on first use (so importing the app needs no credentials)."""

    def __init__(self, settings: Settings | None, db: Any, storage: Storage | None, signer: Signer | None,
                 verifier: Any) -> None:  # fmt: skip
        self._settings, self._db, self._storage, self._signer, self._verifier = (
            settings,
            db,
            storage,
            signer,
            verifier,
        )

    @property
    def settings(self) -> Settings:
        if self._settings is None:
            self._settings = Settings.from_env()
        return self._settings

    @property
    def db(self) -> Any:
        if self._db is None:
            from google.cloud import firestore

            self._db = firestore.Client(project=self.settings.project)
        return self._db

    @property
    def storage(self) -> Storage:
        if self._storage is None:
            from shree_orchestrator.gcs import GcsStore

            self._storage = GcsStore()
        return self._storage

    @property
    def signer(self) -> Signer:
        if self._signer is None:
            self._signer = GcsSigner()
        return self._signer

    def identify(self, request: Request) -> Identity:
        s = self.settings
        if s.dev_user:
            return Identity(email=s.dev_user, subject="dev")
        if self._verifier is None:
            assert s.iap_audience
            self._verifier = IapVerifier(s.iap_audience)
        who: Identity = self._verifier(request.headers.get(HEADER))
        return who


def _env() -> Environment:
    env = Environment(loader=PackageLoader("review_ui", "templates"), autoescape=select_autoescape(["html"]))
    env.filters["mmss"] = runs.mmss
    env.filters["when"] = runs.fmt_time
    env.globals["status_label"] = lambda s: STATUS_LABELS.get(str(s or ""), str(s or "unknown"))
    env.globals["reprocess_phases"] = [(p.value, REPROCESS_LABELS[p]) for p in REPROCESS_PHASES]
    return env


def _same_origin(request: Request) -> bool:
    site = request.headers.get("sec-fetch-site")
    if site is not None and site != "same-origin":
        return False
    origin = request.headers.get("origin")
    if origin is None or origin == "null":
        return site == "same-origin"
    return urlsplit(origin).netloc == request.headers.get("host", "")


def create_app(
    settings: Settings | None = None,
    *,
    db: Any = None,
    storage: Storage | None = None,
    signer: Signer | None = None,
    verifier: Any = None,
    now: Any = None,
) -> FastAPI:
    app = FastAPI(title="review-ui", docs_url=None, redoc_url=None, openapi_url=None)
    deps = Deps(settings, db, storage, signer, verifier)
    templates = _env()
    clock = now or (lambda: datetime.now(UTC))
    css = resources.files("review_ui").joinpath("static/style.css").read_bytes()

    def page(request: Request, name: str, code: int = 200, **ctx: Any) -> HTMLResponse:
        html = templates.get_template(name).render(user=getattr(request.state, "user", None), **ctx)
        return HTMLResponse(html, status_code=code)

    def error(request: Request, status: int, message: str) -> HTMLResponse:
        return page(request, "error.html", status, status=status, message=message)

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Response:
        if request.url.path == "/healthz":
            return await call_next(request)  # type: ignore[no-any-return]
        try:
            who = deps.identify(request)
        except IapError as e:
            log.warning("refused %s %s: %s", request.method, request.url.path, e)
            resp: Response = PlainTextResponse("Sign in through the review page (IAP).", status_code=401)
        else:
            allow = deps.settings.reviewers
            if allow and who.email not in allow:
                log.warning("refused %s: not a reviewer", who.email)
                resp = PlainTextResponse("Not on the reviewers list.", status_code=403)
            else:
                request.state.user = who.email
                resp = await call_next(request)
        for k, v in SECURITY_HEADERS.items():
            resp.headers.setdefault(k, v)
        return resp

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/static/style.css")
    async def style() -> Response:
        return Response(css, media_type="text/css")

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        return page(request, "index.html", videos=runs.list_videos(deps.db))

    @app.get("/videos/{video_id}")
    def video(request: Request, video_id: str) -> Response:
        if not runs.VIDEO_ID.match(video_id):
            return error(request, 404, "No such video.")
        snap = deps.db.collection("videos").document(video_id).get()
        current = (snap.to_dict() or {}).get("current_run") if snap.exists else None
        if not current:
            return error(request, 404, "This video has no run yet.")
        try:
            target = runs.run_path(str(current))
        except ValueError:
            return error(request, 404, "This video has no valid run.")
        return RedirectResponse(target, status_code=303)

    def load(run_id: str) -> runs.RunView | None:
        if not runs.RUN_ID.fullmatch(run_id):
            return None
        s = deps.settings
        return runs.load_run(deps.db, deps.storage, s.work_bucket, run_id, s.output_bucket)

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def run_page(request: Request, run_id: str, done: str | None = None) -> HTMLResponse:
        view = load(run_id)
        if view is None:
            return error(request, 404, "No such run.")
        preview = None
        if view.render is not None:
            preview = deps.signer.sign(view.render.uri, deps.settings.preview_ttl_s, content_type="video/mp4")
        return page(request, "run.html", run=view, preview=preview, cap=deps.settings.max_cost_usd,
                    done=done if done in {a.value for a in ReviewAction} else None)  # fmt: skip

    @app.get("/runs/{run_id}/qc/{name:path}")
    def qc_image(request: Request, run_id: str, name: str) -> Response:
        view_run = (
            deps.db.collection("runs").document(run_id).get() if runs.RUN_ID.fullmatch(run_id) else None
        )
        if view_run is None or not view_run.exists:
            return error(request, 404, "No such run.")
        video_id = str((view_run.to_dict() or {}).get("video_id", ""))
        if not runs.VIDEO_ID.match(video_id):
            return error(request, 404, "No such run.")
        prefix = f"gs://{deps.settings.work_bucket}/{video_id}/{run_id}"
        uri = runs.qc_image_uri(deps.storage, prefix, name)
        kind = runs.image_type(name)
        if uri is None or kind is None:
            return error(request, 404, "No such QC image.")
        return Response(deps.storage.read_bytes(uri), media_type=kind,
                        headers={"Cache-Control": "private, max-age=300"})  # fmt: skip

    @app.get("/runs/{run_id}/download")
    def download(request: Request, run_id: str) -> Response:
        view = load(run_id)
        if view is None:
            return error(request, 404, "No such run.")
        if view.render is None or (view.approved is None and view.delivered_uri is None):
            return error(request, 409, "Only an approved render can be downloaded.")
        name = f"{view.video_id}_{view.render.sha256[:8]}_approved.mp4"
        # once delivered, the copy in the output bucket (kept; the work bucket forgets after 30 days)
        uri = view.delivered_uri or view.render.uri
        url = deps.signer.sign(uri, deps.settings.download_ttl_s, filename=name, content_type="video/mp4")
        log.info("download of approved render %s by %s", uri, request.state.user)
        return RedirectResponse(url, status_code=303)

    @app.post("/runs/{run_id}/review")
    async def review(request: Request, run_id: str) -> Response:
        if not _same_origin(request):
            return error(request, 403, "Forms are accepted from this site only.")
        body = await request.body()
        if len(body) > MAX_FORM_BYTES:
            return error(request, 413, "Too much text.")
        form = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace"), max_num_fields=10).items()}
        try:
            action = ReviewAction(form.get("action", ""))
        except ValueError:
            return error(request, 400, "Unknown action.")
        view = load(run_id)
        if view is None:
            return error(request, 404, "No such run.")
        notes = (form.get("notes") or "").strip() or None
        allowed = {ReviewAction.APPROVE: view.can_approve, ReviewAction.REJECT: view.can_reject,
                   ReviewAction.REPROCESS: view.can_reprocess}[action]  # fmt: skip
        if not allowed:
            return error(request, 409, view.blocked_reason() or f"{action.value} is not possible now.")
        judged = view.render  # reprocess: the render it asks to replace, if there is one
        if action in (ReviewAction.APPROVE, ReviewAction.REJECT):
            assert view.render is not None
            if form.get("render_sha256") != view.render.sha256:
                return error(
                    request, 409, "The render changed since this page was loaded. Reload and look again."
                )
        if action is ReviewAction.APPROVE and form.get("confirm") != "watched":
            return error(request, 400, "Tick 'I watched the edit' to approve.")
        start, estimate = None, None
        if action is ReviewAction.REPROCESS:  # a NEW run starts here (approval node, #42)
            start = next((p for p in REPROCESS_PHASES if p.value == form.get("reprocess_from")), None)
            if start is None:
                return error(request, 400, "Choose where the reprocessing starts.")
            if form.get("confirm_new_run") != "yes":
                return error(request, 400, "Tick 'Start a NEW run' to confirm the reprocessing and its cost.")
            estimate = view.estimates[start.value].usd
            refusal = budget_refusal(view.estimates[start.value], deps.settings.max_cost_usd)
            if refusal:
                return error(request, 409, f"Not recorded, over budget: {refusal}.")
        at = clock()
        review_id = f"{run_id}.{at:%Y%m%dT%H%M%S%fZ}.{action.value}"
        try:
            doc = ReviewDoc(review_id=review_id, video_id=view.video_id, run_id=run_id, action=action,
                            reviewer=request.state.user, notes=notes,
                            render_uri=judged.uri if judged else None,
                            render_sha256=judged.sha256 if judged else None,
                            qc_result=view.qc.result if view.qc else None, reprocess_from=start,
                            reprocess_confirmed=True if start else None, reprocess_estimate_usd=estimate,
                            at=at)  # fmt: skip
        except ValidationError as e:
            msg = "; ".join(str(x.get("msg", "")) for x in e.errors()[:3])
            return error(request, 400, f"Not recorded: {msg}")
        try:
            deps.db.collection("reviews").document(review_id).create(doc.model_dump(mode="python"))
        except Exception as e:
            if type(e).__name__ != "AlreadyExists":
                raise
            return error(request, 409, "This action was already recorded.")
        log.info("review %s: %s on %s by %s", review_id, action.value, run_id, doc.reviewer)
        return RedirectResponse(f"{runs.run_path(view.run_id)}?done={action.value}", status_code=303)

    # ---- card drawing (manual review; owner decision Dec 31, 2026) -----------------------------------
    def card_view(run_id: str) -> cdr.CardDrawingView | None:
        if not runs.RUN_ID.fullmatch(run_id):
            return None
        doc = deps.db.collection("runs").document(run_id).get()
        video_id = str((doc.to_dict() or {}).get("video_id", "")) if doc.exists else ""
        if not runs.VIDEO_ID.match(video_id):
            return None
        orch = deps.db.collection("orchestrations").document(run_id).get()
        state = str((orch.to_dict() or {}).get("state") or "") if orch.exists else ""
        prefix = f"gs://{deps.settings.work_bucket}/{video_id}/{run_id}"
        return cdr.load(deps.db, deps.storage, prefix, run_id, video_id, state, run=load(run_id))

    def card_page(request: Request, view: cdr.CardDrawingView, base: str, rows: list[cdr.Row], *,
                  code: int = 200, errors: list[str] | None = None, notes: str = "",
                  done: bool = False) -> HTMLResponse:  # fmt: skip
        preview = None
        if view.proxy_uri:
            preview = deps.signer.sign(view.proxy_uri, deps.settings.preview_ttl_s, content_type="video/mp4")
        rows = rows[:MAX_SPANS]
        blanks = [cdr.Row("", "")] * min(cdr.ADD_ROWS, MAX_SPANS + cdr.ADD_ROWS - len(rows))
        return page(request, "card_drawing.html", code, view=view, base=base, rows=rows, blanks=blanks,
                    preview=preview, errors=errors or [], notes=notes, done=done,
                    cap=deps.settings.max_cost_usd, min_s=CARD_DRAWING_MIN_S,
                    max_s=CARD_DRAWING_MAX_S)  # fmt: skip

    @app.get("/runs/{run_id}/card-drawing", response_class=HTMLResponse)
    def card_drawing_page(request: Request, run_id: str, start: str | None = None,
                          done: str | None = None) -> HTMLResponse:  # fmt: skip
        view = card_view(run_id)
        if view is None:
            return error(request, 404, "No such run.")
        base, rows = view.base(start if start in ("latest", "suggestions", "decisions") else None)
        return card_page(request, view, base, rows, done=done == "saved")

    @app.post("/runs/{run_id}/card-drawing")
    async def card_drawing_save(request: Request, run_id: str) -> Response:
        if not _same_origin(request):
            return error(request, 403, "Forms are accepted from this site only.")
        body = await request.body()
        if len(body) > MAX_CARD_FORM_BYTES:
            return error(request, 413, "Too much text.")
        max_rows = MAX_SPANS + cdr.ADD_ROWS
        try:
            parsed = parse_qs(body.decode("utf-8", "replace"), max_num_fields=4 * max_rows + 10)
        except ValueError:
            return error(request, 413, "Too many fields.")
        form = {k: v[0] for k, v in parsed.items()}
        view = card_view(run_id)
        if view is None:
            return error(request, 404, "No such run.")
        if not view.can_save:
            return error(request, 409, view.blocked_reason or "Card drawing cannot be confirmed now.")
        assert view.reading is not None and view.source_sha256 is not None
        latest = view.latest.review_id if view.latest else ""
        if form.get("latest", "") != latest:
            return error(request, 409, "A newer card-drawing version was saved since this page was loaded. "
                                       "Reload and check it.")  # fmt: skip
        base = form.get("base", "empty")
        rows, spans, problems = cdr.parse_rows(form, max_rows)
        notes = (form.get("notes") or "").strip()
        if len(spans) > MAX_SPANS:
            problems.append(f"at most {MAX_SPANS} spans")
        problems += span_problems([(s["start"], s["end"]) for s in spans], view.reading)
        if not notes:
            problems.append("Write a note: what you checked or changed.")
        if form.get("confirm") != "checked":
            problems.append("Tick 'I checked these spans against the video' to save.")
        # zero spans = "no card drawing": its own explicit confirmation (owner decision Dec 31, 19:54)
        none_confirmed = form.get("no_card_drawing") == "confirmed"
        if not spans and not rows and not none_confirmed:
            problems.append("No spans: to save that there is no card drawing, also tick 'There is no card "
                            "drawing in this recording'.")  # fmt: skip
        if spans and none_confirmed:
            problems.append("'There is no card drawing in this recording' is ticked but spans are listed: "
                            "remove the spans or untick it.")  # fmt: skip
        reprocess = view.mode == cdr.REPROCESS
        estimate = view.estimate
        if reprocess:  # committed decisions are never changed: the version goes to a NEW run
            assert view.run is not None and estimate is not None
            same = [(s["start"], s["end"]) for s in spans] == [(a, b) for a, b, _ in view.committed or []]
            if same and view.committed_status == "confirmed":
                problems.append("These are the spans this run was edited with (confirmed): nothing to "
                                "reprocess.")  # fmt: skip
            if form.get("confirm_new_run") != "yes":
                problems.append("Tick 'Start a NEW run from Editing decisions' to confirm the reprocessing "
                                "and its cost.")  # fmt: skip
            refusal = budget_refusal(estimate, deps.settings.max_cost_usd)
            if refusal:
                problems.append(f"Over budget: {refusal}.")
        suggestions_sha = None
        if base.startswith("suggestions:"):
            if view.suggestions is None or base != f"suggestions:{view.suggestions.sha256}":
                problems.append("The suggestions changed since this page was loaded. Reload.")
            else:
                suggestions_sha = view.suggestions.sha256
        if problems:
            return card_page(request, view, base, rows, code=400, errors=problems, notes=notes)
        at = clock()
        review_id = f"{run_id}.{at:%Y%m%dT%H%M%S%fZ}.card-drawing"
        try:
            doc = CardDrawingReview(
                review_id=review_id, video_id=view.video_id, run_id=run_id, source_sha256=view.source_sha256,
                spans=spans, reading_start=view.reading[0], reading_end=view.reading[1],
                source=CardDrawingSource.SUGGESTIONS if suggestions_sha else CardDrawingSource.MANUAL,
                confirmed=True, reviewer=request.state.user, notes=notes,
                based_on_review=base.split(":", 1)[1] if base.startswith("review:") else None,
                suggestions_sha256=suggestions_sha, no_card_drawing_confirmed=none_confirmed, at=at,
            )  # fmt: skip
            request_doc = None
            if reprocess:
                assert view.run is not None and estimate is not None
                judged, qc = view.run.render, view.run.qc
                what = f"{len(spans)} span(s)" if spans else "no card drawing"
                request_doc = ReviewDoc(
                    review_id=f"{run_id}.{at:%Y%m%dT%H%M%S%fZ}.reprocess", video_id=view.video_id,
                    run_id=run_id, action=ReviewAction.REPROCESS, reviewer=request.state.user,
                    notes=f"card drawing changed ({what}, version {review_id}): {notes}"[:4000],
                    render_uri=judged.uri if judged else None,
                    render_sha256=judged.sha256 if judged else None,
                    qc_result=qc.result if qc else None, reprocess_from=Phase.DECISIONS,
                    reprocess_confirmed=True, reprocess_estimate_usd=estimate.usd,
                    card_drawing_review=review_id, at=at,
                )  # fmt: skip
        except ValidationError as e:
            msg = [str(x.get("msg", "")) for x in e.errors()[:3]]
            return card_page(request, view, base, rows, code=400, errors=msg, notes=notes)
        try:
            deps.db.collection(cdr.COLLECTION).document(review_id).create(doc.model_dump(mode="python"))
        except Exception as e:
            if type(e).__name__ != "AlreadyExists":
                raise
            return error(request, 409, "This version was already recorded.")
        log.info("card drawing %s: %d span(s) on %s by %s", review_id, len(spans), run_id, doc.reviewer)
        if request_doc is None:
            return RedirectResponse(f"{runs.run_path(run_id)}/card-drawing?done=saved", status_code=303)
        try:
            deps.db.collection("reviews").document(request_doc.review_id).create(
                request_doc.model_dump(mode="python")
            )
        except Exception as e:
            if type(e).__name__ != "AlreadyExists":
                raise
            return error(request, 409, "This reprocess was already recorded.")
        log.info("review %s: reprocess from decisions on %s by %s", request_doc.review_id, run_id,
                 request_doc.reviewer)  # fmt: skip
        return RedirectResponse(f"{runs.run_path(run_id)}?done=reprocess", status_code=303)

    return app


app = create_app()
