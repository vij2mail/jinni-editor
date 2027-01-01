"""``reviews/{review_id}``: one reviewer action on one run, recorded by review-ui (#41), create-only.

The record is the whole effect of an action in review-ui: nothing is published, copied, deleted or
re-run by it. The final approval node (#42) and delivery (#44) read these records later; a reprocess
is a request a person (or a later node) acts on. Records are never changed or removed: a later action
on the same run is a new record, and the newest record for a run is its current verdict.
"""

from datetime import datetime
from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from shree_contracts.jobs import Phase
from shree_contracts.plan import Sha256, VideoId
from shree_contracts.qc import QcStatus

#: where a reprocess may start its NEW run (the phases before it are reused, nothing is copied)
REPROCESS_PHASES = (Phase.ANALYSIS, Phase.DECISIONS, Phase.ASSETS, Phase.RENDER)


class ReviewAction(StrEnum):
    APPROVE = "approve"  # the render named by render_sha256 may be delivered (#42, #44)
    REJECT = "reject"  # this render must not be delivered; notes say why
    REPROCESS = "reprocess"  # a request to run (part of) the edit again; notes say what to change


class ReviewDoc(BaseModel):
    """``reviews/{review_id}`` (schema version 1), written once with Firestore ``create``."""

    model_config = ConfigDict(extra="forbid")

    schemaVersion: int = Field(default=1, ge=1, le=1)  # noqa: N815
    review_id: str = Field(pattern=r"^[A-Za-z0-9._-]{8,160}$", description="the document id")
    video_id: VideoId
    run_id: str = Field(min_length=6, max_length=64)
    action: ReviewAction
    reviewer: str = Field(
        min_length=3, max_length=320, description="the IAP-verified email of the person who acted"
    )
    notes: str | None = Field(default=None, max_length=4000)
    render_uri: str | None = Field(
        default=None, description="the final render (6-render) the reviewer judged, if there was one"
    )
    render_sha256: Sha256 | None = Field(
        default=None, description="its SHA-256 from the 6-render manifest: what was approved or rejected"
    )
    qc_result: QcStatus | None = Field(
        default=None, description="the final QC result (7-qc/qc_report.json) shown with the render"
    )
    reprocess_from: Phase | None = Field(
        default=None,
        description="reprocess only: the phase the NEW run starts at (2-analysis, 4-decisions, 5-assets, "
        "6-render); the phases before it are reused from this run. None = a person chooses later",
    )
    reprocess_confirmed: bool | None = Field(
        default=None,
        description="reprocess only: the reviewer confirmed explicitly that a NEW, paid run starts (the "
        "approval node acts only on confirmed reprocess requests)",
    )
    reprocess_estimate_usd: float | None = Field(
        default=None, ge=0, description="reprocess only: the cost estimate the reviewer was shown"
    )
    card_drawing_review: str | None = Field(
        default=None,
        exclude_if=lambda v: v is None,  # earlier records serialise as before
        description="reprocess from 4-decisions only: the card-drawing version (card_drawing_reviews/"
        "{review_id}) saved together with this request in review-ui ('Save and reprocess'). The NEW run "
        "gets this run's committed decisions with the newest confirmed card-drawing version applied; this "
        "run's decisions are never changed",
    )
    at: datetime

    @model_validator(mode="after")
    def _rules(self) -> Self:
        if self.action in (ReviewAction.APPROVE, ReviewAction.REJECT) and not (
            self.render_uri and self.render_sha256
        ):
            raise ValueError(f"{self.action.value} needs the render it judges (render_uri, render_sha256)")
        if self.action is ReviewAction.APPROVE and self.qc_result not in (QcStatus.PASS, QcStatus.WARN):
            raise ValueError("approve needs a passed final QC (PASS or WARN)")
        if self.action in (ReviewAction.REJECT, ReviewAction.REPROCESS) and not (self.notes or "").strip():
            raise ValueError(f"{self.action.value} needs notes")
        if self.action is not ReviewAction.REPROCESS and (
            self.reprocess_confirmed is not None or self.reprocess_estimate_usd is not None
        ):
            raise ValueError("reprocess_confirmed and reprocess_estimate_usd belong to a reprocess")
        if self.reprocess_from is not None:
            if self.action is not ReviewAction.REPROCESS:
                raise ValueError("reprocess_from belongs to a reprocess")
            if self.reprocess_from not in REPROCESS_PHASES:
                allowed = ", ".join(p.value for p in REPROCESS_PHASES)
                raise ValueError(f"a reprocess starts at one of {allowed}")
        if self.card_drawing_review is not None and (
            self.action is not ReviewAction.REPROCESS or self.reprocess_from is not Phase.DECISIONS
        ):
            raise ValueError("card_drawing_review belongs to a reprocess from 4-decisions")
        return self
