# ruff: noqa: E501
"""ingest_smoke.py helpers: the notification it re-publishes and the before/after snapshot."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

from shree_orchestrator.fakes import Client

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dev"))
import ingest_smoke


def test_notification_matches_a_bucket_finalize_event() -> None:
    obj = {"bucket": "jinni-editor-dev-shree-raw", "name": f"{'a' * 32}/manifest.json", "generation": "123"}
    n = ingest_smoke.notification(obj)
    assert json.loads(base64.b64decode(n["data"])) == obj
    assert n["attributes"] == {
        "eventType": "OBJECT_FINALIZE",
        "bucketId": obj["bucket"],
        "objectId": obj["name"],
        "objectGeneration": "123",
        "payloadFormat": "JSON_API_V1",
    }
    assert ingest_smoke.TOPIC == "projects/jinni-editor-dev/topics/raw-uploads"


def test_snapshot_leaves_out_the_test_videos_only() -> None:
    db = Client()
    v_test, v_leo = "a" * 32, "7836eb1bcdda48f0b6f21f6586be4b3d"
    db.collection("runs").document("dev-leo-hq1080").set({"video_id": v_leo})
    db.collection("runs").document("auto-aaaaaaaa-12345678").set({"video_id": v_test})
    db.collection("orchestrations").document("dev-leo-hq1080").set({"state": "awaiting_approval"})
    db.collection("orchestrations").document("auto-aaaaaaaa-12345678").set({"state": "running"})
    snap = ingest_smoke.snapshot(db, {v_test})
    assert snap == {
        "runs": {"dev-leo-hq1080": v_leo},
        "orchestrations": {"dev-leo-hq1080": "awaiting_approval"},
    }


def test_each_fixture_is_unique(tmp_path: Path) -> None:
    """Regression: a stream copy alone is byte-identical every run, so the second smoke run was a duplicate."""
    import hashlib

    from shree_media.ffmpeg import run_tool

    src = tmp_path / "src.mp4"
    run_tool(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i", "testsrc2=s=64x36:r=30:d=2",
              "-f", "lavfi", "-i", "sine=d=2", "-c:v", "libx264", "-c:a", "aac", "-shortest", str(src)])  # fmt: skip
    a = ingest_smoke.excerpt(src, 1, tmp_path / "a.mp4", "tag-one")
    b = ingest_smoke.excerpt(src, 1, tmp_path / "b.mp4", "tag-two")
    c = ingest_smoke.excerpt(src, 1, tmp_path / "c.mp4", "tag-one")
    sha = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (a, b, c)}
    assert sha["a.mp4"] != sha["b.mp4"]  # different runs: different files
    assert sha["a.mp4"] == sha["c.mp4"]  # the tag is the only difference


def test_status_lists_smoke_uploads_and_their_runs() -> None:
    db = Client()
    db.collection("uploads").document("1" * 64).set({"video_id": "58be4db7c9e24081a8217887e1ec211f", "run_id": "auto-58be4db7-11111111",
                                                     "source_uri": "gs://raw/58be/58be_ingest-smoke-20261225-2050.mov"})  # fmt: skip
    db.collection("uploads").document("2" * 64).set(
        {"video_id": "b" * 32, "run_id": "auto-bbbbbbbb-22222222", "source_uri": "gs://raw/b/Leo.mov"}
    )
    db.collection("orchestrations").document("auto-58be4db7-11111111").set(
        {"state": "waiting", "step": "decisions", "active": True}
    )
    rows = ingest_smoke.smoke_runs(db)
    assert [(r["run_id"], r["state"], r["active"]) for r in rows] == [
        ("auto-58be4db7-11111111", "waiting", True)
    ]
