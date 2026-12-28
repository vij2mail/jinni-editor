"""effects-plan.json: everything drawn on top of the cut (schema version 1).

Modelled on the approved v3 packages (Gemini, Cancer) and the Gemini "pro" package.
Times are seconds; ``source_*`` is on the original recording, ``edit_*`` on the cut. The
validators enforce the channel's editing rules, so a plan that breaks one is rejected
before anything is rendered.
"""

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from shree_contracts.analysis import AudioSegment, OpeningMatch
from shree_contracts.decisions import AudioAccept, AudioRide
from shree_contracts.plan import KeepRange, Sha256, VideoId

Seconds = Annotated[float, Field(ge=0)]
Strength = Annotated[int, Field(ge=0, le=100)]
HexColor = Annotated[str, Field(pattern=r"^#[0-9A-Fa-f]{6}$")]
Span = tuple[float, float]

#: allowed difference between a stored edit time and one computed from keepRanges
EDIT_TIME_TOLERANCE = 0.002


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------- timeline


class Timeline(_Model):
    source_duration: Seconds
    edited_duration: Seconds
    rule: str = ""


class EditKeepRange(KeepRange):
    """A keep range plus where it lands on the cut."""

    edit_start: Seconds
    edit_end: Seconds


class Section(_Model):
    start: Seconds
    end: Seconds
    label: str


# --------------------------------------------------------------------------- beauty


class BeautyControl(_Model):
    enabled: bool
    strength: Strength | None = None
    color: HexColor | None = None
    color_name: str | None = None


class ColorGradeControl(_Model):
    enabled: bool
    strength: Strength
    warmth: Strength
    pink: Strength


class Tracking(_Model):
    smoothing: Strength
    hold_frames: int = Field(ge=0)
    min_confidence: float = Field(ge=0, le=1)
    gpu: bool = False


class BeautyParameters(_Model):
    skin_smoothing: BeautyControl
    texture_preservation: BeautyControl
    face_brightness: BeautyControl
    skin_tone: BeautyControl
    glow: BeautyControl
    lipstick: BeautyControl
    lip_gloss: BeautyControl
    blush: BeautyControl
    eyes: BeautyControl
    eyebrows: BeautyControl
    eyeshadow: BeautyControl
    eyeliner: BeautyControl
    highlights: BeautyControl
    shimmer: BeautyControl
    facial_reshaping: BeautyControl
    color_grade: ColorGradeControl
    tracking: Tracking


class Beauty(_Model):
    enabled: bool
    preset: str
    engine: str
    preset_file: str
    ranges: list[Span]
    overrides: list[dict[str, object]] = []
    parameters: BeautyParameters
    order: str = ""


# --------------------------------------------------------------------------- overlays


class _Timed(_Model):
    source_start: Seconds
    source_end: Seconds
    edit_start: Seconds
    edit_end: Seconds
    duration: float = Field(gt=0)

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.source_end <= self.source_start:
            raise ValueError(f"source_end must be after source_start ({self.source_start})")
        return self


class BRoll(_Timed):
    id: str
    file: str
    library_file: str
    emotion: str
    moment: str
    phrase: str
    audio: Literal["muted"]
    full_frame: bool
    x: int
    y: int
    fade: float = Field(ge=0)
    sentence_start: Seconds
    sentence_end: Seconds
    timing_rule: str = ""
    transition: str = ""

    @model_validator(mode="after")
    def _ends_with_sentence(self) -> Self:
        # Narration-synchronized: the fade-out completes at or before the sentence end.
        if self.source_end > self.sentence_end + EDIT_TIME_TOLERANCE:
            raise ValueError(
                f"{self.id}: B-roll ends at {self.source_end} after its sentence ends ({self.sentence_end})"
            )
        return self


class GraphicType(StrEnum):
    INFO_CARD = "info_card"
    SUN_SIGN_PANEL = "sun_sign_panel"
    SUBSCRIBE_BUTTON = "subscribe_button"


class CardText(_Model):
    title: str
    lines: list[str]


class PanelText(_Model):
    """Sun-sign panel content, e.g. 'MITHUN • GEMINI', '2027 • Yearly Reading', sign 'gemini'."""

    title: str
    subtitle: str = ""
    sign: str = Field(description="zodiac sign (English, lower case): picks the emblem in shree-library")


class Graphic(_Timed):
    id: str
    type: GraphicType
    file: str
    x: int
    y: int
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    animation: str = ""
    text: CardText | None = None
    panel: PanelText | None = None


class StaticLayer(_Model):
    id: str
    file: str
    content: str
    enable: str
    ranges: list[Span]


# --------------------------------------------------------------------------- pro preset


class ProAnalysis(_Model):
    phrases: int = Field(ge=0)
    pauses_used: int = Field(ge=0)
    method: str


class EyeAnchor(_Model):
    """Median eye point of the reading; samples = 0 means no face scan (frame-centre default)."""

    x: float
    y: float
    chin_y: float | None = None
    forehead_y: float | None = None
    samples: int = Field(ge=0)
    note: str = ""


class Camera(StrEnum):
    A = "A"
    B = "B"
    C = "C"


class Shot(_Model):
    start: Seconds
    end: Seconds
    camera: Camera
    zoom_from: float = Field(ge=1)
    zoom_to: float = Field(ge=1)
    ease: Literal["none", "inOutSine"]
    effect: str
    reason: str
    speech: str = ""


class VirtualCamera(_Model):
    enabled: bool
    anchor: EyeAnchor
    scales: dict[Camera, float]
    range: Span
    shots: list[Shot]
    share: dict[Camera, float] = {}
    how: str = ""

    @model_validator(mode="after")
    def _shots_contiguous(self) -> Self:
        for a, b in zip(self.shots, self.shots[1:], strict=False):
            if abs(b.start - a.end) > EDIT_TIME_TOLERANCE:
                raise ValueError(f"camera shots must be contiguous: gap/overlap at {a.end} / {b.start}")
        return self


class KeywordItem(_Model):
    id: str
    type: Literal["keyword_text"]
    pre: str = ""
    word: str
    spoken: str
    source_start: Seconds
    source_end: Seconds
    x: int
    y: int
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    file: str


class KeywordStyle(_Model):
    font: str
    size: int = Field(gt=0)
    primary: HexColor
    highlight: HexColor
    secondary: HexColor
    shadow: bool
    plate: HexColor
    plate_opacity: float = Field(ge=0, le=1)


class KeywordAnimation(_Model):
    fade_in_s: float = Field(ge=0)
    slide_px: int
    fade_out_s: float = Field(ge=0)


class KeywordText(_Model):
    enabled: bool
    items: list[KeywordItem]
    style: KeywordStyle
    animation: KeywordAnimation


class Chapter(_Model):
    title: str
    source_start: Seconds
    edit_start: Seconds
    shown_as: str = ""


class ChapterStyle(_Model):
    font: str
    size: int = Field(gt=0)
    primary: HexColor
    highlight: HexColor


class Chapters(_Model):
    enabled: bool
    style: ChapterStyle | None = None
    items: list[Chapter]


class Dissolve(_Model):
    edit_t: Seconds
    out_source: Seconds
    in_source: Seconds
    duration: float = Field(gt=0, le=1)
    why: str = ""


class ProTransitions(_Model):
    enabled: bool
    camera_switch: str
    dissolves: list[Dissolve]
    audio_micro_crossfade_ms: int = Field(ge=0)


class WhiteBalance(_Model):
    auto: bool
    strength: float = Field(ge=0, le=1)
    max_shift: float = Field(ge=0)
    reference: str = ""


class Exposure(_Model):
    auto: bool
    target_mean: float = Field(ge=0, le=1)
    max_gamma_change: float = Field(ge=0)
    deadband: float = Field(ge=0)


class Sharpen(_Model):
    amount: float = Field(ge=0)


class GradeParams(_Model):
    enabled: bool
    white_balance: WhiteBalance
    exposure: Exposure
    contrast: float = Field(gt=0)
    saturation: float = Field(gt=0)
    highlight_rolloff: bool
    sharpen: Sharpen
    never_on: list[str] = []


class Grade(_Model):
    enabled: bool
    params: GradeParams
    range: Span


class EqBand(_Model):
    f: float = Field(gt=0)
    width: float = Field(gt=0)
    gain: float


class Compressor(_Model):
    threshold_db: float
    ratio: float = Field(ge=1)
    attack_ms: float = Field(ge=0)
    release_ms: float = Field(ge=0)
    makeup_db: float = 0


class Loudness(_Model):
    I: float  # noqa: E741 - ffmpeg loudnorm names
    TP: float
    LRA: float


class Music(_Model):
    enabled: bool
    comment: str = ""


class VoiceParams(_Model):
    enabled: bool
    highpass_hz: float = Field(gt=0)
    noise_reduction_db: float = Field(ge=0)
    eq: list[EqBand]
    compressor: Compressor
    loudness: Loudness
    limiter: float = Field(gt=0, le=1)
    music: Music


class SourceAudio(_Model):
    """Source-faithful audio for ``HQ_1080`` (M2-13, Dec 2026): the reading's segments (the shared opening,
    her narration) each get one static gain to ``target_lufs``; no EQ, noise reduction or compressor; peaks
    to ``max_true_peak_dbtp``; owner-approved gain rides from the decisions. Original-clock seconds."""

    segments: list[AudioSegment] = Field(min_length=1)
    opening: OpeningMatch | None = None
    rides: list[AudioRide] = []
    accepts: list[AudioAccept] = []
    target_lufs: float = Field(default=-16.0, le=-10, ge=-30)
    max_true_peak_dbtp: float = Field(default=-1.5, le=0)


class VoiceChain(_Model):
    enabled: bool
    params: VoiceParams
    source: SourceAudio | None = None  # HQ_1080 renders use it; LAPTOP (golden) keeps the voice chain


class Pro(_Model):
    preset: str
    preset_version: int = Field(ge=1)
    analysis: ProAnalysis
    camera: VirtualCamera
    keyword_text: KeywordText
    chapters: Chapters
    transitions: ProTransitions
    grade: Grade
    audio: VoiceChain


# --------------------------------------------------------------------------- the plan


class EffectsPlan(_Model):
    """effects-plan.json (v3 layout, with the optional ``pro`` block)."""

    schemaVersion: int = Field(default=1, ge=1, le=1)  # noqa: N815
    videoId: VideoId  # noqa: N815
    sourceFile: str  # noqa: N815
    sourceSha256: Sha256  # noqa: N815
    proxySha256: Sha256 | None = None  # noqa: N815
    fps: int = Field(gt=0)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    coordinates: str = ""
    timeline: Timeline
    keepRanges: list[EditKeepRange] = Field(min_length=1)  # noqa: N815
    effects_free_sections: list[Section]
    protected_sections: list[Section]
    beauty: Beauty
    broll: list[BRoll]
    graphics: list[Graphic]
    static_layers: list[StaticLayer]
    transitions: dict[str, str]
    audio: dict[str, str]
    render: dict[str, str]
    notes: str = ""
    pro: Pro | None = None

    # -- helpers ----------------------------------------------------------------

    def to_edit(self, source_t: float) -> float | None:
        """Map a time on the original recording to the cut; None if it was cut out."""
        done = 0.0
        for k in self.keepRanges:
            if k.start <= source_t <= k.end:
                return done + (source_t - k.start)
            done += k.end - k.start
        return None

    def _overlays(self) -> list[tuple[str, float, float]]:
        out = [(b.id, b.source_start, b.source_end) for b in self.broll]
        out += [(g.id, g.source_start, g.source_end) for g in self.graphics]
        return out

    def _placed(self) -> list[tuple[str, float, float]]:
        """(id, source_start, edit_start) of every overlay placed on the cut."""
        out = [(b.id, b.source_start, b.edit_start) for b in self.broll]
        out += [(g.id, g.source_start, g.edit_start) for g in self.graphics]
        return out

    # -- rules --------------------------------------------------------------------

    @model_validator(mode="after")
    def _keep_ranges_consistent(self) -> Self:
        done = 0.0
        prev_end = -1.0
        for k in self.keepRanges:
            if k.start < prev_end:
                raise ValueError(f"keep ranges overlap or are out of order at {prev_end} / {k.start}")
            if abs(k.edit_start - done) > EDIT_TIME_TOLERANCE:
                raise ValueError(f"keep range {k.start}: edit_start {k.edit_start} should be {done:.3f}")
            done += k.end - k.start
            prev_end = k.end
        if abs(self.timeline.edited_duration - done) > EDIT_TIME_TOLERANCE:
            raise ValueError(f"timeline.edited_duration should be {done:.3f}")
        return self

    @model_validator(mode="after")
    def _overlays_on_the_cut(self) -> Self:
        # An overlay is placed at edit_start and runs for its duration, so its end may fall
        # inside a removed part; its start must be on the cut, at the right edit time.
        for oid, src, edit in self._placed():
            want = self.to_edit(src)
            if want is None:
                raise ValueError(f"{oid}: start {src} falls in a removed part of the recording")
            if abs(want - edit) > EDIT_TIME_TOLERANCE:
                raise ValueError(f"{oid}: edit_start {edit} should be {want:.3f}")
        return self

    @model_validator(mode="after")
    def _effect_free_sections_clean(self) -> Self:
        # Intro, welcome, DISCLAIMER and end card: no beauty, grade or overlay.
        def hits(s: float, e: float) -> Section | None:
            for sec in self.effects_free_sections:
                if s < sec.end and e > sec.start:
                    return sec
            return None

        spans = [(oid, s, e) for oid, s, e in self._overlays()]
        spans += [("beauty", a, b) for a, b in self.beauty.ranges]
        spans += [(f"static:{layer.id}", a, b) for layer in self.static_layers for a, b in layer.ranges]
        if self.pro is not None:
            spans.append(("grade", *self.pro.grade.range))
            spans.append(("camera", *self.pro.camera.range))
            spans += [(k.id, k.source_start, k.source_end) for k in self.pro.keyword_text.items]
        for oid, s, e in spans:
            sec = hits(s, e)
            if sec is not None:
                raise ValueError(f"{oid} ({s}-{e}) overlaps the effect-free section '{sec.label}'")
        return self

    @model_validator(mode="after")
    def _keywords_alone(self) -> Self:
        # Keyword text never shows while a card or B-roll is on screen.
        if self.pro is None:
            return self
        busy = [(b.id, b.source_start, b.source_end) for b in self.broll]
        busy += [
            (g.id, g.source_start, g.source_end) for g in self.graphics if g.type == GraphicType.INFO_CARD
        ]
        for k in self.pro.keyword_text.items:
            for oid, s, e in busy:
                if k.source_start < e and k.source_end > s:
                    raise ValueError(f"keyword {k.id} overlaps {oid}")
        return self
