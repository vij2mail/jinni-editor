"""Firestore documents: ``videos/{video_id}`` and ``runs/{run_id}``."""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from shree_contracts.jobs import JobStatus, Phase
from shree_contracts.plan import Sha256, VideoId


class VideoStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    FAILED = "failed"


class VideoDoc(BaseModel):
    model_config = ConfigDict(extra="forbid")

    video_id: VideoId
    source_uri: str
    source_sha256: Sha256
    status: VideoStatus = VideoStatus.QUEUED
    current_run: str | None = None
    created_at: datetime
    updated_at: datetime


class PhaseState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: JobStatus | None = None
    attempts: int = Field(default=0, ge=0)
    started_at: datetime | None = None
    finished_at: datetime | None = None


class RunDoc(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    video_id: VideoId
    phases: dict[Phase, PhaseState] = Field(default_factory=dict)
    cost_usd: float = Field(default=0, ge=0)
    created_at: datetime
