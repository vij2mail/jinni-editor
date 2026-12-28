# ruff: noqa: E501  (effects-plan dict literals and fixtures read best on one line)
"""Assemble the edit: plan.json, effects-plan (v3 fields + the pro block), EDL and subtitles.

Inputs are the analysis contracts (sections, pauses, words), the LLM nodes' decisions and the
presets; every timing rule is applied here, in code, and the contracts' validators re-check the
channel rules (B-roll ends with its sentence, nothing on effect-free sections, keyword text never
over a card or B-roll, edit times consistent with the cut).
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from shree_contracts import AudioSegments, EditDecisions, Edl, EffectsPlan, Plan, Sections, Words
from shree_contracts.analysis import SectionKind
from shree_contracts.edl import EdlRow
from shree_contracts.effects_plan import CardText, KeywordStyle

from shree_media.plan import cut, place
from shree_media.plan.director import direct
from shree_media.plan.sentences import SENTENCE_PAUSE_S
from shree_media.plan.subtitles import build_srt
from shree_media.plan.timing import Span, edited_duration, snap, to_edit

KeywordSize = Callable[[str, str, KeywordStyle], tuple[int, int]]


def _keyword_size(word: str, pre: str, style: KeywordStyle) -> tuple[int, int]:
    from shree_media.graphics.keyword import keyword_image  # the graphics package (M1-07)

    return keyword_image(word, style, pre).size


@dataclass
class Inputs:
    video_id: str
    source_sha256: str
    source_file: str
    fps: float
    width: int
    height: int
    duration: float
    sections: Sections
    trim_pauses: Sequence[Span]  # silencedetect -38 dB, >= 0.9 s
    pauses: Sequence[Span]  # silencedetect -35 dB, >= 0.18 s
    words: Words
    decisions: EditDecisions
    beauty_preset: dict[str, Any]
    pro_preset: dict[str, Any]
    speech_16k: np.ndarray
    proxy_sha256: str | None = None
    anchor: dict[str, Any] | None = None
    asset_prefix: str = "v"
    # the reading's audio segments (assets-job, M2-13): set -> pro.audio.source for HQ_1080's source audio
    audio_segments: AudioSegments | None = None


@dataclass
class Edit:
    plan: Plan
    effects: EffectsPlan
    edl: Edl
    srt: str
    skipped: list[str] = field(default_factory=list)


def _sec(s: Sections, kind: SectionKind) -> Span:
    a, b = s.seconds(kind)
    return round(a, 4), round(b, 4)


def build(
    inp: Inputs,
    *,
    card_size: place.SizeOf = place._card_size,
    keyword_size: KeywordSize = _keyword_size,
) -> Edit:
    fps, dec = inp.fps, inp.decisions
    intro, welcome, disclaimer = (
        _sec(inp.sections, k) for k in (SectionKind.INTRO, SectionKind.WELCOME, SectionKind.DISCLAIMER)
    )
    r0, end_card = _sec(inp.sections, SectionKind.READING)[0], _sec(inp.sections, SectionKind.END_CARD)[0]
    duration = round(inp.duration, 6)
    drawing = [(d.start, d.end) for d in dec.card_drawing]
    protected = [(0.0, r0), (end_card, duration), *drawing]

    cuts = cut.removals(inp.trim_pauses, protected, [(r.start, r.end) for r in dec.retakes])
    keeps = cut.keep_ranges(duration, fps, cuts)

    breaks = [(a, b) for a, b in inp.pauses if b - a >= SENTENCE_PAUSE_S]
    broll, skipped = place.place_broll(
        dec.broll,
        breaks,
        inp.words.words,
        keeps,
        fps,
        file_of=lambda n, d: f"assets/broll_{n:02d}.mp4",
        avoid=[(c.start, c.end) for c in dec.card_drawing],
    )
    graphics = place.place_cards(dec.cards, keeps, fps, inp.asset_prefix, card_size)
    if dec.sign_panel:
        graphics.append(place.place_panel(dec.sign_panel, keeps, fps, inp.asset_prefix))
    if dec.subscribe_at is not None:
        graphics.append(place.place_subscribe(dec.subscribe_at, keeps, fps))
    graphics.sort(key=lambda g: g.source_start)

    beauty_end = round(end_card - 1 / fps, 4)
    edit_keeps, done = [], 0.0
    for a, b in keeps:
        edit_keeps.append(
            {"start": a, "end": b, "edit_start": round(done, 3), "edit_end": round(done + b - a, 3)}
        )
        done += b - a
    cfg = inp.beauty_preset
    base: dict[str, Any] = {
        "videoId": inp.video_id, "sourceFile": inp.source_file, "sourceSha256": inp.source_sha256,
        "proxySha256": inp.proxy_sha256, "fps": round(fps), "width": inp.width, "height": inp.height,
        "coordinates": "x/y in pixels of the original frame; times in seconds (source_* on the original, edit_* on the cut)",
        "timeline": {"source_duration": duration, "edited_duration": edited_duration(keeps),
                     "rule": "edit_t = sum(kept durations before range) + (source_t - range.start)"},
        "keepRanges": edit_keeps,
        "effects_free_sections": [
            {"start": intro[0], "end": intro[1], "label": "intro video"},
            {"start": welcome[0], "end": welcome[1], "label": "welcome card"},
            {"start": disclaimer[0], "end": disclaimer[1], "label": "bilingual DISCLAIMER card"},
            {"start": end_card, "end": duration, "label": "THANK YOU end card (incl. dissolve)"},
        ],
        "protected_sections": [
            {"start": 0, "end": r0, "label": "intro + welcome + DISCLAIMER (never cut)"},
            {"start": end_card, "end": duration, "label": "THANK YOU end card (never cut)"},
            *[{"start": a, "end": b, "label": "card drawing pauses"} for a, b in drawing],
        ],
        "beauty": {
            "enabled": True, "preset": cfg.get("name", "Shimmer"), "engine": "shree_media.beauty",
            "preset_file": f"presets/{cfg.get('name', 'Shimmer')}.json", "ranges": [[r0, beauty_end]], "overrides": [],
            "parameters": {k: v for k, v in cfg.items() if k not in ("name", "description", "extends", "cinematic", "soft_light")},
            "order": "beauty -> B-roll -> cards/panel -> static branding",
        },
        "broll": [b.model_dump() for b in broll],
        "graphics": [g.model_dump(exclude_none=True) for g in graphics],
        "static_layers": [
            {"id": "branding", "file": "assets/static_branding.png", "content": "Instagram pill top-left, (c) TAROT WITH SHREE 111 bottom-right",
             "enable": f"between(t,{r0},{beauty_end})", "ranges": [[r0, beauty_end]]},
            {"id": "logo", "file": "assets/logo.png", "content": "Shree lotus logo top-right ~72% opacity",
             "enable": f"between(t,{r0},{beauty_end})", "ranges": [[r0, beauty_end]]},
        ],
        "transitions": {"cuts": "hard cuts at shortened pauses (0.3 s natural pause kept each side)",
                        "broll": "0.5 s alpha fade in/out", "cards": "animated in/out (baked)",
                        "intro_disclaimer_endcard": "kept exactly as recorded"},
        "audio": {"source": "original audio, trimmed with the same keepRanges", "music": "none added (recording has its own)"},
        "render": {"video": "libx264 preset slow crf 16, yuv420p, original frame rate and resolution", "audio": "AAC 256k 48 kHz"},
        "notes": f"shree_media plan builder. Reading: {dec.reading}." + (f" Skipped B-roll: {'; '.join(skipped)}." if skipped else ""),
    }  # fmt: skip

    # the pro block (cameras, push-ins, keyword text, chapters, dissolves, grade, voice chain)
    words = [{"t": w.text, "s": w.start, "e": w.end} for w in inp.words.words]
    pro, rows = direct(
        base, inp.pro_preset, list(inp.pauses), words, inp.speech_16k, 16_000, anchor=inp.anchor
    )
    style = KeywordStyle(**pro["keyword_text"]["style"])
    for k in pro["keyword_text"]["items"]:
        k["width"], k["height"] = keyword_size(k["word"], k["pre"], style)
        k["file"] = f"assets/{k['id']}.png"
    if inp.audio_segments is not None:
        seg = inp.audio_segments
        pro["audio"]["source"] = {
            "segments": [x.model_dump(mode="json") for x in seg.segments],
            "opening": seg.opening.model_dump(mode="json") if seg.opening else None,
            "rides": [r.model_dump(mode="json") for r in inp.decisions.audio_rides],
            "accepts": [r.model_dump(mode="json") for r in inp.decisions.audio_accepts],
        }
    base["pro"] = pro
    effects = EffectsPlan.model_validate(base)

    plan = Plan(
        videoId=inp.video_id, sourceSha256=inp.source_sha256,
        keepRanges=[{"start": a, "end": b} for a, b in keeps],
        notes=(f"Pause trim: silencedetect {cut.TRIM_NOISE_DB:g} dB, pauses >= {cut.TRIM_MIN_PAUSE_S} s shortened "
               f"leaving {cut.KEEP_EACH_SIDE_S} s each side. Protected: opening 0-{r0} s, THANK YOU {end_card}-{duration} s, "
               f"card drawing {', '.join(f'{a}-{b}' for a, b in drawing) or 'none'}. Retakes removed: "
               f"{', '.join(f'{r.start}-{r.end} ({r.reason})' for r in dec.retakes) or 'none'}."),
    )  # fmt: skip
    edl = Edl(rows=[_edl_row(r) for r in rows])
    srt = build_srt(inp.words, keeps, (r0, end_card))
    return Edit(plan=plan, effects=effects, edl=edl, srt=srt, skipped=skipped)


def _edl_row(r: list[Any]) -> EdlRow:
    zoom = str(r[5])
    a, _, b = zoom.partition("->")
    return EdlRow(
        edit_start=r[0], edit_end=r[1], source_start=r[2], source_end=r[3], camera=r[4],
        zoom_from=float(a), zoom_to=float(b or a), zoom_effect=r[6], text_overlay=r[7], graphics=r[8],
        transition=r[9], audio=r[10], reason=r[11],
    )  # fmt: skip


__all__ = ["CardText", "Edit", "Inputs", "build", "snap", "to_edit"]
