# ruff: noqa: E501
"""intake-job and analyze-job end to end on a tiny synthetic recording (no cloud, no paid ASR).

Section detection needs the channel's real intro, so it is replaced here; it has its own golden
tests in media/tests/test_sections.py.
"""

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from shree_contracts import (
    AsrTranscript,
    JobArgs,
    JobName,
    JobStatus,
    MediaProbe,
    Pauses,
    Phase,
    PhaseManifest,
    Sections,
    Sentences,
    Words,
)
from shree_contracts.analysis import AsrWord
from shree_jobs import analyze, intake
from shree_jobs.runtime import LocalStorage, MemoryEvents, MemoryStatus, TaskEnv, run_task
from shree_jobs.runtime.runner import manifest_uri
from shree_jobs.runtime.storage import sha256_file
from shree_jobs.secrets import secret
from shree_media.sections import Boundaries
from shree_media.sections import to_contract as sections_contract

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

VIDEO = "806f84b81b9a403ba2d08a430cd56f2c"
RUN = "run-0001"
RAW = f"gs://p-shree-raw/{VIDEO}"
WORK = f"gs://p-shree-work/{VIDEO}"
FRAMES = 120  # 4 s at 30 fps


def make_original(path: Path) -> Path:
    # 4 s: tone 0-1.5 s, silence 1.5-2.3 s, tone 2.3-4 s (one clear pause for silencedetect)
    tone = "sine=f=440:d=4:sample_rate=48000,volume='if(between(t,1.5,2.3),0,0.5)':eval=frame"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=4", "-f", "lavfi",
         "-i", tone, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)],
        check=True,
    )  # fmt: skip
    return path


def manifest(src: Path, proxy: Path | None) -> dict[str, Any]:
    stream = {"duration": 4.0, "width": 320, "height": 240, "audio": True, "videoIndex": 0,
              "audioIndex": 1, "transfer": "bt709", "primaries": "bt709", "space": "bt709",
              "range": "tv", "pixelFormat": "yuv420p"}  # fmt: skip
    m: dict[str, Any] = {"schemaVersion": 1, "videoId": VIDEO, "sourceFile": "orig.mov", "source": stream,
                         "sourceBytes": src.stat().st_size, "sourceSha256": sha256_file(src)}  # fmt: skip
    if proxy:
        m |= {"proxyFile": "proxy.mp4", "proxyBytes": proxy.stat().st_size,
              "proxySha256": sha256_file(proxy), "proxy": stream}  # fmt: skip
    return m


@pytest.fixture
def raw(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[LocalStorage, Path]:
    def fake_sections(path: Path, *, video_id: str, source_sha256: str, fps: float) -> Sections:
        b = Boundaries(welcome=10, disclaimer=20, reading=30, end_card=100, total=FRAMES)
        return sections_contract(b, video_id=video_id, source_sha256=source_sha256, fps=float(fps))

    monkeypatch.setattr(intake, "detect_sections", fake_sections)
    storage = LocalStorage(tmp_path / "gcs")
    return storage, make_original(tmp_path / "orig.mov")


def upload_raw(storage: LocalStorage, src: Path, proxy: Path | None = None, **override: Any) -> None:
    storage.upload_file(src, f"{RAW}/orig.mov")
    if proxy:
        storage.upload_file(proxy, f"{RAW}/proxy.mp4")
    storage.write_bytes(f"{RAW}/manifest.json", json.dumps(manifest(src, proxy) | override).encode())


def args(job: JobName, phase: Phase, **kw: Any) -> JobArgs:
    extra = {"manifest_uri": f"{RAW}/manifest.json"} if job is JobName.INTAKE else {}
    return JobArgs(job=job, video_id=VIDEO, run_id=RUN, phase=phase, work_prefix=WORK, **extra, **kw)


def run(
    storage: LocalStorage, job: JobName, phase: Phase, work: Any, task: TaskEnv | None = None
) -> JobStatus:
    status, events = MemoryStatus([RUN]), MemoryEvents()
    return run_task(args(job, phase), work, storage=storage, status=status, events=events, task=task)


def outputs(storage: LocalStorage, phase: Phase) -> dict[str, Path]:
    m = PhaseManifest.model_validate_json(storage.read_bytes(manifest_uri(args(JobName.QC, phase), 0, phase)))
    return {o.uri.rsplit("/", 1)[-1]: storage.path(o.uri) for o in m.outputs}


# ---- intake ------------------------------------------------------------------------------------


def test_intake_makes_probe_audio_sections_and_proxy(raw) -> None:  # type: ignore[no-untyped-def]
    storage, src = raw
    upload_raw(storage, src)
    assert run(storage, JobName.INTAKE, Phase.INTAKE, intake.work) is JobStatus.SUCCEEDED

    out = outputs(storage, Phase.INTAKE)
    assert sorted(out) == [
        "audio_normalised.wav",
        "audio_plain.wav",
        "probe.json",
        "proxy.mp4",
        "sections.json",
    ]
    probe = MediaProbe.model_validate_json(out["probe.json"].read_text())
    assert (probe.width, probe.height, probe.fps, probe.total_frames) == (320, 240, 30.0, FRAMES)
    assert probe.sourceSha256 == sha256_file(src)
    assert Sections.model_validate_json(out["sections.json"].read_text()).total_frames == FRAMES

    from shree_media.probe import count_frames

    assert count_frames(out["proxy.mp4"]) == FRAMES  # made here: every frame kept
    m = PhaseManifest.model_validate_json(storage.read_bytes(f"{WORK}/1-intake/manifest.json"))
    assert [i.uri for i in m.inputs] == [f"{RAW}/manifest.json", f"{RAW}/orig.mov"]
    assert storage.read_bytes(f"{RAW}/orig.mov") == src.read_bytes()  # original untouched


def test_intake_uses_jinnis_proxy(raw, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    storage, src = raw
    proxy = tmp_path / "jinni-proxy.mp4"
    proxy.write_bytes(b"not really a video, but hashed")
    upload_raw(storage, src, proxy)
    run(storage, JobName.INTAKE, Phase.INTAKE, intake.work)
    assert outputs(storage, Phase.INTAKE)["proxy.mp4"].read_bytes() == proxy.read_bytes()


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"sourceBytes": 1}, "bytes"),
        ({"sourceSha256": "0" * 64}, "SHA-256"),
        ({"videoId": "fd8bc9bdad744be4b90b29f5220e784a"}, "manifest is for video"),
        ({"sourceFile": "missing.mov"}, "not found"),
    ],
)
def test_intake_refuses_a_mismatched_upload(raw, override, message) -> None:  # type: ignore[no-untyped-def]
    storage, src = raw
    upload_raw(storage, src, **override)
    # a wrong upload is deterministic: recorded as a permanent failure, the task ends without an error
    # exit (Cloud Run does not retry it) and the orchestrator stops the run (#121)
    assert run(storage, JobName.INTAKE, Phase.INTAKE, intake.work) is JobStatus.FAILED
    assert storage.stat(f"{WORK}/1-intake/manifest.json") is None
    record = json.loads(storage.read_bytes(f"{WORK}/1-intake/attempt-1.failed-task-000.json"))
    assert record["permanent"] is True and message in record["error"]


# ---- analyze -----------------------------------------------------------------------------------


class FakeAsr:
    name = "fake"

    def __init__(self) -> None:
        self.requests: list[Any] = []

    def transcribe(self, req: Any) -> AsrTranscript:
        self.requests.append(req)
        words = [AsrWord(text=f"w{i}", start=0.3 + i, end=0.8 + i) for i in range(3)]
        ids = {"videoId": req.video_id, "sourceSha256": req.source_sha256}
        return AsrTranscript(**ids, provider="fake", provider_id="1", language="hi", reused=False,
                             charged_usd=0.07, words=words)  # fmt: skip


class W:
    def __init__(self, s: float, e: float, w: str) -> None:
        self.start, self.end, self.word, self.probability = s, e, w, 0.9


class Seg:
    def __init__(self, words: list[W]) -> None:
        self.words = words


class FakeWhisper:
    calls = 0

    def transcribe(self, audio: Any, **kw: Any) -> tuple[list[Seg], None]:
        FakeWhisper.calls += 1
        n = len(audio) // 16_000
        return [Seg([W(i + 0.3, i + 0.8, f" w{i}") for i in range(n)])], None


def test_analyze_builds_the_timeline(raw) -> None:  # type: ignore[no-untyped-def]
    storage, src = raw
    upload_raw(storage, src)
    run(storage, JobName.INTAKE, Phase.INTAKE, intake.work)
    asr = FakeAsr()
    work = analyze.make_work(lambda: asr, lambda s: FakeWhisper())
    status, events = MemoryStatus([RUN]), MemoryEvents()
    run_task(args(JobName.ANALYZE, Phase.ANALYSIS), work, storage=storage, status=status, events=events)

    out = outputs(storage, Phase.ANALYSIS)
    assert sorted(out) == [
        "asr.json",
        "pauses.json",
        "sentences.json",
        "timings.json",
        "whisper.json",
        "words.json",
    ]
    pauses = Pauses.model_validate_json(out["pauses.json"].read_text()).pauses
    assert any(abs(p.start - 1.5) < 0.1 and abs(p.end - 2.3) < 0.1 for p in pauses)
    words = Words.model_validate_json(out["words.json"].read_text())
    assert [w.text for w in words.words] == ["w0", "w1", "w2"]
    assert Sentences.model_validate_json(out["sentences.json"].read_text()).sentences
    assert asr.requests[0].audio.name == "audio_normalised.wav" and 3.9 < asr.requests[0].duration < 4.1
    assert events.events[-1].cost_usd == 0.07 and status.runs[RUN]["cost_usd"] == 0.07
    assert storage.list(f"{WORK}/2-analysis/whisper-cache/")  # chunks saved for retries


def test_analyze_retry_resumes_whisper_from_the_bucket(raw, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    storage, src = raw
    upload_raw(storage, src)
    run(storage, JobName.INTAKE, Phase.INTAKE, intake.work)

    def broken_align(*a: Any, **k: Any) -> None:
        raise RuntimeError("killed after Whisper")

    monkeypatch.setattr(analyze, "align", broken_align)
    FakeWhisper.calls = 0
    with pytest.raises(RuntimeError):
        run(storage, JobName.ANALYZE, Phase.ANALYSIS, analyze.make_work(FakeAsr, lambda s: FakeWhisper()))
    assert FakeWhisper.calls >= 1
    monkeypatch.undo()
    monkeypatch.setattr(intake, "detect_sections", lambda *a, **k: None)

    def no_model(s: Any) -> Any:
        raise AssertionError("Whisper should not run again")

    result = run(
        storage, JobName.ANALYZE, Phase.ANALYSIS, analyze.make_work(FakeAsr, no_model), TaskEnv(attempt=1)
    )
    assert result is JobStatus.SUCCEEDED


def test_analyze_needs_intake(raw) -> None:  # type: ignore[no-untyped-def]
    storage, _ = raw
    with pytest.raises(FileNotFoundError):
        run(storage, JobName.ANALYZE, Phase.ANALYSIS, analyze.make_work(FakeAsr, lambda s: FakeWhisper()))


# ---- secrets -----------------------------------------------------------------------------------


def test_secret_from_env_or_secret_manager() -> None:
    calls: list[tuple[str, str]] = []

    def access(project: str, sid: str) -> str:
        calls.append((project, sid))
        return "from-sm"

    assert secret("K", "s", env={"K": " v "}, access=access) == "v" and not calls
    assert secret("K", "s", env={"GOOGLE_CLOUD_PROJECT": "p"}, access=access) == "from-sm"
    assert calls == [("p", "s")]
    with pytest.raises(RuntimeError, match="GOOGLE_CLOUD_PROJECT"):
        secret("K", "s", env={}, access=access)


def test_asr_waits_in_parallel_with_whisper(raw) -> None:  # type: ignore[no-untyped-def]
    """ASR (waiting on the provider) overlaps Whisper: the ASR call only returns once Whisper has run."""
    import threading

    storage, src = raw
    upload_raw(storage, src)
    run(storage, JobName.INTAKE, Phase.INTAKE, intake.work)
    whisper_ran = threading.Event()

    class SlowAsr(FakeAsr):
        def transcribe(self, req: Any) -> AsrTranscript:
            assert whisper_ran.wait(timeout=20), "ASR ran before Whisper started: not in parallel"
            return super().transcribe(req)

    class SignallingWhisper(FakeWhisper):
        def transcribe(self, audio: Any, **kw: Any) -> tuple[list[Seg], None]:
            whisper_ran.set()
            return super().transcribe(audio, **kw)

    work = analyze.make_work(SlowAsr, lambda s: SignallingWhisper())
    run(storage, JobName.ANALYZE, Phase.ANALYSIS, work)
    assert sorted(outputs(storage, Phase.ANALYSIS)) == ["asr.json", "pauses.json", "sentences.json",
                                                         "timings.json", "whisper.json", "words.json"]  # fmt: skip


# ---- parallel Whisper stage (#90) ---------------------------------------------------------------


def run_stage(storage: LocalStorage, work: Any, count: int) -> list[MemoryEvents]:
    out = []
    for i in range(count):
        events = MemoryEvents()
        a = args(JobName.ANALYZE, Phase.ANALYSIS, task_count=count, stage=analyze.WHISPER_STAGE)
        run_task(
            a,
            work,
            storage=storage,
            status=MemoryStatus([RUN]),
            events=events,
            task=TaskEnv(index=i, count=count),
        )
        out.append(events)
    return out


def test_whisper_stage_then_analyze_matches_a_single_run(raw, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    storage, src = raw
    upload_raw(storage, src)
    run(storage, JobName.INTAKE, Phase.INTAKE, intake.work)
    asr = FakeAsr()
    stage_events = run_stage(storage, analyze.make_work(lambda: asr, lambda s: FakeWhisper()), 2)
    assert len(asr.requests) == 1  # only task 0 asks the provider, while the tasks decode
    assert stage_events[0].events[-1].cost_usd == 0.07 and stage_events[1].events[-1].cost_usd == 0
    t0 = json.loads(storage.read_bytes(f"{WORK}/2-analysis/whisper/attempt-1.0/task-000/timings.json"))
    assert t0["task_count"] == 2 and {s["step"] for s in t0["steps"]} >= {
        "pauses",
        "whisper_decode",
        "asr_wait",
    }

    def no_model(s: Any) -> Any:
        raise AssertionError("the analyze run decoded a chunk the whisper tasks had already done")

    events = MemoryEvents()
    run_task(args(JobName.ANALYZE, Phase.ANALYSIS), analyze.make_work(lambda: asr, no_model), storage=storage,
             status=MemoryStatus([RUN]), events=events)  # fmt: skip
    assert len(asr.requests) == 1  # the stage's transcript is used: never asked (or paid) twice
    assert events.events[-1].cost_usd == 0  # counted once, by the task that paid it
    out = outputs(storage, Phase.ANALYSIS)
    timings = json.loads(out["timings.json"].read_text())
    assert timings["asr_source"] == "stage" and timings["whisper_chunks"] == []

    # the same recording analysed by one task gives byte-identical files
    single = tmp_path / "single"
    storage2 = LocalStorage(single)
    upload_raw(storage2, src)
    run(storage2, JobName.INTAKE, Phase.INTAKE, intake.work)
    run(storage2, JobName.ANALYZE, Phase.ANALYSIS, analyze.make_work(FakeAsr, lambda s: FakeWhisper()))
    ref = outputs(storage2, Phase.ANALYSIS)
    for name in ("whisper.json", "pauses.json", "asr.json", "words.json", "sentences.json"):
        assert out[name].read_bytes() == ref[name].read_bytes(), name


def test_a_failed_stage_asr_is_asked_again_by_the_analyze_run(raw) -> None:  # type: ignore[no-untyped-def]
    storage, src = raw
    upload_raw(storage, src)
    run(storage, JobName.INTAKE, Phase.INTAKE, intake.work)

    class DownAsr(FakeAsr):
        def transcribe(self, req: Any) -> AsrTranscript:
            raise TimeoutError("provider queue")

    run_stage(storage, analyze.make_work(DownAsr, lambda s: FakeWhisper()), 2)  # the stage still succeeds
    assert len(storage.list(f"{WORK}/2-analysis/whisper/")) and storage.list(
        f"{WORK}/2-analysis/whisper-cache/"
    )
    asr = FakeAsr()
    run(storage, JobName.ANALYZE, Phase.ANALYSIS, analyze.make_work(lambda: asr, lambda s: FakeWhisper()))
    assert len(asr.requests) == 1  # asked here (transcribe.so reuses an earlier job of the recording)
    assert (
        json.loads(outputs(storage, Phase.ANALYSIS)["timings.json"].read_text())["asr_source"] == "provider"
    )


def test_analyze_refuses_an_unknown_stage(raw) -> None:  # type: ignore[no-untyped-def]
    storage, src = raw
    upload_raw(storage, src)
    run(storage, JobName.INTAKE, Phase.INTAKE, intake.work)
    a = args(JobName.ANALYZE, Phase.ANALYSIS, stage="bogus")
    with pytest.raises(ValueError, match="no stage"):
        run_task(a, analyze.make_work(FakeAsr, lambda s: FakeWhisper()), storage=storage,
                 status=MemoryStatus([RUN]), events=MemoryEvents())  # fmt: skip
