# ruff: noqa: E501
"""scripts/dev/delivery.py: prepare-raw (Jinni's job) and the laptop QC of a delivered file."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

from shree_contracts import JobName, Manifest, Phase, PhaseManifest
from shree_jobs.runtime import LocalStorage
from shree_jobs.runtime.runner import manifest_uri
from shree_media.render.profile import BT709_TAGS, ENCODE_YUV

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / "scripts/dev"))
spec = importlib.util.spec_from_file_location("delivery", ROOT / "scripts/dev/delivery.py")
assert spec and spec.loader
delivery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(delivery)
import dev_run  # noqa: E402

VIDEO = "0123456789abcdef0123456789abcdef"


def _clip(path: Path, seconds: float = 4.0, extra: list[str] | None = None) -> Path:
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=192x108:r=30:d={seconds}",
         "-f", "lavfi", "-i", f"sine=f=440:d={seconds}", "-vf", ENCODE_YUV, *(extra or []),
         "-c:v", "libx264", "-crf", "4", "-pix_fmt", "yuv420p", *BT709_TAGS, "-c:a", "aac", "-shortest", str(path)],
        check=True,
    )  # fmt: skip
    return path


def test_prepare_raw_links_the_recording_and_writes_a_valid_manifest(tmp_path: Path) -> None:
    rec = _clip(tmp_path / "Taurus.mp4")
    ws = tmp_path / "ws"
    vid = delivery.prepare_raw(rec, ws)
    q = ws / "Oprations/Queue" / f"{vid}_Taurus.mp4"
    m = Manifest.model_validate_json((ws / "Oprations/Proxies" / vid / "manifest.json").read_text())
    assert (
        q.read_bytes() == rec.read_bytes() and m.sourceFile == q.name and m.sourceBytes == rec.stat().st_size
    )
    assert (m.source.width, m.source.height, m.source.space, m.source.audio) == (192, 108, "bt709", True)
    assert delivery.prepare_raw(rec, ws) == vid  # a re-run finds the same video
    assert rec.exists()


def _package(tmp_path: Path, keeps: list[tuple[float, float]], extra: dict | None = None) -> LocalStorage:
    s = LocalStorage(tmp_path / "gcs")
    args = dev_run.job_args(JobName.ASSETS, VIDEO, "dev-x-01")
    eff = {
        "fps": 30.0,
        "effects_free_sections": [{"start": 0.0, "end": 0.5, "label": "intro"},
                                  {"start": 3.5, "end": 4.0, "label": "THANK YOU end card"}],
        "beauty": {"ranges": [[0.5, 3.4667]]}, "broll": [], "graphics": [],
        "pro": {"camera": {"enabled": False, "shots": []}},
        "timeline": {"source_duration": 4.0},
    }  # fmt: skip
    plan = {"keepRanges": [{"start": a, "end": b} for a, b in keeps]}
    outs = []
    for name, obj in (("effects-plan.json", eff), ("plan.json", plan), *(extra or {}).get("assets", [])):
        info = s.write_bytes(f"{args.work_prefix}/5-assets/attempt-1.0/{name}", json.dumps(obj).encode())
        outs.append({"uri": info.uri, "sha256": info.sha256, "bytes": info.bytes})
    m = PhaseManifest(video_id=VIDEO, run_id="dev-x-01", phase=Phase.ASSETS, job=JobName.ASSETS, attempt="1.0",
                      outputs=outs, seconds=60, finished_at="2026-12-24T00:00:00Z")  # fmt: skip
    s.write_bytes(manifest_uri(args, 0, Phase.ASSETS), m.model_dump_json().encode())
    if extra and "retakes" in extra:
        info = s.write_bytes(f"{args.work_prefix}/4-decisions/attempt-manual/decisions.json",
                             json.dumps({"retakes": extra["retakes"]}).encode())  # fmt: skip
        d = PhaseManifest(video_id=VIDEO, run_id="dev-x-01", phase=Phase.DECISIONS, job=JobName.ASSETS,
                          attempt="manual", seconds=0, finished_at="2026-12-24T00:00:00Z",
                          outputs=[{"uri": info.uri, "sha256": info.sha256, "bytes": info.bytes}])  # fmt: skip
        s.write_bytes(manifest_uri(args, 0, Phase.DECISIONS), d.model_dump_json().encode())
    return s


def test_qc_passes_a_faithful_cut_and_fails_a_tinted_one(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    original = _clip(tmp_path / "orig.mp4")
    keeps = [(0.0, 1.0), (2.0, 4.0)]
    sel = "select='between(t,0,0.999)+between(t,2,4)',setpts=N/(30*TB)"
    good, bad = tmp_path / "good.mp4", tmp_path / "bad.mp4"
    for out, extra in ((good, ""), (bad, ",colorchannelmixer=bb=0.85:rr=1.05")):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(original), "-vf", sel + extra, "-an", "-c:v", "libx264",
                        "-crf", "4", "-pix_fmt", "yuv420p", *BT709_TAGS, str(out)], check=True)  # fmt: skip
    s = _package(tmp_path, keeps)
    assert delivery.qc(s, VIDEO, "dev-x-01", original, good) == 0
    rep = json.loads((tmp_path / f"qc-{VIDEO}-dev-x-01" / "qc_report.json").read_text())
    assert {c["name"]: c["status"] for c in rep["checks"]}["frame count = cut"] == "PASS"
    folder = tmp_path / f"qc-{VIDEO}-dev-x-01"
    assert (folder / "qc_contact_sheet.jpg").exists() and all(
        (folder / c["file"]).exists() for c in rep["crops"]
    )
    assert (
        delivery.qc(s, VIDEO, "dev-x-01", original, bad) == 1
    )  # the tint shows on the effect-free sections too


def test_qc_with_silence_removal_off_allows_only_retake_cuts(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    original = _clip(tmp_path / "orig.mp4")
    good = tmp_path / "good.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(original), "-vf",
                    "select='between(t,0,0.999)+between(t,2,4)',setpts=N/(30*TB)", "-an", "-c:v", "libx264",
                    "-crf", "4", "-pix_fmt", "yuv420p", *BT709_TAGS, str(good)], check=True)  # fmt: skip
    off = {"assets": [("validation.json", {"silence_removal": "off"})]}
    s = _package(tmp_path / "a", [(0.0, 1.0), (2.0, 4.0)], {**off, "retakes": [{"start": 1.0, "end": 2.0}]})
    assert delivery.qc(s, VIDEO, "dev-x-01", original, good) == 0  # the 1 s cut is a confirmed retake
    rep = json.loads((tmp_path / f"qc-{VIDEO}-dev-x-01" / "qc_report.json").read_text())
    assert {c["name"]: c["status"] for c in rep["checks"]}["only confirmed retakes removed"] == "PASS"
    s2 = _package(tmp_path / "b", [(0.0, 1.0), (2.0, 4.0)], off)  # the same cut, but no retake decided
    assert delivery.qc(s2, VIDEO, "dev-x-01", original, good) == 1
