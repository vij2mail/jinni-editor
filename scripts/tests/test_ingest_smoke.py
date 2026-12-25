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
