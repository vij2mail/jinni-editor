"""qc_report.json (#25): the final QC of one render, as the review UI (#41) reads it.

Everything a reviewer needs sits next to it in the run's ``7-qc/`` folder, named by these fields:
the stills sheet (original left, delivered right), the full-resolution comparison crops (1:1 pixels,
original | delivered) per key moment and region, and a contact sheet of the whole render.
"""

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from shree_contracts.plan import VideoId


class QcStatus(StrEnum):
    PASS = "PASS"  # noqa: S105 - a status, not a password
    WARN = "WARN"
    FAIL = "FAIL"
    ACCEPTED = "ACCEPTED"


class QcCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    status: QcStatus
    detail: str
    items: list[dict[str, Any]] = Field(default_factory=list)


class QcCrop(BaseModel):
    """One full-resolution comparison: the same source frame, original | delivered, no scaling."""

    model_config = ConfigDict(extra="forbid")

    file: str  # relative to the report, e.g. "crops/0510_reading-wide_face.jpg"
    moment: str  # reading-wide | card-drawing | broll | info-card | end-card
    region: str  # face | hair | hands | card | frame
    edit_frame: int = Field(ge=0)
    source_frame: int = Field(ge=0)
    box: tuple[int, int, int, int]  # x, y, width, height in the delivered frame


class QcReport(BaseModel):
    """``7-qc/qc_report.json`` (schema version 1)."""

    model_config = ConfigDict(extra="forbid")

    schemaVersion: int = Field(default=1, ge=1, le=1)  # noqa: N815
    video: VideoId
    run: str
    render: str  # the delivered file it judged
    result: QcStatus
    checks: list[QcCheck]
    metrics: dict[str, Any] = Field(default_factory=dict)  # per metric min/median/max, thresholds, grade
    stills: list[dict[str, Any]] = Field(default_factory=list)  # per sampled frame: kind, frames, numbers
    joins: list[dict[str, Any]] = Field(default_factory=list)  # joins with a duplicated or dropped frame
    stills_sheet: str | None = None  # "qc_stills.jpg"
    contact_sheet: str | None = None  # "qc_contact_sheet.jpg"
    crops: list[QcCrop] = Field(default_factory=list)
