# ruff: noqa: E501
"""Audio-only loudness repair: video copied bit-exact, reading to target, intro untouched, peaks limited,
processing delay measured and removed, batch mode create-only."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dev"))
import audio_repair as ar

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


def make_edit(path: Path) -> None:
    """12 s: a hot 'intro' (0-3 s, peaks above full scale) then a quiet 'reading' (3-12 s), H.264 video."""
    tone = (
        "aevalsrc='if(lt(t,3),1.6*sin(2*PI*440*t),0.05*sin(2*PI*300*t)*(1+0.5*sin(2*PI*2*t)))':s=48000:d=12"
    )
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=12",
                    "-f", "lavfi", "-i", tone, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "192k", "-shortest", str(path)], check=True)  # fmt: skip


@pytest.fixture(scope="module")
def edit(tmp_path_factory: pytest.TempPathFactory) -> Path:
    p = tmp_path_factory.mktemp("edit") / "edit.mp4"
    make_edit(p)
    return p


def test_repairs_the_reading_and_keeps_the_video_and_the_intro(edit: Path, tmp_path: Path) -> None:
    out = tmp_path / "repaired.mp4"
    rep = ar.repair(edit, out, 3.0, 11.5, target=-16.0, tp=-1.5, mode="edit")
    assert rep.passed, rep.problems
    assert out.exists() and out.with_suffix(".audio-repair.json").exists()
    assert rep.video_sha256_equal and rep.lag_samples == [0, 0, 0]
    assert rep.sample_rate == 48000 and rep.protected and all(p["correlation"] >= 0.98 for p in rep.protected)
    assert abs(rep.after_reading["I"] + 16.0) <= 0.5 and rep.after_whole["TP"] <= -1.5
    assert rep.gain_db > 10  # the quiet reading was raised
    # the intro keeps its recorded level, apart from peak limiting (it was above full scale)
    before, after = ar.pcm(edit, 0.5, 2.0, 48000), ar.pcm(out, 0.5, 2.0, 48000)
    rms = lambda x: 20 * np.log10(np.sqrt(np.mean(np.square(x))) + 1e-12)  # noqa: E731
    assert abs(rms(before) - rms(after)) < 4.5  # limited from +4 dBFS peaks to -2.5, not re-levelled
    assert np.max(np.abs(after)) < 10 ** (-1.5 / 20)
    report = json.loads(out.with_suffix(".audio-repair.json").read_text())
    assert report["passed"] is True and report["gain_db"] == rep.gain_db


def test_never_overwrites(edit: Path, tmp_path: Path) -> None:
    out = tmp_path / "exists.mp4"
    out.write_bytes(b"keep me")
    with pytest.raises(ar.RepairError, match="already exists"):
        ar.repair(edit, out, 3.0, 11.5, mode="edit")
    assert out.read_bytes() == b"keep me"
    with pytest.raises(ar.RepairError, match="new file"):
        ar.repair(edit, edit, 3.0, 11.5, mode="edit")


def test_a_failed_check_writes_nothing(edit: Path, tmp_path: Path) -> None:
    out = tmp_path / "unreachable.mp4"
    rep = ar.repair(
        edit, out, 3.0, 11.5, target=-3.0, tp=-1.5, mode="edit"
    )  # -3 LUFS cannot fit under -1.5 dBTP
    assert not rep.passed and not out.exists()
    assert out.with_suffix(".audio-repair.json").exists()  # the report says why
    first = out.with_suffix(".audio-repair.json").read_bytes()
    rep2 = ar.repair(
        edit, out, 3.0, 11.5, target=-3.0, tp=-1.5, mode="edit"
    )  # again: the first report is kept
    assert out.with_suffix(".audio-repair.json").read_bytes() == first and rep2.qc_report != str(
        out.with_suffix(".audio-repair.json")
    )
    assert not list(tmp_path.glob(".audio-repair-*"))  # no temporary files left behind


def test_a_build_specific_processing_delay_is_measured_and_removed(edit: Path, tmp_path: Path) -> None:
    """Vijay's Windows ffmpeg delayed the limiter output by 48 samples (1 ms look-ahead) where the CI build
    does not. Simulate that: the delay is measured on an excerpt and removed, and the strict check still
    requires lag 0 at every check point."""
    out = tmp_path / "delayed.mp4"
    rep = ar.repair(edit, out, 3.0, 11.5, extra_filter="adelay=delays=48S:all=1", mode="edit")
    assert rep.processing_delay_samples == 48
    assert rep.passed, rep.problems
    assert rep.lag_samples == [0, 0, 0] and rep.audio_duration_s[0] == pytest.approx(
        rep.audio_duration_s[1], abs=0.022
    )


def test_lag_check_still_catches_a_shift() -> None:
    rng = np.random.default_rng(1)
    a = rng.standard_normal(48000 * 3).astype(np.float32)
    b = np.concatenate([np.zeros(48, np.float32), a])[: len(a)]
    assert ar.lag_samples(a, a, 48000) == 0
    assert ar.lag_samples(a, b, 48000) == 48
    assert ar.lag_samples(b, a, 48000) == -48


def test_align_filter() -> None:
    assert (
        ar.align_filter(48, 1000)
        == "atrim=start_sample=48,asetpts=N/SR/TB,apad,atrim=end_sample=1000,asetpts=N/SR/TB"
    )
    assert ar.align_filter(-5, 1000).startswith("adelay=delays=5S:all=1,")  # an early result is delayed
    assert ar.align_filter(0, 1000) == "apad,atrim=end_sample=1000,asetpts=N/SR/TB"


def _clip(path: Path, expr: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=12",
                    "-f", "lavfi", "-i", f"aevalsrc='{expr}':s=48000:d=12", "-c:v", "libx264", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-shortest", str(path)], check=True)  # fmt: skip


SPEECH = "0.05*sin(2*PI*300*t)*gt(sin(2*PI*0.5*t),0)"  # 1 s of 'speech', 1 s of pause


def test_noise_check_fails_when_noise_is_raised_relative_to_speech(tmp_path: Path) -> None:
    """The original is clean in its pauses; the edit carries hiss there: the gain would lift it with the
    speech, so speech-to-noise drops far below the original's and nothing is written."""
    orig, edit = tmp_path / "orig.mp4", tmp_path / "noisy-edit.mp4"
    _clip(orig, f"if(lt(t,3),0.5*sin(2*PI*440*t),{SPEECH}+0.0005*sin(2*PI*5000*t))")
    _clip(edit, f"if(lt(t,3),0.5*sin(2*PI*440*t),0.2*({SPEECH})+0.02*sin(2*PI*5000*t))")
    out = tmp_path / "noisy.mp4"
    rep = ar.repair(edit, out, 3.0, 11.5, original=orig, mode="edit")
    assert not rep.passed and not out.exists()
    assert any("background noise" in p for p in rep.problems), rep.problems


def test_noise_check_passes_when_only_the_level_changed(tmp_path: Path) -> None:
    orig, edit = tmp_path / "orig.mp4", tmp_path / "quiet-edit.mp4"
    _clip(orig, f"if(lt(t,3),0.5*sin(2*PI*440*t),{SPEECH}+0.002*sin(2*PI*5000*t))")
    _clip(edit, f"if(lt(t,3),0.5*sin(2*PI*440*t),0.1*({SPEECH}+0.002*sin(2*PI*5000*t)))")
    rep = ar.repair(edit, tmp_path / "ok.mp4", 3.0, 11.5, original=orig, mode="edit")
    assert rep.passed, rep.problems
    n = rep.noise_floor_db
    assert abs(n["snr_repaired_db"] - n["snr_original_db"]) < 1.5


def _sections(path: Path, sha: str, frames: int, reading: tuple[int, int]) -> None:
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schemaVersion": 1, "sourceSha256": sha, "fps": 30.0, "total_frames": frames,
                                "sections": [{"kind": "intro", "start_frame": 0, "end_frame": reading[0]},
                                             {"kind": "reading", "start_frame": reading[0], "end_frame": reading[1]},
                                             {"kind": "end_card", "start_frame": reading[1], "end_frame": frames}]}))  # fmt: skip


def test_batch_reads_the_section_manifest_repairs_and_never_overwrites(edit: Path, tmp_path: Path) -> None:
    hq, orig, review = tmp_path / "HQ1080", tmp_path / "videos", tmp_path / "Review"
    hq.mkdir(), orig.mkdir()
    shutil.copy(edit, orig / "aaa.mov")
    sha = ar.sha256_file(orig / "aaa.mov")
    _sections(review / "vid" / "run" / "sections.json", sha, 360, (90, 345))  # 3.0 .. 11.5 s
    shutil.copy(edit, hq / "Aaa-2027-HQ1080.mp4")
    (hq / "Aaa-2027-HQ1080_render_report.json").write_text(
        json.dumps({"sourceSha256": sha, "nb_frames": 360})
    )
    shutil.copy(edit, hq / "Bbb-2027-HQ1080.mp4")  # no render report yet: still being written
    slept: list[float] = []
    res = ar.batch(hq, orig, review, target=-16.0, tp=-1.5, names=("Aaa", "Bbb"), wait_s=600, poll_s=600,
                   sleep=slept.append)  # fmt: skip
    a = res["Aaa"]
    assert a["status"] == "repaired" and a["reading_s"] == [3.0, 11.5], a
    assert (hq / "Aaa-2027-HQ1080-audiofix.mp4").exists() and Path(str(a["qc_report"])).exists()
    assert res["Bbb"]["status"] == "not rendered yet" and slept == [600]
    assert (hq / "Aaa-2027-HQ1080.mp4").read_bytes() == edit.read_bytes()  # the render is never touched
    fixed = (hq / "Aaa-2027-HQ1080-audiofix.mp4").read_bytes()
    res2 = ar.batch(hq, orig, review, target=-16.0, tp=-1.5, names=("Aaa",))
    assert res2["Aaa"]["status"] == "already repaired"
    assert (hq / "Aaa-2027-HQ1080-audiofix.mp4").read_bytes() == fixed  # never overwritten
    assert len(list(hq.glob("audio-repair-batch-*.json"))) >= 1


def test_batch_refuses_an_edit_with_cuts(edit: Path, tmp_path: Path) -> None:
    review = tmp_path / "Review"
    _sections(review / "v" / "r" / "sections.json", "abc", 400, (90, 345))
    with pytest.raises(ar.RepairError, match="has cuts"):
        ar.reading_from_sections(review, "abc", 360)


def test_rebuild_from_the_original_matches_the_edit_timing(tmp_path: Path) -> None:
    """Rebuild mode: the render's voice branch on the original, calibrated, aligned to the edit (lag 0)."""
    orig = tmp_path / "orig.mp4"
    _clip(orig, f"if(lt(t,3),0.5*sin(2*PI*440*t),4*({SPEECH})*(1+0.3*sin(2*PI*7*t)))")
    edit = tmp_path / "edit.mp4"  # what the broken render made: the reading's level far too low
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(orig), "-map", "0:v", "-map", "0:a", "-c:v", "copy",
                    "-af", "aresample=48000,volume='if(lt(t,3),1,0.03)':eval=frame", "-c:a", "aac", "-b:a", "192k",
                    str(edit)], check=True)  # fmt: skip
    rep = ar.repair(edit, tmp_path / "rebuilt.mp4", 3.0, 11.5, original=orig, mode="rebuild")
    assert rep.mode == "rebuild" and rep.rebuild["voice_latency_samples"] is not None
    assert rep.video_sha256_equal and rep.lag_samples and all(x == 0 for x in rep.lag_samples)
    assert abs(rep.after_reading["I"] + 16.0) <= 0.5 and rep.after_whole["TP"] <= -1.5


def test_gain_only_inside_the_reading() -> None:
    f = ar.gain_filter(6.0, 15.833, 777.433, 0.25, -2.5, 48000)
    assert "if(lt(t,15.833),1," in f and "if(lt(t,777.433)," in f and ",1))))" in f
    assert (
        "alimiter=limit=0.749894" in f
        and "attack=0.1:release=1" in f
        and "latency=1" in f
        and "aresample=192000" in f
    )


SPEECH_HISS = f"if(lt(t,3),0.5*sin(2*PI*440*t),4*({SPEECH})*(1+0.3*sin(2*PI*7*t))+0.003*sin(2*PI*5000*t))"


def test_source_mode_keeps_the_original_speech_to_noise(tmp_path: Path) -> None:
    """The edit's compressor lifted the pauses (noise) with the speech: repairing the edit fails the noise
    gate; the original's audio with a static gain keeps its ratio and passes every check."""
    orig = tmp_path / "orig.mp4"
    _clip(orig, SPEECH_HISS)
    edit = tmp_path / "edit.mp4"  # intro raw, reading compressed (pauses lifted) and far too quiet
    fc = (
        "[0:a]aresample=48000,asplit=2[a][b];[a]volume='lt(t,3)':eval=frame[raw];"
        "[b]acompressor=threshold=-45dB:ratio=8:attack=5:release=200:makeup=1,volume='gte(t,3)*0.05':eval=frame[v];"
        "[raw][v]amix=inputs=2:normalize=0[aout]"
    )
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(orig), "-filter_complex", fc, "-map", "0:v",
                    "-map", "[aout]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", str(edit)], check=True)  # fmt: skip
    bad = ar.repair(edit, tmp_path / "from-edit.mp4", 3.0, 11.5, original=orig, mode="edit")
    assert not bad.passed and any("background noise" in p for p in bad.problems), bad.problems
    rep = ar.repair(edit, tmp_path / "from-source.mp4", 3.0, 11.5, original=orig, mode="source")
    assert rep.passed, rep.problems
    n = rep.noise_floor_db
    assert abs(n["snr_repaired_db"] - n["snr_original_db"]) < 1.0
    assert rep.video_sha256_equal and rep.lag_samples == [0, 0, 0] and rep.lag_vs_edit_samples == [0]
    assert abs(rep.after_reading["I"] + 16.0) <= 0.5 and rep.after_whole["TP"] <= -1.5


def test_source_mode_removes_a_build_specific_delay(tmp_path: Path) -> None:
    orig = tmp_path / "orig.mp4"
    _clip(orig, SPEECH_HISS)
    edit = tmp_path / "edit.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(orig), "-map", "0:v", "-map", "0:a", "-c:v", "copy",
                    "-af", "aresample=48000,volume='if(lt(t,3),1,0.05)':eval=frame", "-c:a", "aac", "-b:a", "192k",
                    str(edit)], check=True)  # fmt: skip
    rep = ar.repair(edit, tmp_path / "out.mp4", 3.0, 11.5, original=orig, mode="source",
                    extra_filter="adelay=delays=48S:all=1")  # fmt: skip
    assert rep.processing_delay_samples == 48 and rep.passed, rep.problems
    assert rep.lag_samples == [0, 0, 0] and rep.lag_vs_edit_samples == [0]


def test_source_mode_needs_the_original(edit: Path, tmp_path: Path) -> None:
    with pytest.raises(ar.RepairError, match="needs --original"):
        ar.repair(edit, tmp_path / "x.mp4", 3.0, 11.5, mode="source")


def test_auto_tries_source_first(tmp_path: Path) -> None:
    orig = tmp_path / "orig.mp4"
    _clip(orig, SPEECH_HISS)
    edit = tmp_path / "edit.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(orig), "-map", "0:v", "-map", "0:a", "-c:v", "copy",
                    "-af", "aresample=48000,volume='if(lt(t,3),1,0.05)':eval=frame", "-c:a", "aac", "-b:a", "192k",
                    str(edit)], check=True)  # fmt: skip
    rep = ar.repair(edit, tmp_path / "out.mp4", 3.0, 11.5, original=orig, mode="auto")
    assert rep.passed and rep.mode == "source" and rep.earlier_attempts == []


def test_source_mode_keeps_the_approved_level_of_the_protected_sections(tmp_path: Path) -> None:
    """The delivered edit's intro is quieter than the original's (as approved): source mode takes the
    protected sections from the edit, so their level stays the approved one; only peaks are limited."""
    orig = tmp_path / "orig.mp4"
    _clip(orig, SPEECH_HISS)
    edit = tmp_path / "edit.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(orig), "-map", "0:v", "-map", "0:a", "-c:v", "copy",
                    "-af", "aresample=48000,volume='if(lt(t,3),0.8,0.05)':eval=frame", "-c:a", "aac", "-b:a", "192k",
                    str(edit)], check=True)  # fmt: skip
    rep = ar.repair(edit, tmp_path / "out.mp4", 3.0, 11.5, original=orig, mode="source")
    assert rep.passed, rep.problems
    intro = rep.protected[0]
    assert abs(float(intro["rms_change_db"])) < 0.3 and float(intro["correlation"]) > 0.99  # type: ignore[arg-type]
    w = rep.reading_windows
    assert len(w) == len(rep.lag_samples) and all("encode_residual_db" in x for x in w)


def test_batch_cli_takes_only_the_named_videos(tmp_path: Path) -> None:
    hq = tmp_path / "HQ1080"
    hq.mkdir()
    rc = ar.main(["--batch", "--hq-dir", str(hq), "--originals", str(tmp_path), "--review", str(tmp_path),
                  "--videos", "Libra", "Scorpio"])  # fmt: skip
    summary = json.loads(next(hq.glob("audio-repair-batch-*.json")).read_text())
    assert set(summary) == {"Libra", "Scorpio"} and rc == 1  # not rendered here: nothing repaired


def test_gain_curve_expression_matches_the_numeric_curve(tmp_path: Path) -> None:
    """The ffmpeg expression and the reference scaling used by the checks are the same curve."""
    pts = ar.gain_points(2.0, 9.0, 0.25, 6.0, 5.0, -4.0)
    wav = tmp_path / "ones.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "aevalsrc=1:s=48000:d=10",
                    "-af", f"volume='{ar.piecewise_expr(pts)}':eval=frame:precision=float", "-c:a", "pcm_f32le",
                    str(wav)], check=True)  # fmt: skip
    got = ar.pcm_exact(wav, 0.0, 10.0, 48000)
    want = ar.curve_at(pts, 0.0, len(got), 48000)
    # eval=frame: the gain is evaluated once per audio frame (1024 samples), so compare away from the ramps
    for t in (1.0, 3.0, 4.5, 6.0, 8.5, 9.5):
        i = int(t * 48000)
        assert abs(got[i] - want[i]) < 1e-3, t


def test_shared_opening_is_found_by_comparing_recordings(tmp_path: Path) -> None:
    shared = "0.3*sin(2*PI*330*t)*sin(2*PI*0.9*t)"
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    _clip(a, f"if(lt(t,7),{shared},0.2*sin(2*PI*500*t))")
    _clip(b, f"if(lt(t,7),{shared},0.2*sin(2*PI*230*t+1))")
    end = ar.shared_opening_end(a, [b], 0.5, search_s=11.0)
    assert end is not None and abs(end - 7.0) <= 0.1


def test_source_mode_gives_the_opening_its_own_gain(tmp_path: Path) -> None:
    """A loud shared opening and a quiet reading each end at the target (one static gain each)."""
    orig = tmp_path / "orig.mp4"
    _clip(
        orig,
        f"if(lt(t,3),0.5*sin(2*PI*440*t),if(lt(t,7),1.5*({SPEECH})*(1+0.3*sin(2*PI*5*t)),0.5*({SPEECH})+0.002*sin(2*PI*5000*t)))",
    )
    edit = tmp_path / "edit.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(orig), "-map", "0:v", "-map", "0:a", "-c:v", "copy",
                    "-af", "aresample=48000,volume='if(lt(t,3),1,0.05)':eval=frame", "-c:a", "aac", "-b:a", "192k",
                    str(edit)], check=True)  # fmt: skip
    rep = ar.repair(edit, tmp_path / "out.mp4", 3.0, 11.5, original=orig, mode="source", opening_end=7.0)
    assert rep.passed, rep.problems
    seg = rep.rebuild["after_segments"]
    assert abs(seg["opening"]["I"] + 16) <= 0.5 and abs(seg["reading"]["I"] + 16) <= 0.5  # type: ignore[index]
    assert rep.rebuild["gains_db"]["opening"] < rep.rebuild["gains_db"]["reading"]  # type: ignore[index]
    assert len(rep.reading_windows) == 4 and rep.reading_windows[0]["start_s"] < 7.0


def test_transient_rule_leaves_out_isolated_knocks_only() -> None:
    sr = 48000
    x = np.zeros((sr * 2, 1), dtype=np.float32)
    x[1000 : 1000 + int(0.04 * sr)] = 1.6  # 40 ms over full scale, isolated: left out
    x[30000 : 30000 + int(0.15 * sr)] = 1.4  # 150 ms: too long, counts
    x[70000:70100] = 1.3  # two events 50 ms apart: not isolated, count
    x[72400:72500] = 1.3
    events, spans = ar.transient_events(x, sr)
    assert [e["excluded"] for e in events] == [True, False, False, False]
    assert len(spans) == 1 and spans[0][0] < 1000 and spans[0][1] > 1000 + int(0.04 * sr)


def test_transient_rule_caps_the_reduction(tmp_path: Path) -> None:
    """An isolated knock far above full scale would need more than 12 dB: reported as a problem."""
    orig = tmp_path / "orig.mp4"
    _clip(orig, f"if(lt(t,3),0.5*sin(2*PI*440*t),{SPEECH}+if(between(t,5.0,5.03),12*sin(2*PI*900*t),0))")
    edit = tmp_path / "edit.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(orig), "-map", "0:v", "-map", "0:a", "-c:v", "copy",
                    "-af", "aresample=48000,volume='if(lt(t,3),1,0.05)':eval=frame", "-c:a", "aac", "-b:a", "192k",
                    str(edit)], check=True)  # fmt: skip
    rep = ar.repair(edit, tmp_path / "out.mp4", 3.0, 11.5, original=orig, mode="source")
    left = [e for w in rep.reading_windows for e in w["transients"] if e["left_out"]]  # type: ignore[union-attr]
    assert left, rep.reading_windows
    assert not rep.passed and any("transient at" in p for p in rep.problems), rep.problems


def test_approved_ride_is_part_of_the_intended_gain() -> None:
    pts = ar.with_rides(ar.gain_points(2.0, 20.0, 0.25, 6.0), [(10.0, 11.0, -7.0)])
    g = 10 ** (6 / 20)
    assert ar.curve_at(pts, 9.0, 1, 1)[0] == pytest.approx(g)
    assert ar.curve_at(pts, 10.5, 1, 1)[0] == pytest.approx(g * 10 ** (-7 / 20))
    assert ar.curve_at(pts, 12.0, 1, 1)[0] == pytest.approx(g)
    with pytest.raises(ar.RepairError, match="overlaps a gain change"):  # across the reading's ramp
        ar.with_rides(ar.gain_points(2.0, 20.0, 0.25, 6.0), [(2.1, 3.0, -3.0)])


def test_approved_ride_lowers_its_span_and_is_recorded(tmp_path: Path) -> None:
    """The approved ride lowers exactly its span by its amount (the checks still pass: the ride is part of
    the intended gain), the QC report records it, and rides outside the rules are refused. The real case
    (Scorpio's emphasised 'obstacle', -7 dB) was tested on the recording itself."""
    orig = tmp_path / "orig.mp4"
    _clip(orig, SPEECH_HISS)
    edit = tmp_path / "edit.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(orig), "-map", "0:v", "-map", "0:a", "-c:v", "copy",
                    "-af", "aresample=48000,volume='if(lt(t,3),1,0.05)':eval=frame", "-c:a", "aac", "-b:a", "192k",
                    str(edit)], check=True)  # fmt: skip
    plain = ar.repair(edit, tmp_path / "plain.mp4", 3.0, 11.5, original=orig, mode="source")
    rep = ar.repair(
        edit, tmp_path / "ride.mp4", 3.0, 11.5, original=orig, mode="source", rides=[(7.0, 8.0, -6.0)]
    )
    assert plain.passed and rep.passed, rep.problems
    assert rep.rebuild["approved_rides"] == [
        {"start_s": 7.0, "end_s": 8.0, "gain_db": -6.0, "fade_s": ar.RIDE_FADE_S}
    ]
    a = ar.pcm_exact(tmp_path / "plain.mp4", 7.1, 0.8, 48000)
    b = ar.pcm_exact(tmp_path / "ride.mp4", 7.1, 0.8, 48000)
    rms = lambda x: 20 * np.log10(np.sqrt(np.mean(np.square(x.astype(np.float64)))))  # noqa: E731
    assert rms(b) - rms(a) == pytest.approx(
        -6.0, abs=0.7
    )  # the closed loop may move the reading gain slightly
    for bad in ([(5.0, 6.0, -20.0)], [(5.0, 6.0, 3.0)], [(1.0, 2.0, -3.0)], [(4.0, 10.5, -3.0)]):
        with pytest.raises(ar.RepairError, match="approved ride"):
            ar.repair(edit, tmp_path / "bad.mp4", 3.0, 11.5, original=orig, mode="source", rides=bad)
