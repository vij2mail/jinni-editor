"""decisions.json: the judgement calls the LLM nodes make (M3), handed to the plan builder.

All times are seconds on the ORIGINAL recording (the nodes pick words/sentences; code converts
them to times). The builder does every timing rule itself (snapping, sentence-synced B-roll,
pause trimming), so a node never sets a cut or a fade directly.
"""

from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from shree_contracts.plan import Sha256, VideoId

Seconds = Annotated[float, Field(ge=0)]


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


class EditDecisions(_Model):
    schemaVersion: int = Field(default=1, ge=1, le=1)  # noqa: N815
    videoId: VideoId  # noqa: N815
    sourceSha256: Sha256  # noqa: N815
    retakes: list[TimeSpan] = []  # removed; the last take stays
    card_drawing: list[TimeSpan] = []  # natural pauses kept in full, camera stays wide
    cards: list[CardDecision] = []
    broll: list[BrollDecision] = []
    sign_panel: PanelDecision | None = None
    subscribe_at: Seconds | None = None
    reading: str = Field(default="", description="e.g. 'Mithun (Gemini) 2027', for the notes")
