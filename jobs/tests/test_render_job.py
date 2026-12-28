"""render-job (M2-05): shimmer -> pro -> final across parallel tasks, on a 30 s synthetic recording.

The beauty engine, face tracker and grade measurement need OpenCV/MediaPipe, so they are replaced
by pass-through stand-ins (frame-index maths, chunk joins, the pro pass's frame ranges, the final
overlay/trim render and its verify are all real).
"""

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from shree_contracts import JobArgs, JobName, JobStatus, MediaProbe, OutputFile, Phase, PhaseManifest
from shree_jobs import library, render
from shree_jobs.runtime import LocalStorage, MemoryEvents, MemoryStatus, TaskEnv, run_task
from shree_jobs.runtime.runner import manifest_uri
from shree_jobs.runtime.storage import sha256_file
from shree_media.probe import count_frames

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

ROOT = Path(__file__).parents[2]
VIDEO = "0" * 31 + "1"
RUN = "run-render"
WORK = f"gs://p-shree-work/{VIDEO}"
RAW = f"gs://p-shree-raw/{VIDEO}"
LIB = "gs://p-shree-library"
W, H, FPS, DUR = 640, 360, 30, 30.0
FRAMES = int(FPS * DUR)
APPROVED = json.loads(
    (ROOT / "contracts/tests/fixtures/fd8bc9bdad744be4b90b29f5220e784a/effects-plan_v3.json").read_text(
        encoding="utf-8"
    )
)["beauty"]["parameters"]


def ff(*a: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *a], check=True)


class Engine:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.calls = 0

    def apply(self, frame: Any, pts: Any, conf: float) -> Any:
        return frame


class Tracker:
    missed = False

    def __init__(self, fps: float, cfg: dict[str, Any], model: Path) -> None:
        self.presence = 0.0

    def update(self, frame: Any) -> tuple[None, float]:
        return None, 0.0


class FakePro:
    """pro_pass.ProPass without OpenCV: identity grade/camera."""

    def __init__(self) -> None:
        self.W, self.H, self.fps = W, H, float(FPS)
        self.grade_info = {"stand_in": True}
        self.camera_frames: dict[str, int] = {}
        self.ax, self.ay = W / 2, H / 3

    def apply(self, frame: Any, n: int) -> Any:
        return frame


def commit(s: LocalStorage, phase: Phase, files: dict[str, Path], inputs: list[OutputFile]) -> None:
    outs = []
    for rel, path in files.items():
        info = s.upload_file(path, f"{WORK}/{phase.value}/attempt-1.0/{rel}")
        outs.append(OutputFile(uri=info.uri, sha256=info.sha256 or "", bytes=info.bytes))
    m = PhaseManifest(
        video_id=VIDEO,
        run_id=RUN,
        phase=phase,
        job=JobName.ASSETS,
        attempt="1.0",
        inputs=inputs,
        outputs=outs,
        seconds=1,
        finished_at="2026-12-23T00:00:00Z",
    )
    a = JobArgs(job=JobName.RENDER, video_id=VIDEO, run_id=RUN, phase=Phase.RENDER, work_prefix=WORK)
    s.write_bytes(manifest_uri(a, 0, phase), m.model_dump_json().encode())


def effects_plan(sha: str, pro: bool) -> dict[str, Any]:
    return {
        "videoId": VIDEO,
        "sourceFile": "rec.mov",
        "sourceSha256": sha,
        "fps": FPS,
        "width": W,
        "height": H,
        "keepRanges": [{"start": 0.0, "end": 12.0}, {"start": 12.5, "end": 30.0}],
        "effects_free_sections": [
            {"start": 0.0, "end": 2.0, "label": "intro"},
            {"start": 28.0, "end": 30.0, "label": "THANK YOU end card"},
        ],
        "beauty": {"preset": "Shimmer", "parameters": APPROVED, "ranges": [[2.0, 27.9667]]},
        "broll": [
            {
                "id": "broll_01",
                "file": "assets/broll.mp4",
                "source_start": 20.0,
                "source_end": 23.0,
                "duration": 3.0,
                "fade": 0.5,
            }
        ],
        "graphics": [],
        "static_layers": [{"id": "branding", "file": "assets/static.png", "ranges": [[2.0, 27.9667]]}],
        "pro": {
            "camera": {"enabled": False, "range": [2.0, 28.0]},
            "grade": {"enabled": pro, "range": [2.0, 28.0]},
            "keyword_text": {"enabled": False, "items": []},
            "transitions": {"enabled": True, "audio_micro_crossfade_ms": 6, "dissolves": []},
            "audio": {
                "enabled": True,
                "params": json.loads(
                    (ROOT / "media/shree_media/data/preset_pro.json").read_text(encoding="utf-8")
                )["audio"],
                # HQ_1080: source-faithful audio (assets-job's audio_segments.json)
                "source": {"segments": [{"kind": "narration", "start": 2.0, "end": 28.0}], "rides": []},
            },
        },
    }


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[LocalStorage, Path]:
    monkeypatch.setenv(library.PREFIX_ENV, LIB)
    monkeypatch.setattr(render, "CHUNK_S", 6.0)  # 5 chunks of 180 frames
    monkeypatch.setattr(render, "CRF", 18)
    monkeypatch.setattr(render, "X264_PRESET", "ultrafast")
    monkeypatch.setattr(render, "FACTORIES", {"engine_factory": Engine, "tracker_factory": Tracker})
    monkeypatch.setattr(render.pro_pass, "prepare", lambda src, plan, profile=None: FakePro())
    s = LocalStorage(tmp_path / "gcs")
    d = tmp_path / "f"
    d.mkdir()
    src = d / "rec.mov"
    ff(
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=s={W}x{H}:r={FPS}:d={DUR}",
        "-f",
        "lavfi",
        "-i",
        # speech-like crest factor (a pink-noise test signal would sit in the limiter at -16 LUFS)
        f"aevalsrc=0.1*sin(2*PI*220*t)*(0.6+0.4*sin(2*PI*0.7*t))+0.01*(random(0)-0.5):s=48000:d={DUR}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "18",
        "-g",
        "30",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-shortest",
        str(src),
    )
    s.upload_file(src, f"{RAW}/rec.mov")
    sha = sha256_file(src)
    probe = MediaProbe(
        videoId=VIDEO,
        sourceSha256=sha,
        width=W,
        height=H,
        fps_num=FPS,
        fps_den=1,
        total_frames=count_frames(src),
        duration=DUR,
        audio_offset=0.0,
    )
    (d / "probe.json").write_text(probe.model_dump_json())
    original = OutputFile(uri=f"{RAW}/rec.mov", sha256=sha, bytes=src.stat().st_size)
    commit(s, Phase.INTAKE, {"probe.json": d / "probe.json"}, [original])
    ff(
        "-f",
        "lavfi",
        "-i",
        "color=c=blue:s=320x180:r=30:d=4",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        str(d / "broll.mp4"),
    )
    ff(
        "-f",
        "lavfi",
        "-i",
        "color=c=white@0.0:s=1920x1080,format=rgba",
        "-frames:v",
        "1",
        str(d / "static.png"),
    )
    s.write_bytes(f"{LIB}/presets/Shimmer.json", json.dumps({"name": "Shimmer", **APPROVED}).encode())
    return s, d


def package(s: LocalStorage, d: Path, pro: bool) -> None:
    sha = sha256_file(d.parent / "f" / "rec.mov")
    (d / "effects-plan.json").write_text(json.dumps(effects_plan(sha, pro)))
    commit(
        s,
        Phase.ASSETS,
        {
            "effects-plan.json": d / "effects-plan.json",
            "assets/broll.mp4": d / "broll.mp4",
            "assets/static.png": d / "static.png",
        },
        [],
    )


def run_stage(
    s: LocalStorage, stage: str | None, tasks: int, events: MemoryEvents | None = None
) -> list[JobStatus]:
    args = JobArgs(
        job=JobName.RENDER,
        video_id=VIDEO,
        run_id=RUN,
        phase=Phase.RENDER,
        work_prefix=WORK,
        task_count=tasks,
        stage=stage,
    )
    ev = events or MemoryEvents()
    return [
        run_task(
            args,
            render.work,
            storage=s,
            status=MemoryStatus([RUN]),
            events=ev,
            task=TaskEnv(index=i, count=tasks),
        )
        for i in range(tasks)
    ]


def test_shimmer_pro_final_in_parallel_tasks(setup: tuple[LocalStorage, Path]) -> None:
    s, d = setup
    package(s, d, pro=True)
    events = MemoryEvents()
    assert run_stage(s, "shimmer", 2, events) == [JobStatus.SUCCEEDED] * 2
    shimmer = sorted(u.rsplit("/", 1)[-1] for u in s.list(f"{WORK}/6-render/shimmer/") if u.endswith(".mp4"))
    assert [n[:11] for n in shimmer] == [f"beauty_{i:04d}" for i in range(5)]  # task 0: 0,2,4; task 1: 1,3
    assert {e.stage for e in events.events} == {"shimmer"}

    assert run_stage(s, "pro", 3) == [JobStatus.SUCCEEDED] * 3
    pro = sorted(u.rsplit("/", 1)[-1] for u in s.list(f"{WORK}/6-render/pro/") if u.endswith(".mp4"))
    assert [n[:8] for n in pro] == [f"pro_{i:04d}" for i in range(5)]

    status = MemoryStatus([RUN])
    args = JobArgs(job=JobName.RENDER, video_id=VIDEO, run_id=RUN, phase=Phase.RENDER, work_prefix=WORK)
    assert run_task(args, render.work, storage=s, status=status, events=MemoryEvents()) is JobStatus.SUCCEEDED
    m = PhaseManifest.model_validate_json(s.read_bytes(f"{WORK}/6-render/manifest.json"))
    names = {o.uri.rsplit("/", 1)[-1]: o for o in m.outputs}
    assert set(names) == {f"{VIDEO}_edited.mp4", "render_report.json"}
    report = json.loads(s.read_bytes(names["render_report.json"].uri))
    assert report["passed"] and report["nb_frames"] == report["expected_frames"] == int(29.5 * FPS)
    assert all(abs(x["lag_ms"]) <= 1000 / FPS for x in report["audio_sync_checks"])
    assert status.runs[RUN]["phases"]["6-render"]["status"] == "succeeded"
    assert any(i.uri == f"{RAW}/rec.mov" for i in m.inputs)


def test_without_pro_the_final_step_joins_shimmer_chunks(setup: tuple[LocalStorage, Path]) -> None:
    s, d = setup
    package(s, d, pro=False)
    run_stage(s, "shimmer", 5)
    with pytest.raises(render.RenderJobError, match="skip the pro stage"):
        run_stage(s, "pro", 1)
    assert run_stage(s, None, 1) == [JobStatus.SUCCEEDED]


def test_a_retried_task_is_skipped_and_gaps_are_refused(setup: tuple[LocalStorage, Path]) -> None:
    s, d = setup
    package(s, d, pro=False)
    run_stage(s, "shimmer", 2)
    args = JobArgs(
        job=JobName.RENDER,
        video_id=VIDEO,
        run_id=RUN,
        phase=Phase.RENDER,
        work_prefix=WORK,
        task_count=2,
        stage="shimmer",
    )
    assert (
        run_task(
            args,
            render.work,
            storage=s,
            status=MemoryStatus([RUN]),
            events=MemoryEvents(),
            task=TaskEnv(index=1, count=2),
        )
        is JobStatus.SKIPPED
    )
    s.path(manifest_uri(args, 1)).unlink()  # task 1's chunks are no longer committed
    with pytest.raises(RuntimeError, match="not complete"):
        run_stage(s, None, 1)


def test_wrong_stage_and_preset_are_refused(setup: tuple[LocalStorage, Path]) -> None:
    s, d = setup
    package(s, d, pro=False)
    with pytest.raises(render.RenderJobError, match="unknown render stage"):
        run_stage(s, "beauty", 1)
    with pytest.raises(render.RenderJobError, match="one task"):
        run_stage(s, None, 2)
    s.path(f"{LIB}/presets/Shimmer.json").write_text(json.dumps({"name": "Shimmer", **APPROVED, "glow": {}}))
    with pytest.raises(render.RenderJobError, match="differs"):
        run_stage(s, "shimmer", 1)


def test_rel_paths() -> None:
    assert render._rel("gs://b/v/5-assets/attempt-1.0/assets/x.webm") == "assets/x.webm"
    assert render._rel("gs://b/v/6-render/shimmer/attempt-1.0/task-003/beauty_0001_000060_000120.mp4") == (
        "beauty_0001_000060_000120.mp4"
    )


def test_an_audio_hold_is_permanent_and_keeps_its_report(
    setup: tuple[LocalStorage, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the audio QC failed: the render is not published, not retried, and the moments to decide on
    are kept next to the failure record (M2-13)."""
    import importlib

    from shree_media.mastering import source as srcaudio

    rr = importlib.import_module("shree_media.render.render")

    real = srcaudio.check

    def held(*a: Any, **k: Any) -> srcaudio.Check:
        rep = real(*a, **k)
        rep.suggested_rides = [
            {"start": 18.0, "end": 18.2, "gain_db": -4.0, "over_ceiling_db": 4.0, "why": "test"}
        ]
        rep.problems.append("held for a decision: 1 moment(s) listed in suggested_rides")
        rep.passed = False
        return rep

    monkeypatch.setattr(rr.srcaudio, "check", held)
    s, d = setup
    package(s, d, pro=False)
    run_stage(s, "shimmer", 5)
    ev = MemoryEvents()
    assert run_stage(s, None, 1, ev) == [JobStatus.FAILED]  # returned, not raised: Cloud Run does not retry
    (e,) = [x for x in ev.events if x.status is JobStatus.FAILED]
    assert e.permanent and "audio QC held the render" in (e.error or "")
    held_files = [u for u in s.list(f"{WORK}/6-render/") if ".audio-held-task-" in u]
    assert len(held_files) == 1
    rep = json.loads(s.read_bytes(held_files[0]))
    assert rep["qc"]["suggested_rides"][0]["start"] == 18.0 and rep["mode"] == "source"
    assert not [u for u in s.list(f"{WORK}/6-render/") if u.endswith("_edited.mp4")]
