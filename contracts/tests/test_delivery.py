"""DeliveryRecord (M5-05) on VideoDoc / OrchestrationDoc: additive, optional, validated."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError
from shree_contracts import DeliveryRecord, OrchestrationDoc, VideoDoc, VideoStatus

AT = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
REC = {
    "run_id": "auto-aaaaaaaa-1",
    "review_id": "auto-aaaaaaaa-1.x.approve",
    "approved_by": "owner@example.com",
    "uri": "gs://p-shree-output/" + "a" * 32 + "/completed/x_edited.mp4",
    "sha256": "b" * 64,
    "bytes": 10,
    "at": AT,
}


def test_documents_without_a_delivery_stay_valid() -> None:
    v = VideoDoc(
        video_id="a" * 32, source_uri="gs://r/x", source_sha256="c" * 64, created_at=AT, updated_at=AT
    )
    assert v.delivery is None
    o = OrchestrationDoc(run_id="r" * 8, video_id="a" * 32, state="delivered", active=False, updated_at=AT)
    assert o.delivery is None


def test_a_delivered_video_carries_its_record() -> None:
    v = VideoDoc(video_id="a" * 32, source_uri="gs://r/x", source_sha256="c" * 64, status="delivered",
                 delivery=REC, created_at=AT, updated_at=AT)  # fmt: skip
    assert v.status is VideoStatus.DELIVERED and v.delivery == DeliveryRecord(**REC)
    with pytest.raises(ValidationError):
        DeliveryRecord(**{**REC, "sha256": "not-a-hash"})
