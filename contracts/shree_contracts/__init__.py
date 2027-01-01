"""Shared contracts for jinni-editor.

Every message, file and record that crosses a process boundary is defined here once.
Change a model, then run ``uv run python -m shree_contracts.export`` so the JSON Schemas
in ``contracts/schemas`` match (a pre-commit hook and CI both check this).
"""

from shree_contracts.analysis import (
    AsrTranscript,
    AudioSegments,
    MediaProbe,
    Pauses,
    Sections,
    Sentences,
    Words,
)
from shree_contracts.card_drawing import CardDrawingReview, CardDrawingSource
from shree_contracts.decisions import CARD_DRAWING_MAX_S, CARD_DRAWING_MIN_S, EditDecisions
from shree_contracts.edl import Edl, EdlRow, read_edl_csv, write_edl_csv
from shree_contracts.effects_plan import EffectsPlan
from shree_contracts.firestore import (
    DeliveryRecord,
    OrchestrationDoc,
    OrchestrationState,
    RunDoc,
    UploadDoc,
    UploadState,
    VideoDoc,
    VideoStatus,
)
from shree_contracts.jobs import JobArgs, JobEvent, JobName, JobStatus, OutputFile, Phase, PhaseManifest
from shree_contracts.manifest import Manifest
from shree_contracts.plan import KeepRange, Plan
from shree_contracts.qc import QcCheck, QcCrop, QcReport, QcStatus
from shree_contracts.review import REPROCESS_PHASES, ReviewAction, ReviewDoc

__all__ = [
    "CARD_DRAWING_MAX_S",
    "CARD_DRAWING_MIN_S",
    "REPROCESS_PHASES",
    "AsrTranscript",
    "AudioSegments",
    "CardDrawingReview",
    "CardDrawingSource",
    "DeliveryRecord",
    "EditDecisions",
    "Edl",
    "EdlRow",
    "EffectsPlan",
    "JobArgs",
    "JobEvent",
    "JobName",
    "JobStatus",
    "KeepRange",
    "Manifest",
    "MediaProbe",
    "OrchestrationDoc",
    "OrchestrationState",
    "OutputFile",
    "Pauses",
    "Phase",
    "PhaseManifest",
    "Plan",
    "QcCheck",
    "QcCrop",
    "QcReport",
    "QcStatus",
    "ReviewAction",
    "ReviewDoc",
    "RunDoc",
    "Sections",
    "Sentences",
    "UploadDoc",
    "UploadState",
    "VideoDoc",
    "VideoStatus",
    "Words",
    "read_edl_csv",
    "write_edl_csv",
]
