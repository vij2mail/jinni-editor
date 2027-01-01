"""Card-drawing spans from the manual review (owner decision Dec 31, 2026; automatic detection is parked).

review-ui saves every confirmed version as a create-only ``card_drawing_reviews/{review_id}`` record
(``CardDrawingReview``). When a run's decisions are committed, ``ReviewedCardDrawing`` (a
``DecisionSource`` wrapper) looks up the NEWEST record for the recording (same video, same source SHA-256)
and lets it supply ``EditDecisions.card_drawing`` with ``card_drawing_status = "confirmed"`` and the
record's id. Without a record the decisions stay as their source made them: a reviewed decisions file is
confirmed (as before), anything marked ``unverified`` stays unverified, and the plan builder then places
no B-roll and no info cards.

New cloud runs default to UNVERIFIED (owner decision Dec 31, 2026, 19:54). A cloud run is a run whose
decisions are committed for the cloud flow: every run callback-api drives (intake-api uploads,
``orchestrate.py cloud-start``, reprocess forks: ``orchestrations/{run}.cloud``), and every commit that
hands a run to it (``e2e_dev``, ``cloud_smoke``, ``cloud_validate``, ``dev_run seed-decisions --cloud``,
and ``dev_run seed-decisions`` / ``orchestrate.py run|resume`` for a run already marked cloud). For those,
card drawing is ``confirmed`` only when

1. the newest ``CardDrawingReview`` for the recording (same video, same source SHA-256) confirms the timing
   (it has spans, or ``no_card_drawing_confirmed``): its spans are used, with its id; or
2. without any review, the decisions file itself states ``"card_drawing_status": "confirmed"`` (a person
   wrote the key in the file; a missing key, the contract's default, does not count).

Anything else is committed as ``unverified`` (the file's spans kept as they are): no B-roll, no info cards.
Laptop runs that are not cloud runs (``orchestrate.py run`` without ``cloud-start``, ``dev_run`` runs, the
golden graph) keep the contract's default: a reviewed file without the key stays confirmed, byte for byte.

The model's suggestions (the shadow retakes node's ``card_drawing`` in ``4-decisions/shadow/retakes.json``)
are only ever a starting point shown in review-ui; they never reach the decisions by themselves.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import ValidationError
from shree_contracts import CardDrawingReview, EditDecisions, Phase

from shree_orchestrator.decisions import Decided, DecisionContext, DecisionError, DecisionSource
from shree_orchestrator.layout import Storage, join, phase_dir

COLLECTION = "card_drawing_reviews"
OVERLAYS_OFF_NOTE = "overlays disabled: card-drawing timing unverified (no B-roll, no info cards)"
CLOUD_DEFAULT_NOTE = (
    "new cloud run: no confirmed card-drawing review for this recording and the decisions file does not "
    'state "card_drawing_status": "confirmed", so card drawing is unverified (confirm it in review-ui)'
)


class CardDrawingReviews(Protocol):
    def history(self, video_id: str) -> list[CardDrawingReview]:
        """Every valid record for the video, newest first."""
        ...


def newest(reviews: CardDrawingReviews, video_id: str, source_sha256: str) -> CardDrawingReview | None:
    """The current confirmed version for this recording (records for another source file never count)."""
    return next((r for r in reviews.history(video_id) if r.source_sha256 == source_sha256), None)


def explicitly_confirmed(decisions: EditDecisions) -> bool:
    """The decisions' source stated ``card_drawing_status: "confirmed"`` itself (the key was written in the
    file or passed explicitly), as opposed to the contract's default for a missing key."""
    return "card_drawing_status" in decisions.model_fields_set and decisions.card_drawing_confirmed


def valid_reviews(rows: Any) -> list[CardDrawingReview]:
    out = []
    for row in rows:
        try:
            out.append(CardDrawingReview.model_validate(row))
        except ValidationError:
            continue  # not a review-ui record: never a confirmation
    return sorted(out, key=lambda r: (r.at, r.review_id), reverse=True)


class FirestoreCardDrawingReviews:
    """Reads ``card_drawing_reviews/`` (the client is made on first use: building needs no credentials)."""

    def __init__(self, client: Any = None, project: str | None = None) -> None:
        self._client, self.project = client, project

    @property
    def client(self) -> Any:
        if self._client is None:
            from google.cloud import firestore

            self._client = firestore.Client(project=self.project)
        return self._client

    def history(self, video_id: str) -> list[CardDrawingReview]:
        from google.cloud.firestore_v1.base_query import FieldFilter

        query = self.client.collection(COLLECTION).where(filter=FieldFilter("video_id", "==", video_id))
        return valid_reviews(s.to_dict() or {} for s in query.stream())


@dataclass
class MemoryCardDrawingReviews:
    records: list[CardDrawingReview]

    def history(self, video_id: str) -> list[CardDrawingReview]:
        return valid_reviews(r.model_dump() for r in self.records if r.video_id == video_id)


def _with_status(decisions: EditDecisions, status: str) -> EditDecisions:
    data = decisions.model_dump(mode="json") | {"card_drawing_status": status, "card_drawing_review": None}
    return EditDecisions.model_validate(data)


def apply_review(decisions: EditDecisions, review: CardDrawingReview | None) -> EditDecisions:
    """``decisions`` with the review's spans as confirmed card_drawing (unchanged without a review)."""
    if review is None:
        return decisions
    if review.video_id != decisions.videoId or review.source_sha256 != decisions.sourceSha256:
        raise DecisionError(f"card-drawing review {review.review_id} is for another recording")
    if not review.confirms_timing:
        raise DecisionError(
            f"card-drawing review {review.review_id} has no spans and no 'no card drawing' confirmation"
        )
    data = decisions.model_dump(mode="json")
    data |= {
        "card_drawing": [s.model_dump(mode="json") for s in review.spans],
        "card_drawing_status": "confirmed",
        "card_drawing_review": review.review_id,
    }
    return EditDecisions.model_validate(data)


def confirmed_decisions(
    decisions: EditDecisions, reviews: CardDrawingReviews | None, *, cloud: bool = False
) -> tuple[EditDecisions, str | None]:
    """(decisions with the newest confirmed review applied, a note for people or None).

    ``cloud``: the decisions are for a cloud run (see the module doc): without a confirming review they
    are ``confirmed`` only if their source stated it explicitly, else ``unverified``."""
    review = newest(reviews, decisions.videoId, decisions.sourceSha256) if reviews is not None else None
    if review is not None and not review.confirms_timing:  # a version-1 record with no spans
        out = _with_status(decisions, "unverified")
        return out, (
            f"card drawing: the newest version ({review.review_id}) has no spans and no 'no card drawing' "
            f"confirmation; {OVERLAYS_OFF_NOTE} (save a new version in review-ui)"
        )
    out = apply_review(decisions, review)
    if review is not None:
        what = (
            f"{len(review.spans)} span(s)"
            if review.spans
            else "no card drawing in this recording (explicitly confirmed)"
        )
        return out, (
            f"card drawing: {what} confirmed by {review.reviewer} "
            f"({review.review_id}) replace the source's {len(decisions.card_drawing)} span(s)"
        )
    if cloud and not explicitly_confirmed(decisions):
        if decisions.card_drawing_confirmed:
            out = _with_status(decisions, "unverified")
        return out, f"{OVERLAYS_OFF_NOTE}; {CLOUD_DEFAULT_NOTE}"
    if not out.card_drawing_confirmed:
        return out, OVERLAYS_OFF_NOTE
    if cloud:
        return out, 'card drawing: confirmed by the decisions file ("card_drawing_status": "confirmed")'
    return out, None


@dataclass
class ReviewedCardDrawing:
    """Wraps the run's decision source: the newest confirmed card-drawing review supplies card_drawing."""

    authority: DecisionSource
    reviews: CardDrawingReviews | None
    #: whether a run is a cloud run (new cloud runs default to unverified): True for every run (callback-api,
    #: e2e_dev), or a lookup by run id (``orchestrate.py``: ``orchestrations/{run}.cloud``)
    cloud: bool | Callable[[str], bool] = False

    def is_cloud(self, run_id: str) -> bool:
        return self.cloud(run_id) if callable(self.cloud) else self.cloud

    def decide(self, ctx: DecisionContext) -> Decided | None:
        decided = self.authority.decide(ctx)
        if decided is None:
            return None
        cloud = self.is_cloud(ctx.run_id)
        decided.decisions, note = confirmed_decisions(decided.decisions, self.reviews, cloud=cloud)
        if note:
            decided.notes.append(note)
        if decided.decisions.card_drawing_review:
            decided.source = f"{decided.source}+card-drawing:{decided.decisions.card_drawing_review}"
        elif cloud:
            decided.source = f"{decided.source}+card-drawing:{decided.decisions.card_drawing_status}"
        return decided


# ---- the model's suggestions (read-only, for review-ui) ---------------------------------------------------
@dataclass(frozen=True)
class Suggestions:
    uri: str
    sha256: str
    spans: list[dict[str, Any]]  # {"start", "end", "reason"}
    error: str | None = None


def suggestions_uri(work_prefix: str) -> str:
    return join(phase_dir(work_prefix, Phase.DECISIONS), "shadow", "retakes.json")


def read_suggestions(storage: Storage, work_prefix: str) -> Suggestions | None:
    """The shadow retakes node's card_drawing proposals for this run (None when it did not run)."""
    uri = suggestions_uri(work_prefix)
    if storage.stat(uri) is None:
        return None
    data = storage.read_bytes(uri)
    digest = hashlib.sha256(data).hexdigest()
    try:
        record = json.loads(data)
    except ValueError as e:
        return Suggestions(uri, digest, [], f"unreadable: {e}")
    spans = []
    for item in record.get("card_drawing") or []:
        try:
            a, b = float(item["start"]), float(item["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if b > a:
            spans.append({"start": a, "end": b, "reason": str(item.get("reason") or "")[:300]})
    return Suggestions(uri, digest, sorted(spans, key=lambda s: s["start"]), record.get("error"))
