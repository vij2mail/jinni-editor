"""ReviewDoc (#41): what a reviewer decided, with the rules the record itself enforces."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError
from shree_contracts import ReviewAction, ReviewDoc

AT = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
BASE = {"review_id": "auto-aaaaaaaa-11111111.20261230T120000000000Z.approve", "video_id": "a" * 32,
        "run_id": "auto-aaaaaaaa-11111111", "reviewer": "owner@example.com", "at": AT}  # fmt: skip
RENDER = {"render_uri": "gs://w/a/r/6-render/attempt-1.0/x_edited.mp4", "render_sha256": "b" * 64}


def test_approve_needs_the_render_and_a_passed_qc() -> None:
    ok = ReviewDoc(**BASE, action=ReviewAction.APPROVE, **RENDER, qc_result="WARN")
    assert ok.schemaVersion == 1 and ok.notes is None
    with pytest.raises(ValidationError, match="render"):
        ReviewDoc(**BASE, action="approve", qc_result="PASS")
    for qc in (None, "FAIL"):
        with pytest.raises(ValidationError, match="passed final QC"):
            ReviewDoc(**BASE, action="approve", **RENDER, qc_result=qc)


def test_reject_and_reprocess_need_notes() -> None:
    with pytest.raises(ValidationError, match="notes"):
        ReviewDoc(**BASE, action="reject", **RENDER, notes="  ")
    with pytest.raises(ValidationError, match="render"):
        ReviewDoc(**BASE, action="reject", notes="wrong card text")
    assert ReviewDoc(**BASE, action="reject", **RENDER, notes="wrong card text").qc_result is None
    assert ReviewDoc(**BASE, action="reprocess", notes="retime 1:01").render_sha256 is None
    with pytest.raises(ValidationError):
        ReviewDoc(**BASE, action="publish", notes="x")
    with pytest.raises(ValidationError):
        ReviewDoc(**BASE, action="reprocess", notes="x", extra_field=1)
