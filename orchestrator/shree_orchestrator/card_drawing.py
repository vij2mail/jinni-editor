"""Card-drawing spans from the manual review (owner decision Dec 31, 2026; automatic detection is parked).

review-ui saves every confirmed version as a create-only ``card_drawing_reviews/{review_id}`` record
(``CardDrawingReview``). When a run's decisions are committed, ``ReviewedCardDrawing`` (a
``DecisionSource`` wrapper) looks up the NEWEST record for the recording (same video, same source SHA-256)
and lets it supply ``EditDecisions.card_drawing`` with ``card_drawing_status = "confirmed"`` and the
record's id. Without a record the decisions stay as their source made them: a reviewed decisions file is
confirmed (as before), anything marked ``unverified`` stays unverified, and the plan builder then places
no B-roll and no info cards.

The model's suggestions (the shadow retakes node's ``card_drawing`` in ``4-decisions/shadow/retakes.json``)
are only ever a starting point shown in review-ui; they never reach the decisions by themselves.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import ValidationError
from shree_contracts import CardDrawingReview, EditDecisions, Phase

from shree_orchestrator.decisions import Decided, DecisionContext, DecisionError, DecisionSource
from shree_orchestrator.layout import Storage, join, phase_dir

COLLECTION = "card_drawing_reviews"
OVERLAYS_OFF_NOTE = "overlays disabled: card-drawing timing unverified (no B-roll, no info cards)"


class CardDrawingReviews(Protocol):
    def history(self, video_id: str) -> list[CardDrawingReview]:
        """Every valid record for the video, newest first."""
        ...


def newest(reviews: CardDrawingReviews, video_id: str, source_sha256: str) -> CardDrawingReview | None:
    """The current confirmed version for this recording (records for another source file never count)."""
    return next((r for r in reviews.history(video_id) if r.source_sha256 == source_sha256), None)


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


def apply_review(decisions: EditDecisions, review: CardDrawingReview | None) -> EditDecisions:
    """``decisions`` with the review's spans as confirmed card_drawing (unchanged without a review)."""
    if review is None:
        return decisions
    if review.video_id != decisions.videoId or review.source_sha256 != decisions.sourceSha256:
        raise DecisionError(f"card-drawing review {review.review_id} is for another recording")
    data = decisions.model_dump(mode="json")
    data |= {
        "card_drawing": [s.model_dump(mode="json") for s in review.spans],
        "card_drawing_status": "confirmed",
        "card_drawing_review": review.review_id,
    }
    return EditDecisions.model_validate(data)


def confirmed_decisions(
    decisions: EditDecisions, reviews: CardDrawingReviews | None
) -> tuple[EditDecisions, str | None]:
    """(decisions with the newest confirmed review applied, a note for people or None)."""
    review = newest(reviews, decisions.videoId, decisions.sourceSha256) if reviews is not None else None
    out = apply_review(decisions, review)
    if review is not None:
        return out, (
            f"card drawing: {len(review.spans)} span(s) confirmed by {review.reviewer} "
            f"({review.review_id}) replace the source's {len(decisions.card_drawing)}"
        )
    if not out.card_drawing_confirmed:
        return out, OVERLAYS_OFF_NOTE
    return out, None


@dataclass
class ReviewedCardDrawing:
    """Wraps the run's decision source: the newest confirmed card-drawing review supplies card_drawing."""

    authority: DecisionSource
    reviews: CardDrawingReviews | None

    def decide(self, ctx: DecisionContext) -> Decided | None:
        decided = self.authority.decide(ctx)
        if decided is None:
            return None
        decided.decisions, note = confirmed_decisions(decided.decisions, self.reviews)
        if note:
            decided.notes.append(note)
        if decided.decisions.card_drawing_review:
            decided.source = f"{decided.source}+card-drawing:{decided.decisions.card_drawing_review}"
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
