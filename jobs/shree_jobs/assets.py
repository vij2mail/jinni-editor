"""assets-job (phase 5-assets): the edit package the render needs.

Reads intake (probe, sections, audio, proxy hash), analysis (pauses, words) and the orchestrator's
``4-decisions/decisions.json`` (EditDecisions from the LLM nodes), plus presets, the channel
reference, logo, emblem and B-roll clips from shree-library (``shree_jobs.library``). Writes:

* ``plan.json``, ``effects-plan.json`` (v3 + pro), ``EDL.csv``, ``subtitles.srt``
* ``assets/``: one VP9-alpha WebM per info card / sun-sign panel / subscribe button, one PNG per
  keyword text, the static branding and logo layers, and each B-roll clip trimmed to its placed
  length, muted, at most 1080 lines and at the video's frame rate (4K decodes would slow the render)
* ``validation.json``: what was checked, and the B-roll moments the builder skipped and why
* ``audio_segments.json``: the reading split into the shared pre-produced opening (found by a pinned
  reference from the library's ``models/openings/``, never by fixed timestamps) and her narration; each
  gets its own static gain in the render (M2-13)

Every timing rule lives in shree_media.plan (the contracts re-check the channel rules on load).
The job fails rather than ship a package with a missing or wrong-length file.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

from shree_contracts import (
    AudioSegments,
    EditDecisions,
    EffectsPlan,
    MediaProbe,
    OutputFile,
    Pauses,
    Phase,
    Sections,
    Words,
    write_edl_csv,
)
from shree_contracts.analysis import SectionKind
from shree_media.audio import load_wav
from shree_media.beauty import load_preset
from shree_media.ffmpeg import run_tool
from shree_media.graphics import branding_layer, logo_layer, render_graphic, render_keyword, write_png
from shree_media.mastering import segments as audio_seg
from shree_media.pauses import detect_pauses
from shree_media.plan import cut
from shree_media.plan.build import Edit, Inputs, build
from shree_media.probe import count_frames
from shree_media.render.profile import framing
from shree_media.timing_qc import check as timing_check

from shree_jobs import library
from shree_jobs.runtime import JobContext
from shree_jobs.runtime.runner import failure_uri
from shree_jobs.runtime.storage import join

BEAUTY_PRESET = "Shimmer"


class AssetsError(RuntimeError):
    pass


class TimingHeldError(AssetsError):
    """The per-run word-timing / subtitle check found squeezed words or unreadable subtitles (shree_media.
    timing_qc): deterministic, so not retried; the run stops until a person checks the listed moments and
    retimes them or adds ``timing_accepts`` to the decisions, then resumes."""

    permanent = True


def timing_held_uri(ctx: JobContext) -> str:
    """``5-assets/attempt-<n>.timing-held-task-<i>.json``: the held run's timing report."""
    return failure_uri(ctx.args, ctx.task.index).replace(".failed-task-", ".timing-held-task-")


def _reading_span(sections: Sections) -> tuple[float, float]:
    return sections.seconds(SectionKind.READING)[0], sections.seconds(SectionKind.END_CARD)[0]


SILENCE_REMOVAL_ENV = "SHREE_SILENCE_REMOVAL"


def silence_removal() -> bool:
    """Automatic silence/pause removal: off unless the job's env says ``on`` (see work())."""
    return os.environ.get(SILENCE_REMOVAL_ENV, "off").strip().lower() in ("on", "1", "true", "yes")


def _pro_preset() -> dict[str, Any]:
    from importlib import resources

    data = resources.files("shree_media.data").joinpath("preset_pro.json").read_text(encoding="utf-8")
    return dict(json.loads(data))


def _by_name(outputs: list[OutputFile]) -> dict[str, OutputFile]:
    return {o.uri.rsplit("/", 1)[-1]: o for o in outputs}


def _broll_clip(src: Path, out: Path, duration: float, fps: Fraction) -> None:
    """Trim to the placed length, drop audio, cap at 1080 lines, constant frame rate."""
    run_tool([
        "ffmpeg", "-v", "error", "-nostdin", "-n", "-i", str(src), "-t", f"{duration:.3f}", "-an",
        "-vf", f"scale=-2:'min(1080,ih)':flags=lanczos,fps={fps},format=yuv420p",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-movflags", "+faststart", str(out),
    ])  # fmt: skip


def _expected_frames(duration: float, fps: float) -> int:
    return round(duration * fps)


def audio_segments(ctx: JobContext, probe: MediaProbe, sections: Sections, plain: Path) -> AudioSegments:
    """Find the shared opening in this recording (intake's ``audio_plain.wav``, on the video clock) with each
    pinned reference from the library (SHA-256 checked), searching from the reading's start."""
    r0, r1 = (round(x, 4) for x in sections.seconds(SectionKind.READING))
    root = ctx.in_dir / "models"
    match = None
    for ref in audio_seg.references():
        uri = join(library.prefix(), f"{library.MODELS}{ref['path']}")
        ctx.fetch_uri(uri, sha256=ref["sha256"], name=f"models/{ref['path']}")
        match = audio_seg.find_opening(plain, audio_seg.reference_path(ref, root), r0, reference_id=ref["id"])
        if match is not None:
            break
    parts = audio_seg.segments_for((r0, r1), match)
    has_opening = any(k == "opening" for k, _, _ in parts)
    if match is None:
        note, opening = "no pinned opening reference matched: the reading is one narration segment", None
    else:
        note = f"opening {match.reference} at {match.start}-{match.end} s (correlation {match.correlation})"
        opening = {"reference": match.reference, "correlation": match.correlation} if has_opening else None
    return AudioSegments.model_validate({
        "videoId": probe.videoId, "sourceSha256": probe.sourceSha256, "reading": (r0, r1),
        "segments": [{"kind": k, "start": a, "end": b} for k, a, b in parts],
        "opening": opening, "note": note,
    })  # fmt: skip


def validate(edit: Edit, out: Path, fps: float, frames: dict[str, int]) -> dict[str, Any]:
    """Every file the effects-plan names exists; animated overlays and B-roll cover their time."""
    eff = edit.effects
    named = [b.file for b in eff.broll] + [g.file for g in eff.graphics]
    named += [s.file for s in eff.static_layers]
    if eff.pro is not None and eff.pro.keyword_text.enabled:
        named += [k.file for k in eff.pro.keyword_text.items]
    missing = [f for f in named if not (out / f).is_file()]
    if missing:
        raise AssetsError(f"effects-plan names files that were not made: {', '.join(missing)}")
    short = []
    for item in [*eff.broll, *eff.graphics]:
        want = _expected_frames(item.duration, fps)
        got = frames[item.file]
        if got < want - 1:  # one frame of rounding at most
            short.append(f"{item.file}: {got} frames for {item.duration} s ({want})")
    if short:
        raise AssetsError("overlay files shorter than their time on screen: " + "; ".join(short))
    return {
        "files": sorted(named),
        "checked": ["every named file exists", "webm/B-roll frame counts cover their duration",
                    "EffectsPlan contract rules (effect-free sections, B-roll ends with its sentence, "
                    "keyword text never over a card or B-roll, keep ranges consistent)"],
        "keep_ranges": len(edit.plan.keepRanges),
        "edited_duration": eff.timeline.edited_duration,
        "skipped_broll": edit.skipped,
        "skipped_cards": edit.skipped_cards,
        "cards_clear_of_card_drawing": edit.cards_clear_of_card_drawing,
        "overlays": edit.overlays,  # "on" | "off: card-drawing timing unverified" (owner decision Dec 31)
    }  # fmt: skip


def work(ctx: JobContext) -> None:
    intake = _by_name(ctx.phase_manifest(Phase.INTAKE).outputs)
    analysis = _by_name(ctx.phase_manifest(Phase.ANALYSIS).outputs)
    decided = _by_name(ctx.phase_manifest(Phase.DECISIONS).outputs)
    if "decisions.json" not in decided:
        raise AssetsError("4-decisions has no decisions.json")

    def load(f: OutputFile) -> str:
        return ctx.fetch(f).read_text(encoding="utf-8")

    probe = MediaProbe.model_validate_json(load(intake["probe.json"]))
    sections = Sections.model_validate_json(load(intake["sections.json"]))
    pauses = [(p.start, p.end) for p in Pauses.model_validate_json(load(analysis["pauses.json"])).pauses]
    words = Words.model_validate_json(load(analysis["words.json"]))
    decisions = EditDecisions.model_validate_json(load(decided["decisions.json"]))
    for name, doc in (("sections", sections), ("words", words), ("decisions", decisions)):
        if doc.sourceSha256 != probe.sourceSha256:
            raise AssetsError(f"{name}.json is for a different recording than probe.json")
    source = next(
        (i for i in ctx.phase_manifest(Phase.INTAKE).inputs if i.sha256 == probe.sourceSha256), None
    )
    if source is None:
        raise AssetsError("intake's manifest does not list the original as an input")

    plain = ctx.fetch(intake["audio_plain.wav"])
    segments = audio_segments(ctx, probe, sections, plain)
    print(
        f"audio segments: {[(x.kind.value, x.start, x.end) for x in segments.segments]}; {segments.note}",
        flush=True,
    )
    duration = probe.total_frames * probe.fps_den / probe.fps_num
    # Silence/pause removal is OFF by default (owner decision, Dec 2026): a silent stretch is often her
    # shuffling, arranging, selecting or showing cards, which the audience must see. Only confirmed
    # retakes are cut. SHREE_SILENCE_REMOVAL=on (job env) brings back the laptop's pause trim.
    trim_pauses = (
        detect_pauses(plain, noise_db=cut.TRIM_NOISE_DB, min_duration=cut.TRIM_MIN_PAUSE_S, duration=duration)
        if silence_removal()
        else []
    )
    print(f"silence removal: {'on' if trim_pauses or silence_removal() else 'off'}", flush=True)
    x16, _ = load_wav(ctx.fetch(intake["audio_normalised.wav"]))

    lib = library.prefix()
    for uri in ctx.storage.list(join(lib, library.PRESETS)):
        ctx.fetch_uri(uri, name=f"presets/{uri.rsplit('/', 1)[-1]}")
    beauty = load_preset(BEAUTY_PRESET, ctx.in_dir / "presets")
    beauty["name"] = BEAUTY_PRESET

    source_file = source.uri.rsplit("/", 1)[-1]
    # render-job delivers the original resolution: no virtual camera may upscale (profile.framing)
    pro_preset, framing_note = framing(_pro_preset(), probe.width, probe.height, delivery_h=probe.height)
    print(f"framing: {framing_note}", flush=True)
    edit = build(
        Inputs(
            video_id=probe.videoId, source_sha256=probe.sourceSha256, source_file=source_file,
            fps=probe.fps, width=probe.width, height=probe.height, duration=round(duration, 6),
            sections=sections, trim_pauses=trim_pauses, pauses=pauses, words=words, decisions=decisions,
            beauty_preset=beauty, pro_preset=pro_preset, speech_16k=x16,
            proxy_sha256=intake["proxy.mp4"].sha256 if "proxy.mp4" in intake else None,
            audio_segments=segments, cards_clear_of_card_drawing=True,
        )
    )  # fmt: skip
    del x16
    # per-run word-timing / subtitle check (Dec 30, 2026): hold rather than ship flashing subtitles
    keeps = [(k.start, k.end) for k in edit.plan.keepRanges]
    timing = timing_check(words, edit.srt, keeps, _reading_span(sections),
                          [(a.start, a.end) for a in decisions.timing_accepts])  # fmt: skip
    if not timing["passed"]:
        uri = timing_held_uri(ctx)
        ctx.storage.write_bytes(
            uri, json.dumps(timing, indent=2, ensure_ascii=False).encode(), "application/json"
        )
        held = timing["held"]
        assert isinstance(held, list)
        moments = "; ".join(f"{h['start']:.2f}-{h['end']:.2f} s {h['kind']}: {h['reason']}" for h in held)
        raise TimingHeldError(f"word-timing check held the run (report: {uri}): {moments[:1200]}")
    out = ctx.out_dir
    (out / "assets").mkdir()
    fps_frac = Fraction(probe.fps_num, probe.fps_den)
    frames: dict[str, int] = {}

    # overlays
    emblems = [u.split(f"{lib}/", 1)[-1] for u in ctx.storage.list(join(lib, library.EMBLEMS))]
    for g in edit.effects.graphics:
        emblem = None
        if g.panel is not None:
            emblem = ctx.fetch_uri(join(lib, library.emblem_name(g.panel.sign, emblems)))
        frames[g.file] = render_graphic(g, out / g.file, emblem=emblem)
    pro = edit.effects.pro
    if pro is not None and pro.keyword_text.enabled:
        for k in pro.keyword_text.items:
            render_keyword(k, pro.keyword_text.style, out / k.file)

    # static layers: contacts from the channel reference file only
    handle = library.instagram_handle(ctx.read_input(join(lib, library.CHANNEL_REFERENCE)).decode("utf-8"))
    logo = ctx.fetch_uri(join(lib, library.LOGO))
    layers = {"branding": branding_layer(handle, datetime.now(UTC).year), "logo": logo_layer(logo)}
    for s in edit.effects.static_layers:
        if s.id not in layers:
            raise AssetsError(f"no renderer for static layer {s.id!r}")
        write_png(layers[s.id], out / s.file)

    # B-roll: one prepared clip per placed moment
    for b in edit.effects.broll:
        clip = ctx.fetch_uri(join(lib, b.library_file), name=f"broll-src/{b.id}{Path(b.library_file).suffix}")
        _broll_clip(clip, out / b.file, b.duration, fps_frac)
        clip.unlink()
        frames[b.file] = count_frames(out / b.file)

    report = validate(edit, out, probe.fps, frames)
    report["framing"] = framing_note
    report["timing"] = timing
    report["silence_removal"] = "on" if silence_removal() else "off"
    report["card_drawing_status"] = decisions.card_drawing_status
    report["card_drawing_review"] = decisions.card_drawing_review
    (out / "plan.json").write_text(edit.plan.model_dump_json(indent=2), encoding="utf-8")
    (out / "effects-plan.json").write_text(
        edit.effects.model_dump_json(indent=2, exclude_none=True), encoding="utf-8"
    )
    (out / "audio_segments.json").write_text(segments.model_dump_json(indent=2), encoding="utf-8")
    (out / "EDL.csv").write_text(write_edl_csv(edit.edl), encoding="utf-8", newline="")
    (out / "subtitles.srt").write_text(edit.srt, encoding="utf-8")
    (out / "validation.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    EffectsPlan.model_validate_json((out / "effects-plan.json").read_text(encoding="utf-8"))  # round-trips
    eff = edit.effects
    skipped = edit.skipped or "none"
    if edit.overlays != "on":
        print(f"assets: {edit.overlays}: no B-roll, no info cards", flush=True)
    print(f"assets: {len(eff.graphics)} overlays, {len(eff.broll)} B-roll, "
          f"{len(edit.plan.keepRanges)} keep ranges; skipped: {skipped}", flush=True)  # fmt: skip
