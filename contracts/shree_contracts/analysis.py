"""Analysis files written by analyze-job under gs://<work>/<video>/2-analysis/.

These are new (the laptop kept them in memory); they carry the audio-anchored timeline
that replaced the drifting transcribe.so timestamps:

* ``asr.json``       the raw ASR words exactly as the provider returned them (times may drift)
* ``whisper.json``   unprompted faster-whisper medium words (same model; times are the anchor)
* ``pauses.json``    silencedetect pauses (-35 dB, >= 0.18 s)
* ``words.json``     every word on the audio-anchored timeline
* ``sentences.json`` sentences built from the words (B-roll and cards time against these)
* ``sections.json``  frame-exact intro / welcome / disclaimer / reading / end-card bounds

intake-job writes ``probe.json`` (``MediaProbe``), the facts later phases need about the original.

All times are seconds on the ORIGINAL recording.
"""

from enum import StrEnum
from itertools import pairwise
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from shree_contracts.plan import Sha256, VideoId

Seconds = Annotated[float, Field(ge=0)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Header(_Model):
    schemaVersion: int = Field(default=1, ge=1, le=1)  # noqa: N815
    videoId: VideoId  # noqa: N815
    sourceSha256: Sha256  # noqa: N815


class _Span(_Model):
    start: Seconds
    end: Seconds

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.end <= self.start:
            raise ValueError(f"end ({self.end}) must be after start ({self.start})")
        return self


def _check_sorted(spans: list[_Span], what: str, allow_touch: bool = True) -> None:
    for a, b in pairwise(spans):
        if b.start < a.end if allow_touch else b.start <= a.end:
            raise ValueError(f"{what} overlap or are out of order at {a.end} / {b.start}")


# --------------------------------------------------------------------------- pauses


class Pause(_Span):
    pass


class Pauses(_Header):
    noise_db: float = -35.0
    min_duration: float = Field(default=0.18, gt=0)
    pauses: list[Pause]

    @model_validator(mode="after")
    def _sorted(self) -> Self:
        _check_sorted(list(self.pauses), "pauses", allow_touch=False)
        return self


# --------------------------------------------------------------------------- raw ASR


class AsrWord(_Model):
    """A word as the ASR returned it. Times are NOT trusted (transcribe.so drifts up to ~25 s)."""

    text: str = Field(min_length=1)
    start: Seconds
    end: Seconds
    speaker: str | None = None
    punctuation: str | None = None
    probability: float | None = Field(default=None, ge=0, le=1)


class AsrTranscript(_Header):
    provider: str = Field(description="e.g. 'transcribe.so'")
    provider_id: str = Field(description="the provider's transcription id")
    language: str
    reused: bool = Field(description="True if an existing transcript was reused instead of paying again")
    charged_usd: float | None = Field(default=None, ge=0, description="what this run paid; 0 when reused")
    words: list[AsrWord] = Field(min_length=1)


# --------------------------------------------------------------------------- words


class WordSource(StrEnum):
    WHISPER = "whisper"  # time taken from an unprompted Whisper word that matched
    ANCHOR = "anchor"  # forced anchor (e.g. a pause edge)
    REDISTRIBUTED = "redistributed"  # transcript word placed between matches, pause-aware


class Word(_Span):
    text: str = Field(min_length=1)
    source: WordSource
    confidence: float | None = Field(default=None, ge=0, le=1)


class Words(_Header):
    asr: str = Field(description="where the text came from, e.g. 'transcribe.so:104907'")
    aligner: str = Field(description="how times were set, e.g. 'whisper-medium unprompted + DP'")
    language: str = "hi"
    words: list[Word] = Field(min_length=1)

    @model_validator(mode="after")
    def _monotonic(self) -> Self:
        _check_sorted(list(self.words), "words")
        return self


# --------------------------------------------------------------------------- sentences


class Sentence(_Span):
    text: str = Field(min_length=1)
    first_word: int = Field(ge=0)
    last_word: int = Field(ge=0)


class Sentences(_Header):
    sentences: list[Sentence]

    @model_validator(mode="after")
    def _sorted(self) -> Self:
        _check_sorted(list(self.sentences), "sentences")
        return self


# --------------------------------------------------------------------------- sections


class SectionKind(StrEnum):
    INTRO = "intro"
    WELCOME = "welcome"
    DISCLAIMER = "disclaimer"
    READING = "reading"
    END_CARD = "end_card"


class FrameSection(_Model):
    kind: SectionKind
    start_frame: int = Field(ge=0)
    end_frame: int = Field(gt=0, description="exclusive")


class Sections(_Header):
    fps: float = Field(gt=0)
    total_frames: int = Field(gt=0)
    sections: list[FrameSection]

    @model_validator(mode="after")
    def _cover_in_order(self) -> Self:
        kinds = [s.kind for s in self.sections]
        if kinds != list(SectionKind):
            raise ValueError(f"sections must be {[k.value for k in SectionKind]} in order, got {kinds}")
        pos = 0
        for s in self.sections:
            if s.start_frame != pos or s.end_frame <= s.start_frame:
                raise ValueError(f"section {s.kind} must start at frame {pos} and be non-empty")
            pos = s.end_frame
        if pos != self.total_frames:
            raise ValueError(f"sections end at frame {pos}, recording has {self.total_frames}")
        return self

    def seconds(self, kind: SectionKind) -> tuple[float, float]:
        s = next(x for x in self.sections if x.kind == kind)
        return s.start_frame / self.fps, s.end_frame / self.fps


class AudioSegmentKind(StrEnum):
    OPENING = "opening"  # the pre-produced opening the recordings share (found by a pinned reference)
    NARRATION = "narration"  # her reading


class AudioSegment(_Span):
    kind: AudioSegmentKind


class OpeningMatch(_Model):
    reference: str = Field(min_length=1, description="id in shree_media/data/openings.json")
    correlation: float = Field(ge=0, le=1)


class AudioSegments(_Header):
    """``5-assets/audio_segments.json`` (assets-job): the reading split into the segments that each get
    their own static gain (Dec 2026: the shared pre-produced opening is ~7 dB louder than her narration).
    Seconds on the original's clock; together the segments cover the reading of ``sections.json`` exactly."""

    reading: tuple[Seconds, Seconds]
    segments: list[AudioSegment] = Field(min_length=1)
    opening: OpeningMatch | None = Field(default=None, description="null: no pinned reference matched")
    note: str = ""

    @model_validator(mode="after")
    def _cover_reading(self) -> Self:
        r0, r1 = self.reading
        if r1 <= r0:
            raise ValueError(f"reading end ({r1}) must be after its start ({r0})")
        pos = r0
        for seg in self.segments:
            if abs(seg.start - pos) > 1e-6:
                raise ValueError(f"segments leave a gap: {seg.kind} starts at {seg.start}, expected {pos}")
            pos = seg.end
        if abs(pos - r1) > 1e-6:
            raise ValueError(f"segments end at {pos}, the reading at {r1}")
        if (self.opening is None) != all(s.kind == AudioSegmentKind.NARRATION for s in self.segments):
            raise ValueError("an opening segment needs its reference match, and a match its segment")
        return self


class MediaProbe(_Header):
    """``1-intake/probe.json``: the ORIGINAL recording as ffprobe sees it (frames counted exactly)."""

    width: int = Field(gt=0)
    height: int = Field(gt=0)
    fps_num: int = Field(gt=0)
    fps_den: int = Field(gt=0)
    total_frames: int = Field(gt=0, description="packets of the video stream, counted")
    duration: Seconds
    audio_offset: float = Field(description="seconds the audio starts after the video (negative: before)")
    sample_rate: int | None = Field(default=None, gt=0)
    channels: int | None = Field(default=None, gt=0)
    pix_fmt: str | None = None
    color_transfer: str | None = None
    color_primaries: str | None = None
    color_space: str | None = None
    color_range: str | None = None
    rotation: int = 0

    @property
    def fps(self) -> float:
        return self.fps_num / self.fps_den
