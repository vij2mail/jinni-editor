"""Firestore documents: ``videos/{video_id}`` and ``runs/{run_id}``."""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from shree_contracts.jobs import JobStatus, Phase
from shree_contracts.plan import Sha256, VideoId


class VideoStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING = "waiting"  # needs something outside the cloud flow, e.g. reviewed editing decisions
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    FAILED = "failed"
    RETIRED = "retired"  # its run was stopped on purpose (a test, a superseded run)


class VideoDoc(BaseModel):
    model_config = ConfigDict(extra="forbid")

    video_id: VideoId
    source_uri: str
    source_sha256: Sha256
    status: VideoStatus = VideoStatus.QUEUED
    current_run: str | None = None
    step: str | None = Field(
        default=None, description="where the current run stands (e.g. analysis, decisions)"
    )
    status_detail: str | None = Field(
        default=None, description="why, for people (e.g. the permanent failure)"
    )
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


class OrchestrationState(StrEnum):
    RUNNING = "running"  # a job execution is in flight; its event (or the sweep) advances the run
    WAITING = "waiting"  # needs something outside the cloud flow (decisions, laptop checks until qc-job)
    AWAITING_APPROVAL = "awaiting_approval"
    FAILED = "failed"
    SPEND_CAP = "spend_cap"
    RETIRED = "retired"  # retired on purpose (a smoke test, a superseded run): never advanced again


class OrchestrationDoc(BaseModel):
    """``orchestrations/{run_id}``: where the orchestrator left a run, for people and the sweep.

    Not the source of truth: the run's phase manifests and attempt claims in the work bucket are. A lost
    or stale document is rebuilt by the next advance."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    video_id: VideoId
    state: OrchestrationState
    active: bool = Field(description="the sweep advances active runs (running, or waiting on decisions)")
    cloud: bool = Field(
        default=False,
        description="handed to the cloud flow (orchestrate.py cloud-start, callback-api /runs). Job events "
        "and the sweep only ever advance these runs; laptop runs and earlier runs are left alone",
    )
    step: str | None = None
    attempt: int | None = Field(default=None, ge=1)
    execution: str | None = None
    detail: str | None = None
    cost_usd: float = Field(default=0, ge=0)
    updated_at: datetime


class UploadState(StrEnum):
    ACCEPTED = "accepted"  # verified; its run was started
    DUPLICATE = "duplicate"  # the same file (SHA-256) was already accepted under another video id
    REJECTED = "rejected"  # size or SHA-256 does not match the manifest, or the manifest is invalid
    CONFLICT = "conflict"  # the video id already belongs to a different file


class UploadDoc(BaseModel):
    """``uploads/{source_sha256}`` for accepted files (create-only, so one file starts one run), and
    ``upload_events/{video_id}-{manifest generation}`` for every manifest intake-api handled."""

    model_config = ConfigDict(extra="forbid")

    video_id: VideoId
    source_uri: str
    source_sha256: Sha256
    source_bytes: int = Field(gt=0)
    source_generation: str | None = Field(
        default=None,
        description="the original's object generation when it was accepted (same object = same generation)",
    )
    manifest_generation: str
    state: UploadState
    run_id: str | None = None
    detail: str | None = None
    at: datetime
