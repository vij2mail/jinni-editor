"""Shared contracts for jinni-editor.

Every message, file and record that crosses a process boundary is defined here once.
Change a model, then run ``uv run python -m shree_contracts.export`` so the JSON Schemas
in ``contracts/schemas`` match (a pre-commit hook and CI both check this).
"""

from shree_contracts.firestore import RunDoc, VideoDoc
from shree_contracts.jobs import JobArgs, JobEvent, JobName, JobStatus, Phase
from shree_contracts.plan import KeepRange, Plan

__all__ = [
    "JobArgs",
    "JobEvent",
    "JobName",
    "JobStatus",
    "KeepRange",
    "Phase",
    "Plan",
    "RunDoc",
    "VideoDoc",
]
