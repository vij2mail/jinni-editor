"""``card_drawing_reviews/{review_id}``: a person's confirmed card-drawing spans for one recording.

Owner decision (Dec 31, 2026): automatic card-drawing detection is parked. The spans come from a
manual review in review-ui: a reviewer starts from the model's suggestions (the shadow retakes node's
``card_drawing``), an earlier confirmed version or the committed decisions, adds, removes and corrects
spans, checks them against the video and saves. Every save is a NEW record (Firestore ``create``); the
newest record for the recording is the current version, the older ones are its history. Nothing is ever
changed or deleted: removing a span means saving a new version without it.

Zero spans (owner decision Dec 31, 2026, 19:54): a version without any span says "there is no card drawing
in this recording", so it needs its own explicit confirmation (``no_card_drawing_confirmed: true``, a
separate tick in review-ui) on top of "I checked these spans against the video". Schema version 2 requires
it; a version-1 record (saved before the rule) with no spans is kept as history but confirms nothing
(``confirms_timing`` is False: the decisions stay unverified until a new version is saved).

When a run's decisions are committed, the newest record whose ``source_sha256`` is the run's recording
supplies ``EditDecisions.card_drawing`` with ``card_drawing_status = "confirmed"``
(``shree_orchestrator.card_drawing``). B-roll and info cards are only placed where that timing is
confirmed.
"""

from __future__ import annotations

import itertools
from datetime import datetime
from enum import StrEnum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from shree_contracts.decisions import CARD_DRAWING_MAX_S, CARD_DRAWING_MIN_S, Seconds, TimeSpan
from shree_contracts.plan import Sha256, VideoId

MAX_SPANS = 60


class CardDrawingSource(StrEnum):
    SUGGESTIONS = "suggestions"  # started from the model's suggestions (perhaps corrected)
    MANUAL = "manual"  # entered by hand, or started from an earlier version / the committed decisions


class CardDrawingReview(BaseModel):
    """``card_drawing_reviews/{review_id}`` (schema version 2), written once with Firestore ``create``.

    Version 2 (Dec 31, 2026): an empty ``spans`` needs ``no_card_drawing_confirmed``. Version 1 records
    are read as they are (an empty one confirms nothing, see ``confirms_timing``)."""

    model_config = ConfigDict(extra="forbid")

    schemaVersion: int = Field(default=2, ge=1, le=2)  # noqa: N815
    review_id: str = Field(pattern=r"^[A-Za-z0-9._-]{8,160}$", description="the document id")
    video_id: VideoId
    run_id: str = Field(min_length=6, max_length=64, description="the run whose page it was saved on")
    source_sha256: Sha256 = Field(description="the recording the times are on (seconds of the original)")
    spans: list[TimeSpan] = Field(max_length=MAX_SPANS, description="sorted, apart, inside the reading")
    reading_start: Seconds = Field(description="the reading's start the spans were validated against")
    reading_end: Seconds = Field(description="the end card's start (the reading's end)")
    source: CardDrawingSource
    confirmed: Literal[True] = Field(
        description="the reviewer ticked 'I checked these spans against the video' (required)"
    )
    no_card_drawing_confirmed: bool = Field(
        default=False,
        description="the reviewer ticked 'There is no card drawing in this recording' (required for, and "
        "only allowed with, an empty spans list)",
    )
    reviewer: str = Field(min_length=3, max_length=320, description="the IAP-verified email")
    notes: str = Field(min_length=1, max_length=4000, description="what was checked or changed (required)")
    based_on_review: str | None = Field(
        default=None, description="the earlier version this one started from (its review_id), if any"
    )
    suggestions_sha256: Sha256 | None = Field(
        default=None, description="SHA-256 of the suggestions file (4-decisions/shadow/retakes.json) shown"
    )
    at: datetime

    @model_validator(mode="after")
    def _rules(self) -> Self:
        if not self.notes.strip():
            raise ValueError("a card-drawing review needs notes")
        if self.reading_end <= self.reading_start:
            raise ValueError("the reading must end after it starts")
        problems = span_problems(
            [(s.start, s.end) for s in self.spans], (self.reading_start, self.reading_end)
        )
        if problems:
            raise ValueError("; ".join(problems))
        if [s.start for s in self.spans] != sorted(s.start for s in self.spans):
            raise ValueError("spans must be in time order")
        if self.no_card_drawing_confirmed and self.spans:
            raise ValueError("'no card drawing in this recording' cannot come with spans")
        if not self.spans and not self.no_card_drawing_confirmed and self.schemaVersion >= 2:
            raise ValueError(
                "no spans: saving 'no card drawing' needs the separate confirmation "
                "'There is no card drawing in this recording' (no_card_drawing_confirmed)"
            )
        return self

    @property
    def confirms_timing(self) -> bool:
        """Whether this version confirms the card-drawing timing: it has spans, or the reviewer confirmed
        separately that there is no card drawing (a version-1 record with no spans does not)."""
        return bool(self.spans) or self.no_card_drawing_confirmed


def span_problems(spans: list[tuple[float, float]], reading: tuple[float, float]) -> list[str]:
    """Why these card-drawing spans cannot be saved (empty = fine): each inside the reading, start before
    end, CARD_DRAWING_MIN_S..CARD_DRAWING_MAX_S long, and no two overlapping."""
    out = []
    r0, r1 = reading
    for a, b in spans:
        label = f"{a:.2f}-{b:.2f} s"
        if b <= a:
            out.append(f"{label}: the end must be after the start")
            continue
        if a < r0 or b > r1:
            out.append(f"{label}: outside the reading ({r0:.2f}-{r1:.2f} s)")
        if not CARD_DRAWING_MIN_S <= b - a <= CARD_DRAWING_MAX_S:
            out.append(
                f"{label}: {b - a:.2f} s long (allowed {CARD_DRAWING_MIN_S:g}-{CARD_DRAWING_MAX_S:g} s)"
            )
    for (a0, a1), (b0, b1) in itertools.pairwise(sorted(spans)):
        if b0 < a1:
            out.append(f"{a0:.2f}-{a1:.2f} s and {b0:.2f}-{b1:.2f} s overlap")
    return out
