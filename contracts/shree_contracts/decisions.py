"""decisions.json: the judgement calls the LLM nodes make (M3), handed to the plan builder.

All times are seconds on the ORIGINAL recording (the nodes pick words/sentences; code converts
them to times). The builder does every timing rule itself (snapping, sentence-synced B-roll,
pause trimming), so a node never sets a cut or a fade directly.
"""

import itertools
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from shree_contracts.plan import Sha256, VideoId

Seconds = Annotated[float, Field(ge=0)]

#: a card-drawing span lasts 1.0-240 s (reviewed spans run from 1.7 s, a card pulled, to 40 s, a spread);
#: the same bounds as the retakes node's validation (``shree_orchestrator.nodes.retakes.CARD_MIN_S/MAX_S``)
CARD_DRAWING_MIN_S, CARD_DRAWING_MAX_S = 1.0, 240.0

#: whether a person confirmed the card-drawing timing (owner decision Dec 31, 2026: automatic detection is
#: parked; B-roll and info cards only go where the card-drawing timing is confirmed)
CardDrawingStatus = Literal["confirmed", "unverified"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TimeSpan(_Model):
    start: Seconds
    end: Seconds
    reason: str = ""

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.end <= self.start:
            raise ValueError(f"end ({self.end}) must be after start ({self.start})")
        return self


class CardDecision(_Model):
    """An info card: shown from the start of the phrase that opens the topic."""

    start: Seconds
    title: str = Field(min_length=1)
    lines: list[str] = Field(min_length=1, max_length=3)
    duration: float | None = Field(
        default=None,
        ge=6,
        le=12,
        description="seconds on screen while she talks about it; default 10 s (3 lines) / 9 s",
    )


class BrollDecision(_Model):
    """A B-roll moment: starts with the phrase; the builder ends it where the sentence ends.

    ``sentence_end`` is the model's reading of where the narration it illustrates stops (end of
    the sentence's last word); the builder moves it to the pause that follows, or skips the clip
    when there is no clear boundary there.
    """

    phrase_start: Seconds
    sentence_end: Seconds
    phrase: str = ""
    emotion: str
    moment: str
    clip: str = Field(description="library path of the chosen clip")
    clip_duration: float = Field(gt=0)

    @model_validator(mode="after")
    def _order(self) -> Self:
        if self.sentence_end <= self.phrase_start:
            raise ValueError("sentence_end must be after phrase_start")
        return self


class PanelDecision(_Model):
    start: Seconds
    title: str
    subtitle: str = ""
    sign: str


class AudioRide(TimeSpan):
    """An owner-approved gain ride (Dec 2026, Scorpio's emphasised 'obstacle'): this span of the narration
    lowered by ``gain_db`` with 40 ms fades. Never set by a node or by QC: QC only suggests one and holds the
    render until a person adds it here."""

    gain_db: float = Field(ge=-12, lt=0)
    approved_by: str = Field(min_length=1, description="who listened and approved it")

    @model_validator(mode="after")
    def _short(self) -> Self:
        if self.end - self.start > 5.0:
            raise ValueError(f"a gain ride lasts at most 5 s, got {self.end - self.start:.2f} s")
        return self


class AudioAccept(TimeSpan):
    """An owner-approved peak moment (M2-13): QC held the render because the limiter reshaped this short span
    beyond the distortion limit; a person listened and accepted it as delivered. Only this span leaves the
    distortion residual (the rest of its window must still pass); it is listed in the QC report."""

    approved_by: str = Field(min_length=1, description="who listened and accepted it")
    note: str = ""

    @model_validator(mode="after")
    def _short(self) -> Self:
        if self.end - self.start > 2.0:
            raise ValueError(f"an accepted peak moment lasts at most 2 s, got {self.end - self.start:.2f} s")
        return self


class TimingAccept(TimeSpan):
    """An owner-approved word-timing moment: the per-run subtitle check (``shree_media.timing_qc``) held
    the run because words there were squeezed or a subtitle read too fast; a person checked it and
    accepted it as delivered (or found the transcript, not the timing, wrong). Findings inside the span
    are reported as accepted instead of holding the run."""

    approved_by: str = Field(min_length=1, description="who checked and accepted it")
    note: str = ""


class EditDecisions(_Model):
    schemaVersion: int = Field(default=1, ge=1, le=1)  # noqa: N815
    videoId: VideoId  # noqa: N815
    sourceSha256: Sha256  # noqa: N815
    retakes: list[TimeSpan] = []  # removed; the last take stays
    card_drawing: list[TimeSpan] = []  # natural pauses kept in full, camera stays wide
    card_drawing_status: CardDrawingStatus = Field(
        default="confirmed",
        exclude_if=lambda v: v == "confirmed",  # legacy files serialise byte for byte as before
        description="'confirmed': a person checked the card_drawing spans against the video (the "
        "reviewed decisions files, or a CardDrawingReview from review-ui); 'unverified': they are not "
        "checked (e.g. model suggestions): the plan builder then places NO B-roll and NO info cards",
    )
    card_drawing_review: str | None = Field(
        default=None,
        exclude_if=lambda v: v is None,
        description="the CardDrawingReview (card_drawing_reviews/{review_id}) that supplied card_drawing",
    )
    cards: list[CardDecision] = []
    broll: list[BrollDecision] = []
    sign_panel: PanelDecision | None = None
    subscribe_at: Seconds | None = None
    reading: str = Field(default="", description="e.g. 'Mithun (Gemini) 2027', for the notes")
    audio_rides: list[AudioRide] = []  # owner-approved only (see AudioRide)
    audio_accepts: list[AudioAccept] = []  # owner-approved only (see AudioAccept)
    timing_accepts: list[TimingAccept] = []  # owner-approved only (see TimingAccept)

    @property
    def card_drawing_confirmed(self) -> bool:
        return self.card_drawing_status == "confirmed"

    @model_validator(mode="after")
    def _review_confirms(self) -> Self:
        if self.card_drawing_review is not None and self.card_drawing_status != "confirmed":
            raise ValueError("card_drawing from a CardDrawingReview is confirmed by definition")
        return self

    @model_validator(mode="after")
    def _rides_apart(self) -> Self:
        rides = sorted(self.audio_rides, key=lambda r: r.start)
        for a, b in itertools.pairwise(rides):
            if b.start < a.end + 0.08:  # two 40 ms fades
                raise ValueError(f"gain rides {a.start}-{a.end} and {b.start}-{b.end} overlap")
        return self
