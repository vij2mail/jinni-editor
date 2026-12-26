# ruff: noqa: E501
"""qc-job preflight: the laptop's rule and cut checks in the cloud; a FAIL is a result, not a crash."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from shree_contracts import JobArgs, JobName, JobStatus, Phase, PhaseManifest
from shree_jobs import qc
from shree_jobs.runtime import LocalStorage, MemoryEvents, MemoryStatus, TaskEnv, run_task

FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "contracts"
    / "tests"
    / "fixtures"
    / "fd8bc9bdad744be4b90b29f5220e784a"
)
V, RUN = "a" * 32, "qc-run-0001"


def test_approved_shimmer_is_the_approved_package() -> None:
    approved = json.loads((FIXTURE / "effects-plan_v3.json").read_text(encoding="utf-8"))["beauty"]
    assert qc.approved_shimmer() == approved["parameters"] and approved["preset"] == "Shimmer"


@pytest.mark.parametrize(("rules", "cut", "result"), [("PASS", "PASS", "PASS"), ("FAIL", "PASS", "FAIL"),
                                                      ("PASS", "WARN", "WARN")])  # fmt: skip
def test_preflight_writes_reports_and_a_fail_is_not_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rules: str, cut: str, result: str
) -> None:
    monkeypatch.setattr(
        qc, "rules", lambda ctx: {"result": rules, "checks": [{"name": "x", "status": rules}]}
    )
    monkeypatch.setattr(qc, "cut", lambda ctx: {"result": cut, "joins": []})
    storage = LocalStorage(tmp_path)
    args = JobArgs(job=JobName.QC, video_id=V, run_id=RUN, phase=Phase.QC, stage="preflight",
                   work_prefix=f"gs://w/{V}/{RUN}")  # fmt: skip
    status = run_task(args, qc.work, storage=storage, status=MemoryStatus([RUN]), events=MemoryEvents(),
                      task=TaskEnv())  # fmt: skip
    assert status is JobStatus.SUCCEEDED
    files = {u.rsplit("/", 1)[-1]: u for u in storage.list(f"gs://w/{V}/{RUN}/7-qc/preflight/")}
    assert {"manifest.json", "preflight.json", "rules.json", "cut.json"} <= set(files)
    summary = json.loads(storage.read_bytes(files["preflight.json"]))
    assert summary["result"] == result and summary["checks"] == {"rules": rules, "cut": cut}
    assert bool(summary["failed"]) == (result == "FAIL")


def _clip(path: Path, vf: str = "", seconds: float = 4.0) -> Path:
    from shree_media.render.profile import BT709_TAGS, ENCODE_YUV

    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=192x108:r=30:d={seconds}",
                    "-vf", ENCODE_YUV + vf, "-c:v", "libx264", "-crf", "4", "-pix_fmt", "yuv420p", *BT709_TAGS,
                    str(path)], check=True)  # fmt: skip
    return path


def _final_run(tmp: Path, tint: bool) -> tuple[LocalStorage, JobArgs]:
    """A run whose 6-render final is a 1-s retake cut of the original (optionally tinted)."""
    from shree_media.render.profile import BT709_TAGS

    s = LocalStorage(tmp / "gcs")
    prefix = f"gs://t-shree-work/{V}/{RUN}"
    orig = _clip(tmp / "orig.mp4")
    edited = tmp / "x_edited.mp4"
    sel = "select='between(t,0,0.999)+between(t,2,4)',setpts=N/(30*TB)" + (
        ",colorchannelmixer=bb=0.85:rr=1.05" if tint else ""
    )
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(orig), "-vf", sel, "-c:v", "libx264", "-crf", "4",
                    "-pix_fmt", "yuv420p", *BT709_TAGS, str(edited)], check=True)  # fmt: skip

    def put(uri: str, data: bytes) -> dict[str, object]:
        info = s.write_bytes(uri, data)
        return {"uri": info.uri, "sha256": info.sha256, "bytes": info.bytes}

    def manifest(phase: Phase, job: JobName, outputs: list, inputs: list | None = None) -> None:
        m = PhaseManifest(video_id=V, run_id=RUN, phase=phase, job=job, attempt="1.0", outputs=outputs,
                          inputs=inputs or [], seconds=1, finished_at="2026-12-25T00:00:00Z")  # fmt: skip
        s.write_bytes(f"{prefix}/{phase.value}/manifest.json", m.model_dump_json().encode())

    eff = {"fps": 30.0, "timeline": {"source_duration": 4.0}, "broll": [], "graphics": [],
           "effects_free_sections": [{"start": 0.0, "end": 0.5, "label": "intro"},
                                     {"start": 3.5, "end": 4.0, "label": "THANK YOU end card"}],
           "beauty": {"ranges": [[0.5, 3.4667]]}, "pro": {"camera": {"enabled": False, "shots": []}}}  # fmt: skip
    plan = {"keepRanges": [{"start": 0.0, "end": 1.0}, {"start": 2.0, "end": 4.0}]}
    manifest(Phase.ASSETS, JobName.ASSETS, [put(f"{prefix}/5-assets/a/effects-plan.json", json.dumps(eff).encode()),
                                            put(f"{prefix}/5-assets/a/plan.json", json.dumps(plan).encode()),
                                            put(f"{prefix}/5-assets/a/validation.json", b'{"silence_removal": "off"}')])  # fmt: skip
    d = {"schemaVersion": 1, "videoId": V, "sourceSha256": "0" * 64, "reading": "t", "retakes": [{"start": 1.0, "end": 2.0}],
         "card_drawing": [], "cards": [], "broll": [], "subscribe_at": None}  # fmt: skip
    manifest(
        Phase.DECISIONS,
        JobName.ASSETS,
        [put(f"{prefix}/4-decisions/a/decisions.json", json.dumps(d).encode())],
    )
    raw = put(f"gs://t-shree-raw/{V}/{V}_Orig.mov", orig.read_bytes())
    manifest(Phase.INTAKE, JobName.INTAKE, [], inputs=[raw])
    manifest(Phase.RENDER, JobName.RENDER, [put(f"{prefix}/6-render/a/{V}_edited.mp4", edited.read_bytes())])
    return s, JobArgs(job=JobName.QC, video_id=V, run_id=RUN, phase=Phase.QC, work_prefix=prefix)


@pytest.mark.parametrize(("tint", "result"), [(False, "PASS"), (True, "FAIL")])
def test_final_qc_reads_through_the_mount_and_a_fail_is_a_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tint: bool, result: str
) -> None:
    s, args = _final_run(tmp_path, tint)
    monkeypatch.setenv(
        qc.MOUNT_ENV, str(tmp_path / "gcs")
    )  # LocalStorage keeps gs://b/o at <root>/b/o, like the mount
    status = run_task(
        args, qc.work, storage=s, status=MemoryStatus([RUN]), events=MemoryEvents(), task=TaskEnv()
    )
    assert status is JobStatus.SUCCEEDED
    files = {u.rsplit("/", 1)[-1]: u for u in s.list(f"{args.work_prefix}/7-qc/")}
    report = json.loads(s.read_bytes(files["qc_report.json"]))
    # the 1-s synthetic clip has no face, overlay or render chunk join: those picture metrics say "not measured"
    unmeasured = {
        c["name"]
        for c in report["checks"]
        if c["status"] == "WARN" and c["detail"].startswith("not measured")
    }
    others = [c for c in report["checks"] if c["status"] != "PASS" and c["name"] not in unmeasured]
    assert ("FAIL" if any(c["status"] == "FAIL" for c in others) else "PASS") == result, others
    assert "qc_stills.jpg" in files
    # #25 part 3: the report is a QcReport; the contact sheet and every listed crop are there
    from shree_contracts import QcReport

    rep = QcReport.model_validate(report)
    assert rep.stills_sheet == "qc_stills.jpg" and rep.contact_sheet == "qc_contact_sheet.jpg"
    assert "qc_contact_sheet.jpg" in files
    uploaded = s.list(f"{args.work_prefix}/7-qc/")
    assert rep.crops and {c.moment for c in rep.crops} >= {"reading-wide", "end-card"}
    for crop in rep.crops:
        assert any(u.endswith("/" + crop.file) for u in uploaded), crop.file
        _, _, w, h = crop.box
        assert w > 0 and h > 0  # 1:1: the crop is the frame's own pixels
    assert report["metrics"]["enforced"] is False and "ssim" in report["metrics"]["values"]
    checks = {c["name"]: c["status"] for c in report["checks"]}
    assert checks["frame count = cut"] == "PASS" and checks["only confirmed retakes removed"] == "PASS"
    # #25 integrity: the retake cut is checked frame by frame; the test render is an H.264 High encode
    assert checks["no duplicated or dropped frames at joins"] == "PASS" and report["joins"] == []
    assert checks["H.264 High profile"] == "PASS" and checks["bitrate above the floor"] in ("PASS", "WARN")
    m = PhaseManifest.model_validate_json(s.read_bytes(files["manifest.json"]))
    assert any(i.uri.startswith("gs://t-shree-raw/") for i in m.inputs)  # the original, by its SHA-256


def test_final_qc_refuses_a_file_that_changed_under_the_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s, args = _final_run(tmp_path, False)
    monkeypatch.setenv(qc.MOUNT_ENV, str(tmp_path / "gcs"))
    raw = tmp_path / "gcs" / "t-shree-raw" / V / f"{V}_Orig.mov"
    raw.chmod(0o644)
    raw.write_bytes(raw.read_bytes() + b"x")
    with pytest.raises(RuntimeError, match="SHA-256"):
        run_task(args, qc.work, storage=s, status=MemoryStatus([RUN]), events=MemoryEvents(), task=TaskEnv())
