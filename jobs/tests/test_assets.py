"""assets-job end to end on a synthetic 40 s recording: real plan builder, real graphics, real B-roll
preparation; earlier phases and the library are written straight into a local bucket."""

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from shree_contracts import (
    EditDecisions,
    EffectsPlan,
    JobArgs,
    JobName,
    JobStatus,
    MediaProbe,
    OutputFile,
    Phase,
    PhaseManifest,
    Plan,
    read_edl_csv,
)
from shree_contracts.analysis import AudioSegments, Pause, Pauses, Word, Words, WordSource
from shree_jobs import assets, library
from shree_jobs.runtime import LocalStorage, MemoryEvents, MemoryStatus, run_task
from shree_jobs.runtime.runner import manifest_uri
from shree_jobs.runtime.storage import sha256_file
from shree_media.mastering import segments as audio_seg
from shree_media.probe import count_frames
from shree_media.sections import Boundaries
from shree_media.sections import to_contract as sections_contract

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

VIDEO = "fd8bc9bdad744be4b90b29f5220e784a"
SHA = "165293e3c1851046c196989bd035b0ba7dc0de12c347a056355236a028fb86c3"
RUN = "run-0002"
WORK = f"gs://p-shree-work/{VIDEO}"
LIB = "gs://p-shree-library"
FPS, SECONDS = 30, 40
SILENCES = [(26.0, 26.4), (30.0, 31.2)]
IDS = {"videoId": VIDEO, "sourceSha256": SHA}
FIXTURES = Path(__file__).parents[2] / "contracts/tests/fixtures" / VIDEO


def args(**kw: Any) -> JobArgs:
    return JobArgs(job=JobName.ASSETS, video_id=VIDEO, run_id=RUN, phase=Phase.ASSETS, work_prefix=WORK, **kw)


def ffmpeg(*a: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *a], check=True)


def commit(
    storage: LocalStorage, phase: Phase, files: dict[str, Path], inputs: list[OutputFile] = ()
) -> None:  # type: ignore[assignment]
    outs = []
    for name, path in files.items():
        info = storage.upload_file(path, f"{WORK}/{phase.value}/attempt-1.0/{name}")
        outs.append(OutputFile(uri=info.uri, sha256=info.sha256 or "", bytes=info.bytes))
    job = {Phase.INTAKE: JobName.INTAKE, Phase.ANALYSIS: JobName.ANALYZE}.get(phase, JobName.ASSETS)
    m = PhaseManifest(video_id=VIDEO, run_id=RUN, phase=phase, job=job, attempt="1.0", inputs=list(inputs),
                      outputs=outs, seconds=1, finished_at="2026-12-22T00:00:00Z")  # fmt: skip
    storage.write_bytes(manifest_uri(args(), 0, phase), m.model_dump_json().encode())


def write(path: Path, model: Any) -> Path:
    path.write_text(model.model_dump_json() if hasattr(model, "model_dump_json") else model, encoding="utf-8")
    return path


@pytest.fixture
def storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> LocalStorage:
    timing = getattr(request, "param", "")  # "squeezed" / "squeezed+accepted": a Whisper-hole passage
    monkeypatch.setenv(library.PREFIX_ENV, LIB)
    s = LocalStorage(tmp_path / "gcs")
    d = tmp_path / "files"
    d.mkdir()

    # 1-intake
    quiet = "+".join(f"between(t,{a},{b})" for a, b in SILENCES)
    tone = f"sine=f=300:d={SECONDS}:sample_rate=16000,volume='if({quiet},0,0.4)':eval=frame"
    ffmpeg("-f", "lavfi", "-i", tone,
           "-ac", "1", "-c:a", "pcm_s16le", str(d / "a.wav"))  # fmt: skip
    probe = MediaProbe(**IDS, width=1920, height=1080, fps_num=FPS, fps_den=1, total_frames=FPS * SECONDS,
                       duration=SECONDS, audio_offset=0.0)  # fmt: skip
    b = Boundaries(welcome=30, disclaimer=60, reading=90, end_card=36 * FPS, total=SECONDS * FPS)
    sections = sections_contract(b, video_id=VIDEO, source_sha256=SHA, fps=FPS)
    proxy = d / "proxy.mp4"
    proxy.write_bytes(b"proxy")
    original = OutputFile(uri=f"gs://p-shree-raw/{VIDEO}/{VIDEO}_rec.mov", sha256=SHA, bytes=10)
    commit(s, Phase.INTAKE, {"probe.json": write(d / "probe.json", probe),
                             "sections.json": write(d / "sections.json", sections),
                             "audio_plain.wav": d / "a.wav", "audio_normalised.wav": d / "a.wav",
                             "proxy.mp4": proxy}, [original])  # fmt: skip

    # 2-analysis
    pauses = Pauses(**IDS, pauses=[Pause(start=a, end=b) for a, b in SILENCES])
    ws, t = [], 3.1
    while t < 35.5:
        if not any(a - 0.45 < t < b for a, b in SILENCES):
            ws.append(
                Word(text=f"w{len(ws)}", start=round(t, 3), end=round(t + 0.4, 3), source=WordSource.WHISPER)
            )
        t += 0.5
    if timing:  # 6 words squeezed into 0.18 s at 12.1 s (the Dec 2026 DEV defect, in miniature)
        ws = [w for w in ws if not 12.0 <= w.start < 13.0]
        ws += [Word(text=f"s{k}", start=round(12.1 + 0.03 * k, 3), end=round(12.13 + 0.03 * k, 3),
                    source=WordSource.REDISTRIBUTED) for k in range(6)]  # fmt: skip
        ws.sort(key=lambda w: w.start)
    words = Words(**IDS, asr="fake:1", aligner="test", words=ws)
    commit(s, Phase.ANALYSIS, {"pauses.json": write(d / "pauses.json", pauses),
                               "words.json": write(d / "words.json", words)})  # fmt: skip

    # 4-decisions (the orchestrator's job in M3)
    dec = EditDecisions(
        **IDS, reading="Mithun (Gemini) 2027",
        cards=[{"start": 4.0, "title": "LUCKY NUMBERS", "lines": ["3, 7"], "duration": 6}],
        sign_panel={"start": 11.0, "title": "MITHUN • GEMINI", "subtitle": "2027", "sign": "gemini"},
        broll=[{"phrase_start": 21.0, "sentence_end": 25.9, "phrase": "w", "emotion": "Love", "moment": "m",
                "clip": "broll/Love/clip1.mp4", "clip_duration": 8.0}],
        timing_accepts=[{"start": 12.0, "end": 12.5, "approved_by": "Vijay"}] if "accepted" in timing else [],
    )  # fmt: skip
    commit(s, Phase.DECISIONS, {"decisions.json": write(d / "decisions.json", dec)})

    # shree-library
    # Shimmer = the approved Gemini parameters, split in two to exercise "extends"
    approved = json.loads((FIXTURES / "effects-plan_v3.json").read_text(encoding="utf-8"))["beauty"][
        "parameters"
    ]
    glow = approved.pop("glow")
    s.write_bytes(f"{LIB}/presets/Base.json", json.dumps(approved).encode())
    s.write_bytes(f"{LIB}/presets/Shimmer.json", json.dumps({"extends": "Base", "glow": glow}).encode())
    s.write_bytes(
        f"{LIB}/channel/reference.md",
        b"# Channel\n\n- Instagram: @shree_miracle\n- Facebook: Psychic Drishty\n",
    )
    Image.new("RGBA", (300, 300), (200, 120, 40, 255)).save(d / "logo.png")
    s.upload_file(d / "logo.png", f"{LIB}/branding/logo.png")
    Image.new("RGBA", (200, 200), (240, 200, 80, 255)).save(d / "gemini.png")
    s.upload_file(d / "gemini.png", f"{LIB}/horoscope/gemini.png")
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=1280x720:r=25:d=8", "-f", "lavfi", "-i", "sine=d=8",
           "-c:v", "libx264", "-c:a", "aac", "-shortest", str(d / "clip1.mp4"))  # fmt: skip
    s.upload_file(d / "clip1.mp4", f"{LIB}/broll/Love/clip1.mp4")
    # an opening reference (pinned like the real one): not in this recording
    ffmpeg(
        "-f", "lavfi", "-i", "anoisesrc=d=6:c=pink:r=16000:a=0.3:seed=3", "-c:a", "flac", str(d / "op.flac")
    )
    s.upload_file(d / "op.flac", f"{LIB}/models/openings/test-opening.flac")
    ref = {"id": "test-opening", "path": "openings/test-opening.flac", "sha256": sha256_file(d / "op.flac")}
    monkeypatch.setattr(audio_seg, "references", lambda: [ref])
    return s


def test_assets_builds_a_complete_validated_package(storage: LocalStorage) -> None:
    status, events = MemoryStatus([RUN]), MemoryEvents()
    assert run_task(args(), assets.work, storage=storage, status=status, events=events) is JobStatus.SUCCEEDED

    m = PhaseManifest.model_validate_json(storage.read_bytes(f"{WORK}/5-assets/manifest.json"))
    files = {o.uri.split("/attempt-1.0/", 1)[1]: storage.path(o.uri) for o in m.outputs}
    for name in ("plan.json", "effects-plan.json", "EDL.csv", "subtitles.srt", "validation.json",
                 "audio_segments.json"):  # fmt: skip
        assert name in files
    seg = AudioSegments.model_validate_json(files["audio_segments.json"].read_text())
    assert [x.kind.value for x in seg.segments] == ["narration"] and seg.opening is None

    eff = EffectsPlan.model_validate_json(files["effects-plan.json"].read_text())
    assert eff.sourceFile == f"{VIDEO}_rec.mov" and eff.proxySha256 == sha256_file(
        storage.path(
            next(
                o.uri
                for o in PhaseManifest.model_validate_json(
                    storage.read_bytes(f"{WORK}/1-intake/manifest.json")
                ).outputs
                if o.uri.endswith("proxy.mp4")
            )
        )
    )
    approved = json.loads((FIXTURES / "effects-plan_v3.json").read_text(encoding="utf-8"))["beauty"][
        "parameters"
    ]
    ours = eff.beauty.parameters.model_dump(exclude_none=True)
    assert eff.beauty.preset == "Shimmer"
    assert eff.pro is not None and eff.pro.audio.source is not None
    assert [(x.start, x.end) for x in eff.pro.audio.source.segments] == [
        (x.start, x.end) for x in seg.segments
    ]
    assert f"{LIB}/models/openings/test-opening.flac" in [i.uri for i in m.inputs]
    assert {k: ours[k] for k in approved} == approved  # "extends" resolved from the library, values intact
    assert {g.type.value for g in eff.graphics} == {"info_card", "sun_sign_panel"}
    for g in eff.graphics:
        assert files[g.file].stat().st_size > 0
    (br,) = eff.broll
    assert br.source_end <= br.sentence_end <= 26.0 + 1e-6
    clip = files[br.file]
    assert abs(count_frames(clip) - round(br.duration * FPS)) <= 1
    assert (
        "audio"
        not in subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(clip)],
            capture_output=True,
            text=True,
        ).stdout
    )
    for s in eff.static_layers:
        assert Image.open(files[s.file]).size == (1920, 1080)

    plan = Plan.model_validate_json(files["plan.json"].read_text())
    # silence removal is off by default: the 1.2 s silence (her handling cards, say) stays
    assert any(k.start < 30.6 < k.end for k in plan.keepRanges)
    assert json.loads(files["validation.json"].read_text())["silence_removal"] == "off"
    assert read_edl_csv(files["EDL.csv"].read_text()).rows
    report = json.loads(files["validation.json"].read_text())
    assert report["skipped_broll"] == [] and br.file in report["files"]
    assert report["timing"]["passed"] is True and report["timing"]["held"] == []
    lib_inputs = [i.uri for i in m.inputs if i.uri.startswith(LIB)]
    assert f"{LIB}/channel/reference.md" in lib_inputs and f"{LIB}/broll/Love/clip1.mp4" in lib_inputs


@pytest.mark.parametrize("storage", ["squeezed"], indirect=True)
def test_squeezed_words_hold_the_run_with_timestamps_reason_and_action(storage: LocalStorage) -> None:
    status = run_task(args(), assets.work, storage=storage, status=MemoryStatus([RUN]), events=MemoryEvents())
    assert status is not JobStatus.SUCCEEDED
    assert storage.stat(f"{WORK}/5-assets/manifest.json") is None  # nothing published
    held_files = [u for u in storage.list(f"{WORK}/5-assets/") if ".timing-held-task-" in u]
    assert len(held_files) == 1
    rep = json.loads(storage.read_bytes(held_files[0]))
    assert rep["passed"] is False
    kinds = {h["kind"] for h in rep["held"]}
    assert "squeezed_words" in kinds
    sq = next(h for h in rep["held"] if h["kind"] == "squeezed_words")
    assert sq["start"] == 12.1 and sq["end"] == 12.28  # original-recording seconds
    assert sq["words"].split()[:2] == ["s0", "s1"]
    assert "6 words placed in 0.18 s" in sq["reason"]
    assert "0:12.1-0:12.3" in sq["action"] and "timing_accepts" in sq["action"]


@pytest.mark.parametrize("storage", ["squeezed+accepted"], indirect=True)
def test_an_accepted_timing_moment_lets_the_run_through_and_is_reported(storage: LocalStorage) -> None:
    status = run_task(args(), assets.work, storage=storage, status=MemoryStatus([RUN]), events=MemoryEvents())
    assert status is JobStatus.SUCCEEDED
    m = PhaseManifest.model_validate_json(storage.read_bytes(f"{WORK}/5-assets/manifest.json"))
    files = {o.uri.split("/attempt-1.0/", 1)[1]: storage.path(o.uri) for o in m.outputs}
    timing = json.loads(files["validation.json"].read_text())["timing"]
    assert timing["passed"] is True and timing["held"] == []
    assert [a["kind"] for a in timing["accepted"]] and all(a["accepted"] for a in timing["accepted"])


def test_instagram_handle_comes_only_from_the_reference_file() -> None:
    assert library.instagram_handle("Follow on Instagram @shree_miracle.") == "@shree_miracle"
    with pytest.raises(library.LibraryError):
        library.instagram_handle("Facebook: Psychic Drishty\nemail me@example.com")


def test_emblem_lookup() -> None:
    names = ["horoscope/Gemini.GIF", "horoscope/cancer.png", "horoscope/notes.txt"]
    assert library.emblem_name("gemini", names) == "horoscope/Gemini.GIF"
    with pytest.raises(library.LibraryError):
        library.emblem_name("leo", names)


def test_library_prefix() -> None:
    assert (
        library.prefix({"GOOGLE_CLOUD_PROJECT": "jinni-editor-dev"}) == "gs://jinni-editor-dev-shree-library"
    )
    assert library.prefix({library.PREFIX_ENV: "gs://x/"}) == "gs://x"
    with pytest.raises(library.LibraryError):
        library.prefix({})


def test_missing_decisions_fail(storage: LocalStorage) -> None:
    storage.path(f"{WORK}/4-decisions/manifest.json").unlink()
    with pytest.raises(FileNotFoundError):
        run_task(args(), assets.work, storage=storage, status=MemoryStatus([RUN]), events=MemoryEvents())


def test_validate_refuses_a_short_overlay(storage: LocalStorage, monkeypatch: pytest.MonkeyPatch) -> None:
    real = assets.render_graphic
    monkeypatch.setattr(
        assets, "render_graphic", lambda g, out, emblem=None: real(g, out, emblem=emblem) // 2
    )
    with pytest.raises(assets.AssetsError, match="shorter"):
        run_task(args(), assets.work, storage=storage, status=MemoryStatus([RUN]), events=MemoryEvents())
    assert storage.stat(f"{WORK}/5-assets/manifest.json") is None


def test_instagram_handle_from_a_profile_link() -> None:
    # the channel reference file (Dec 2026) gives Instagram as a link, not an @handle
    line = "- **Instagram:** https://www.instagram.com/shree_miracle"
    assert library.instagram_handle(line) == "@shree_miracle"


def test_library_naming_rules() -> None:
    assert library.broll_object("Claude", "Love", "Crush proposing with a rose.mp4") == (
        "broll/Love/claude-crush-proposing-with-a-rose.mp4"
    )
    assert library.broll_object("pexels", "Relationship", "6028842-hd_1920_1080_25fps.mp4") == (
        "broll/Love/pexels-6028842-hd-1920-1080-25fps.mp4"
    )
    assert library.broll_object("Claude", "Neutral-calm", "Meditation, third-eye glow.mp4").startswith(
        "broll/Neutral-calm/"
    )
    assert library.emblem_object("Gemini Twins Emblem-3.gif") == "horoscope/gemini.gif"
    assert library.emblem_object("Capricorn Gold Emblem.png") == "horoscope/capricorn.png"
    with pytest.raises(library.LibraryError):
        library.broll_object("pexels", "New folder", "x.mp4")
    with pytest.raises(library.LibraryError):
        library.emblem_object("Golden Lotus.png")


def test_silence_removal_is_configurable(storage: LocalStorage, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(assets.SILENCE_REMOVAL_ENV, "on")
    status, events = MemoryStatus([RUN]), MemoryEvents()
    assert run_task(args(), assets.work, storage=storage, status=status, events=events) is JobStatus.SUCCEEDED
    m = PhaseManifest.model_validate_json(storage.read_bytes(f"{WORK}/5-assets/manifest.json"))
    files = {o.uri.split("/attempt-1.0/", 1)[1]: storage.path(o.uri) for o in m.outputs}
    plan = Plan.model_validate_json(files["plan.json"].read_text())
    assert not any(k.start < 30.6 < k.end for k in plan.keepRanges)  # on: the 1.2 s silence is shortened
    assert json.loads(files["validation.json"].read_text())["silence_removal"] == "on"


def test_audio_segments_find_the_opening_without_timestamps(storage: LocalStorage, tmp_path: Path) -> None:
    """The opening is found by the pinned reference wherever it plays after the reading's start."""
    d = tmp_path / "op"
    d.mkdir()
    ref_file = storage.path(f"{LIB}/models/openings/test-opening.flac")
    # 3 s of the tone, then the opening at 3.4 s (inside SNAP_S of the reading's start), then the tone again
    ffmpeg("-f", "lavfi", "-i", "sine=f=300:d=3.4:sample_rate=16000", "-i", str(ref_file),
           "-f", "lavfi", "-i", "sine=f=300:d=30:sample_rate=16000",
           "-filter_complex", "[0:a][1:a][2:a]concat=n=3:v=0:a=1",
           "-ac", "1", "-c:a", "pcm_s16le", str(d / "p.wav"))  # fmt: skip

    class Ctx:
        in_dir = d / "in"

        def fetch_uri(self, uri: str, sha256: str | None = None, name: str | None = None) -> Path:
            dest = self.in_dir / (name or uri.rsplit("/", 1)[-1])
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(storage.read_bytes(uri))
            assert sha256 is None or sha256_file(dest) == sha256
            return dest

    probe = MediaProbe(**IDS, width=1920, height=1080, fps_num=FPS, fps_den=1, total_frames=FPS * SECONDS,
                       duration=SECONDS, audio_offset=0.0)  # fmt: skip
    b = Boundaries(welcome=30, disclaimer=60, reading=90, end_card=36 * FPS, total=SECONDS * FPS)
    sections = sections_contract(b, video_id=VIDEO, source_sha256=SHA, fps=FPS)
    seg = assets.audio_segments(Ctx(), probe, sections, d / "p.wav")  # type: ignore[arg-type]
    kinds = [(x.kind.value, x.start, x.end) for x in seg.segments]
    assert kinds[0][0] == "opening" and kinds[0][1] == 3.0 and abs(kinds[0][2] - 9.4) < 0.06
    assert kinds[1] == ("narration", kinds[0][2], 36.0)
    assert seg.opening is not None and seg.opening.reference == "test-opening"
