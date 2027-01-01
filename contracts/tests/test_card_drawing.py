"""Card-drawing status on EditDecisions and the CardDrawingReview record (owner decision Dec 31, 2026)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from shree_contracts import CardDrawingReview, CardDrawingSource, EditDecisions
from shree_contracts.card_drawing import span_problems

ROOT = Path(__file__).resolve().parents[2]
V, SHA = "a" * 32, "b" * 64


def test_status_defaults_to_confirmed_and_legacy_files_serialise_as_before() -> None:
    d = EditDecisions(videoId=V, sourceSha256=SHA)
    assert d.card_drawing_status == "confirmed" and d.card_drawing_confirmed and d.card_drawing_review is None
    dumped = json.loads(d.model_dump_json())
    assert "card_drawing_status" not in dumped and "card_drawing_review" not in dumped
    for f in sorted((ROOT / "scripts/dev/decisions").glob("*.json")):  # every reviewed decisions file
        text = f.read_text(encoding="utf-8")
        loaded = EditDecisions.model_validate_json(text)
        assert loaded.card_drawing_confirmed, f.name
        assert "card_drawing_status" not in loaded.model_dump_json(), f.name  # commits the same bytes


def test_unverified_and_reviewed_round_trip() -> None:
    u = EditDecisions(videoId=V, sourceSha256=SHA, card_drawing_status="unverified")
    assert EditDecisions.model_validate_json(u.model_dump_json()) == u
    assert json.loads(u.model_dump_json())["card_drawing_status"] == "unverified"
    r = EditDecisions(videoId=V, sourceSha256=SHA, card_drawing_review="run-1.x.card-drawing")
    assert EditDecisions.model_validate_json(r.model_dump_json()) == r
    with pytest.raises(ValidationError, match="confirmed by definition"):
        EditDecisions(videoId=V, sourceSha256=SHA, card_drawing_status="unverified",
                      card_drawing_review="run-1.x.card-drawing")  # fmt: skip
    with pytest.raises(ValidationError):
        EditDecisions(videoId=V, sourceSha256=SHA, card_drawing_status="maybe")  # type: ignore[arg-type]


def record(**over: Any) -> dict[str, Any]:
    return {
        "review_id": "run-0001.20261231T100000000000Z.card-drawing", "video_id": V, "run_id": "run-0001",
        "source_sha256": SHA, "spans": [{"start": 100.0, "end": 104.0, "reason": "card pulled"},
                                        {"start": 200.0, "end": 240.0, "reason": "spread"}],
        "reading_start": 15.8, "reading_end": 853.0, "source": "suggestions", "confirmed": True,
        "reviewer": "owner@example.com", "notes": "checked each span on the proxy",
        "suggestions_sha256": "c" * 64, "at": datetime(2026, 12, 31, 10, tzinfo=UTC),
    } | over  # fmt: skip


def test_review_round_trip() -> None:
    r = CardDrawingReview.model_validate(record())
    assert r.source is CardDrawingSource.SUGGESTIONS and r.schemaVersion == 2
    assert CardDrawingReview.model_validate_json(r.model_dump_json()) == r
    assert r.confirms_timing and not r.no_card_drawing_confirmed


def test_zero_spans_need_the_separate_no_card_drawing_confirmation() -> None:
    """Owner decision Dec 31, 2026 (19:54): saving zero spans needs 'There is no card drawing in this
    recording' on top of 'I checked these spans'; the record says so."""
    with pytest.raises(ValidationError, match="no card drawing"):
        CardDrawingReview.model_validate(record(spans=[]))
    none = CardDrawingReview.model_validate(record(spans=[], no_card_drawing_confirmed=True))
    assert none.spans == [] and none.no_card_drawing_confirmed and none.confirms_timing
    assert json.loads(none.model_dump_json())["no_card_drawing_confirmed"] is True
    with pytest.raises(ValidationError, match="cannot come with spans"):
        CardDrawingReview.model_validate(record(no_card_drawing_confirmed=True))
    # a version-1 record saved before the rule: read as it is, but an empty one confirms nothing
    legacy = CardDrawingReview.model_validate(record(spans=[], schemaVersion=1))
    assert legacy.schemaVersion == 1 and not legacy.confirms_timing
    assert CardDrawingReview.model_validate(record(schemaVersion=1)).confirms_timing
    with pytest.raises(ValidationError):
        CardDrawingReview.model_validate(record(schemaVersion=3))


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"spans": [{"start": 10.0, "end": 14.0}]}, "outside the reading"),
        ({"spans": [{"start": 850.0, "end": 856.0}]}, "outside the reading"),
        ({"spans": [{"start": 100.0, "end": 100.5}]}, "allowed 1-240"),
        ({"spans": [{"start": 100.0, "end": 400.0}]}, "allowed 1-240"),
        ({"spans": [{"start": 100.0, "end": 110.0}, {"start": 105.0, "end": 120.0}]}, "overlap"),
        ({"spans": [{"start": 200.0, "end": 210.0}, {"start": 100.0, "end": 110.0}]}, "time order"),
        ({"spans": [{"start": 110.0, "end": 100.0}]}, "must be after"),
        ({"confirmed": False}, "confirmed"),
        ({"notes": "   "}, "notes"),
        ({"notes": ""}, "notes"),
        ({"reviewer": ""}, "reviewer"),
        ({"review_id": "a/b"}, "review_id"),
    ],
)
def test_review_rules(over: dict[str, Any], why: str) -> None:
    with pytest.raises(ValidationError, match=why):
        CardDrawingReview.model_validate(record(**over))


def test_span_problems_lists_every_issue() -> None:
    assert span_problems([(100, 110), (110, 120)], (15, 800)) == []  # touching is not overlapping
    found = span_problems([(5, 20), (100, 100.2), (300, 310), (305, 320)], (15, 800))
    assert len(found) == 3 and "outside" in found[0] and "long" in found[1] and "overlap" in found[2]
