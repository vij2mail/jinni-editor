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


def _recording(tmp: Path) -> Path:
    """A synthetic Jinni recording built from the stored section signatures (like media/tests/test_sections):
    intro 0-263, welcome card, swipe, DISCLAIMER, blur, reading from frame 475, dissolve, THANK YOU card."""
    import numpy as np
    from shree_media.ffmpeg import run_tool
    from shree_media.sections import signatures

    rng = np.random.default_rng(7)

    def noise(n: int) -> np.ndarray:
        base = rng.uniform(60, 200, (36, 64)).astype(np.float32)
        return np.stack([base + rng.normal(0, 0.4, base.shape) for _ in range(n)])

    def blend(a: np.ndarray, b: np.ndarray, n: int) -> np.ndarray:
        w = [1 - (1 - (k + 1) / (n + 1)) ** 3 for k in range(n)]
        return np.stack([a + (b - a) * x for x in w])

    s = signatures()
    reading = noise(900)
    dist = float(np.abs(reading[0] - s["disclaimer"]).mean())
    tail = [8.3 / dist, 3.3 / dist, 1.4 / dist]
    w = np.cumsum([(1 - sum(tail)) / 13] * 13 + tail)
    blur = np.stack([s["disclaimer"] + (reading[0] - s["disclaimer"]) * x for x in w])
    frames = np.concatenate([noise(264), np.repeat(s["welcome"][None], 74, 0), blend(s["welcome"], s["disclaimer"], 12),
                             np.repeat(s["disclaimer"][None], 110, 0), blur, reading[1:],
                             blend(reading[-1], s["thank_you"], 15), np.repeat(s["thank_you"][None], 45, 0)])  # fmt: skip
    raw = tmp / "frames.gray"
    raw.write_bytes(np.clip(frames, 0, 255).astype(np.uint8).tobytes())
    out = tmp / "recording.mp4"
    run_tool(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "rawvideo", "-pix_fmt", "gray", "-s", "64x36", "-r", "30", "-i", str(raw),
              "-f", "lavfi", "-i", "sine=f=220:d=60", "-vf", "scale=128:72:flags=neighbor", "-c:v", "libx264", "-crf", "1",
              "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(out)])  # fmt: skip
    return out


def test_a_head_only_excerpt_fails_section_detection_like_intake_did(tmp_path: Path) -> None:
    """Regression (ingest smoke 2026-12-25): the 60 s excerpt had no THANK YOU card, so intake failed."""
    import pytest
    from shree_media.ffmpeg import run_tool
    from shree_media.probe import probe
    from shree_media.sections import SectionError, detect

    src = _recording(tmp_path)
    head = tmp_path / "head.mp4"
    run_tool(["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(src), "-t", "25", "-c", "copy", str(head)])
    with pytest.raises(SectionError, match="THANK YOU"):
        detect(head, video_id="0" * 32, source_sha256="0" * 64, fps=probe(head).fps)


def test_the_fixture_is_complete_and_passes_the_real_section_detection(tmp_path: Path) -> None:
    src = _recording(tmp_path)
    plan = ingest_smoke.make_fixture(src, tmp_path / "fixture.mp4", "tag-one", reading_s=2, tail_s=2)
    assert plan["source"]["reading"] == 475 and plan["head_frames"] == 475 + 60
    found = ingest_smoke.check_fixture(tmp_path / "fixture.mp4", plan)
    kinds = [x.kind.value for x in found.sections]
    assert kinds == ["intro", "welcome", "disclaimer", "reading", "end_card"]
    end = next(x for x in found.sections if x.kind.value == "end_card")
    assert (
        abs(end.start_frame - plan["expected_end_card"]) <= 2
        and found.total_frames == plan["head_frames"] + plan["tail_frames"]
    )


def test_each_fixture_is_unique(tmp_path: Path) -> None:
    """A stream copy alone is byte-identical every run; the tag makes every fixture a new file."""
    import hashlib

    src = _recording(tmp_path)
    a = tmp_path / "a.mp4"
    b = tmp_path / "b.mp4"
    ingest_smoke.make_fixture(src, a, "tag-one", reading_s=2, tail_s=2)
    ingest_smoke.make_fixture(src, b, "tag-two", reading_s=2, tail_s=2)
    assert hashlib.sha256(a.read_bytes()).hexdigest() != hashlib.sha256(b.read_bytes()).hexdigest()


def test_a_source_too_short_is_refused(tmp_path: Path) -> None:
    import pytest

    with pytest.raises(SystemExit, match="too short"):
        ingest_smoke.make_fixture(_recording(tmp_path), tmp_path / "x.mp4", "t", reading_s=20, tail_s=20)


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
