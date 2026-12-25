"""How the orchestrator calls a Cloud Run Job, and the event every job publishes when it ends."""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from shree_contracts.plan import Sha256, VideoId

GcsUri = Annotated[str, Field(pattern=r"^gs://[a-z0-9._-]+/.+")]


class Phase(StrEnum):
    INTAKE = "1-intake"
    ANALYSIS = "2-analysis"
    UNDERSTAND = "3-understand"
    DECISIONS = "4-decisions"
    ASSETS = "5-assets"
    RENDER = "6-render"
    QC = "7-qc"


class JobName(StrEnum):
    INTAKE = "intake"
    ANALYZE = "analyze"
    ASSETS = "assets"
    RENDER = "render"
    QC = "qc"


class JobStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"  # outputs already present with matching hashes


Stage = Annotated[str, StringConstraints(pattern=r"^[a-z]{2,16}$")]


class JobArgs(BaseModel):
    """Arguments passed to ``job <name>``; inputs and outputs live under gs://shree-work/<video>/<phase>/."""

    model_config = ConfigDict(extra="forbid")

    job: JobName
    video_id: VideoId
    run_id: str = Field(min_length=6, max_length=64)
    phase: Phase
    work_prefix: GcsUri
    attempt: int = Field(default=1, ge=1, le=10)
    task_count: int = Field(default=1, ge=1, le=64, description="parallel tasks (render chunks)")
    stage: Stage | None = Field(
        default=None,
        description="a parallel step inside a phase (render: 'shimmer', 'pro'); its files live under "
        "<phase>/<stage>/. None = the phase's own (final) step, which writes <phase>/manifest.json",
    )
    manifest_uri: GcsUri | None = Field(
        default=None,
        description="intake only: Jinni's manifest.json in shree-raw; the files it names sit next to it",
    )

    @model_validator(mode="after")
    def _intake_needs_manifest(self) -> Self:
        if self.job is JobName.INTAKE and self.manifest_uri is None:
            raise ValueError("intake needs manifest_uri")
        return self


class OutputFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uri: GcsUri
    sha256: Sha256
    bytes: int = Field(ge=0)


class PhaseManifest(BaseModel):
    """Written last, once, at ``<work_prefix>/<phase>/manifest.json`` (``manifest.task-NNN.json`` per task
    when a phase runs as several tasks). Its presence means the phase's outputs are complete; every
    output carries its SHA-256 so the next phase and any re-run can verify it."""

    model_config = ConfigDict(extra="forbid")

    schemaVersion: int = Field(default=1, ge=1, le=1)  # noqa: N815
    video_id: VideoId
    run_id: str
    phase: Phase
    job: JobName
    task_index: int = Field(default=0, ge=0)
    stage: Stage | None = None
    task_count: int = Field(default=1, ge=1, le=64)
    attempt: str = Field(description="orchestrator attempt '.' Cloud Run task attempt, e.g. '1.0'")
    inputs: list[OutputFile] = Field(default_factory=list, description="files read, with their hashes")
    outputs: list[OutputFile] = Field(default_factory=list)
    seconds: float = Field(ge=0)
    cost_usd: float = Field(default=0, ge=0)
    finished_at: datetime


class JobEvent(BaseModel):
    """Published to Pub/Sub topic ``job-events``; resumes the orchestrator's session."""

    model_config = ConfigDict(extra="forbid")

    video_id: VideoId
    run_id: str
    phase: Phase
    job: JobName
    status: JobStatus
    outputs: list[OutputFile] = Field(default_factory=list)
    seconds: float = Field(ge=0)
    cost_usd: float = Field(default=0, ge=0)
    error: str | None = None
    permanent: bool = Field(
        default=False,
        description="the failure is deterministic (invalid media, wrong upload, integrity): not retried",
    )
    finished_at: datetime
    task_index: int = Field(default=0, ge=0, description="which task of a multi-task execution")
    stage: Stage | None = Field(default=None, description="JobArgs.stage of the execution")
    task_attempt: int = Field(
        default=0, ge=0, description="Cloud Run task attempt; a later success supersedes a failure"
    )
