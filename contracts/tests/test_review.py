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


def test_reprocess_names_where_the_new_run_starts() -> None:
    """#42: a reprocess starts a NEW run at one of the workflow's phases; older records stay valid."""
    doc = ReviewDoc(**BASE, action="reprocess", notes="redo B-roll", reprocess_from="4-decisions")
    assert doc.reprocess_from == "4-decisions"
    assert ReviewDoc(**BASE, action="reprocess", notes="x").reprocess_from is None
    for bad in ("1-intake", "3-understand", "7-qc"):
        with pytest.raises(ValidationError, match="starts at one of"):
            ReviewDoc(**BASE, action="reprocess", notes="x", reprocess_from=bad)
    with pytest.raises(ValidationError, match="belongs to a reprocess"):
        ReviewDoc(**BASE, action="reject", **RENDER, notes="x", reprocess_from="5-assets")


def test_approve_never_takes_a_blanket_accepted_qc() -> None:
    with pytest.raises(ValidationError, match="passed final QC"):
        ReviewDoc(**BASE, action="approve", **RENDER, qc_result="ACCEPTED")


def test_reprocess_confirmation_and_estimate_belong_to_a_reprocess() -> None:
    doc = ReviewDoc(**BASE, action="reprocess", notes="x", reprocess_from="6-render",
                    reprocess_confirmed=True,
                    reprocess_estimate_usd=3.25)  # fmt: skip
    assert doc.reprocess_confirmed is True and doc.reprocess_estimate_usd == 3.25
    with pytest.raises(ValidationError, match="belong to a reprocess"):
        ReviewDoc(**BASE, action="reject", **RENDER, notes="x", reprocess_confirmed=True)
    with pytest.raises(ValidationError):
        ReviewDoc(**BASE, action="reprocess", notes="x", reprocess_estimate_usd=-1)


def test_card_drawing_review_belongs_to_a_reprocess_from_decisions() -> None:
    """Owner decision Dec 31, 2026 (19:54): a card-drawing change after the decisions were committed is a
    reprocess from 4-decisions naming the saved version; older records serialise as before."""
    cd = "auto-aaaaaaaa-11111111.20261230T120000000000Z.card-drawing"
    doc = ReviewDoc(**BASE, action="reprocess", notes="card drawing changed", reprocess_from="4-decisions",
                    reprocess_confirmed=True, card_drawing_review=cd)  # fmt: skip
    assert ReviewDoc.model_validate_json(doc.model_dump_json()) == doc
    assert "card_drawing_review" not in ReviewDoc(**BASE, action="reprocess", notes="x").model_dump_json()
    for over in ({"reprocess_from": "5-assets"}, {"reprocess_from": None}):
        with pytest.raises(ValidationError, match="card_drawing_review"):
            ReviewDoc(**BASE, action="reprocess", notes="x", card_drawing_review=cd, **over)  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="card_drawing_review"):
        ReviewDoc(**BASE, action="approve", **RENDER, qc_result="PASS", card_drawing_review=cd)
