"""The "Card drawing" page's data (owner decision Dec 31, 2026: automatic card-drawing detection is parked;
the spans come from this manual review). Read-only, like ``runs.py``: nothing here writes anywhere.

What the page shows for one run:

- the reading's bounds (``1-intake/sections.json``, listed by the intake manifest): every span must be
  inside them;
- the model's suggestions, if the shadow retakes node ran (``4-decisions/shadow/retakes.json``);
- the confirmed versions saved before for this recording (``card_drawing_reviews/``, newest first);
- the card drawing of the committed decisions (``4-decisions``), when they are committed;
- a preview: a short-lived signed URL of the proxy (``1-intake/proxy.mp4``) when intake made one.

Saving is the app's (``app.py``): a NEW create-only ``CardDrawingReview`` each time.

Two ways to save (owner decision Dec 31, 2026, 19:54):

- **save**: the run's decisions are not committed yet (it waits for them): the version is used when they are.
- **save and reprocess**: the run's decisions are committed (it rendered, or stopped after committing them).
  They are never changed: the version is saved together with a reprocess request from "Editing decisions"
  (``ReviewDoc.card_drawing_review``, confirmation + notes + the budget check of every reprocess). The new run
  reuses intake and analysis and gets these decisions with the newest confirmed version applied. Offered
  only where a reprocess is (awaiting approval, failed, held, rejected); never for an approved or delivered
  render.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError
from shree_contracts import CardDrawingReview, EditDecisions, Phase, PhaseManifest, Sections
from shree_contracts.analysis import SectionKind
from shree_orchestrator.budget import Estimate
from shree_orchestrator.card_drawing import COLLECTION, Suggestions, read_suggestions, valid_reviews
from shree_orchestrator.layout import Storage, manifest_uri

from review_ui.runs import RunView

#: runs whose decisions may still take the confirmed spans (or whose next run will, after a reprocess)
BLOCKED_STATES = {"retired": "This run was retired.",
                  "reprocessed": "This run was reprocessed: confirm the spans on the new run.",
                  "delivered": "This run is delivered; a delivered output is never replaced."}  # fmt: skip
SAVE, REPROCESS = "save", "reprocess"
ADD_ROWS = 3


@dataclass
class Row:
    start: str
    end: str
    reason: str = ""

    @classmethod
    def of(cls, start: float, end: float, reason: str = "") -> Row:
        return cls(f"{start:.3f}", f"{end:.3f}", reason)


@dataclass
class CardDrawingView:
    run_id: str
    video_id: str
    prefix: str
    source_sha256: str | None
    reading: tuple[float, float] | None
    suggestions: Suggestions | None
    history: list[CardDrawingReview]
    committed: list[tuple[float, float, str]] | None  # the committed decisions' card drawing, if committed
    committed_status: str | None
    proxy_uri: str | None
    state: str
    problems: list[str] = field(default_factory=list)
    run: RunView | None = None  # the run page's view: whether a reprocess is possible, its estimate

    @property
    def estimate(self) -> Estimate | None:
        """What a new run from "Editing decisions" is expected to cost (shree_orchestrator.budget)."""
        return self.run.estimates.get(Phase.DECISIONS.value) if self.run else None

    @property
    def latest(self) -> CardDrawingReview | None:
        return self.history[0] if self.history else None

    @property
    def decisions_committed(self) -> bool:
        return self.committed is not None

    @property
    def mode(self) -> str:
        """``save`` (decisions not committed yet) or ``reprocess`` (committed: never changed; a NEW run)."""
        return REPROCESS if self.decisions_committed else SAVE

    @property
    def blocked_reason(self) -> str | None:
        if self.reading is None or self.source_sha256 is None:
            return "Intake has not finished: the reading's bounds are not known yet."
        if self.state in BLOCKED_STATES:
            return BLOCKED_STATES[self.state]
        if self.mode == REPROCESS:
            if self.run is None:
                return "This run's decisions are committed; its run page could not be read."
            if self.run.delivered_uri is not None:
                return BLOCKED_STATES["delivered"]
            if not self.run.can_reprocess:
                if self.run.approved is not None or self.run.pending_approval is not None:
                    return self.run.blocked_reason()
                return ("This run's decisions are committed and the run is still going: card drawing changes "
                        "only through a reprocess, once the run stops (awaiting approval, failed, held or "
                        "rejected).")  # fmt: skip
        return None

    @property
    def can_save(self) -> bool:
        return self.blocked_reason is None

    def base(self, start: str | None) -> tuple[str, list[Row]]:
        """(what the form starts from, its rows): the newest confirmed version unless the reviewer asked
        for the suggestions or the committed decisions."""
        if start == "suggestions" and self.suggestions and self.suggestions.spans:
            return f"suggestions:{self.suggestions.sha256}", [
                Row.of(s["start"], s["end"], s["reason"]) for s in self.suggestions.spans
            ]
        if start == "decisions" and self.committed:
            return "decisions", [Row.of(a, b, r) for a, b, r in self.committed]
        if self.latest is not None and start in (None, "latest"):
            return f"review:{self.latest.review_id}", [
                Row.of(s.start, s.end, s.reason) for s in self.latest.spans
            ]
        if self.suggestions and self.suggestions.spans:
            return self.base("suggestions")
        if self.committed:
            return self.base("decisions")
        return "empty", []


def _manifest(storage: Storage, uri: str) -> PhaseManifest | None:
    if storage.stat(uri) is None:
        return None
    try:
        return PhaseManifest.model_validate_json(storage.read_bytes(uri))
    except ValidationError:
        return None


def history(db: Any, video_id: str, source_sha256: str | None) -> list[CardDrawingReview]:
    from google.cloud.firestore_v1.base_query import FieldFilter

    rows = db.collection(COLLECTION).where(filter=FieldFilter("video_id", "==", video_id)).stream()
    return [r for r in valid_reviews(s.to_dict() or {} for s in rows) if r.source_sha256 == source_sha256]


def load(db: Any, storage: Storage, prefix: str, run_id: str, video_id: str, state: str,
         run: RunView | None = None) -> CardDrawingView:  # fmt: skip
    problems: list[str] = []
    reading, sha, proxy = None, None, None
    intake = _manifest(storage, manifest_uri(prefix, Phase.INTAKE))
    if intake is not None:
        named = {o.uri.rsplit("/", 1)[-1]: o for o in intake.outputs}
        if "sections.json" in named:
            try:
                sections = Sections.model_validate_json(storage.read_bytes(named["sections.json"].uri))
                reading = (
                    round(sections.seconds(SectionKind.READING)[0], 3),
                    round(sections.seconds(SectionKind.END_CARD)[0], 3),
                )
                sha = sections.sourceSha256
            except (ValidationError, OSError) as e:
                problems.append(f"sections.json unreadable: {e}")
        if "proxy.mp4" in named:
            proxy = named["proxy.mp4"].uri
    committed, committed_status = None, None
    decided = _manifest(storage, manifest_uri(prefix, Phase.DECISIONS))
    if decided is not None and decided.outputs:
        try:
            d = EditDecisions.model_validate_json(storage.read_bytes(decided.outputs[0].uri))
            committed = [(c.start, c.end, c.reason) for c in d.card_drawing]
            committed_status = d.card_drawing_status
        except (ValidationError, OSError) as e:
            problems.append(f"committed decisions unreadable: {e}")
            committed = []
    suggestions = read_suggestions(storage, prefix)
    return CardDrawingView(
        run_id=run_id, video_id=video_id, prefix=prefix, source_sha256=sha, reading=reading,
        suggestions=suggestions, history=history(db, video_id, sha) if sha else [], committed=committed,
        committed_status=committed_status, proxy_uri=proxy, state=state, problems=problems, run=run,
    )  # fmt: skip


def parse_time(text: str) -> float | None:
    """Seconds as ``123.4`` or ``m:ss.s`` (``2:03.4``); None when it is not a finite time >= 0."""
    text = text.strip()
    try:
        if ":" in text:
            m, s = text.split(":", 1)
            value = int(m) * 60 + float(s) if m.strip().isdigit() and float(s) < 60 else math.nan
        else:
            value = float(text)
    except ValueError:
        return None
    return round(value, 3) if math.isfinite(value) and value >= 0 else None


def parse_rows(form: dict[str, str], max_rows: int) -> tuple[list[Row], list[dict[str, Any]], list[str]]:
    """(rows as typed, spans kept, problems). A row ticked 'remove' or left empty is dropped."""
    rows, spans, problems = [], [], []
    for i in range(max_rows):
        start, end = form.get(f"start_{i}", "").strip(), form.get(f"end_{i}", "").strip()
        reason = form.get(f"reason_{i}", "").strip()[:300]
        if not start and not end:
            continue
        if form.get(f"remove_{i}") == "yes":
            continue
        rows.append(Row(start, end, reason))
        a, b = parse_time(start), parse_time(end)
        if a is None or b is None:
            problems.append(f"row {i + 1}: start and end must be times in seconds (or m:ss.s)")
            continue
        spans.append({"start": a, "end": b, "reason": reason or "card drawing"})
    return rows, sorted(spans, key=lambda s: s["start"]), problems
