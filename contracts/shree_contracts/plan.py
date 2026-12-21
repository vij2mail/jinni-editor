"""plan.json: the cut list Jinni renders from (schema version 1)."""

from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
VideoId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class KeepRange(BaseModel):
    """A span of the ORIGINAL recording to keep, in seconds."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    start: float = Field(ge=0)
    end: float = Field(gt=0)

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.end <= self.start:
            raise ValueError(f"end ({self.end}) must be after start ({self.start})")
        return self


class Plan(BaseModel):
    """Jinni plan.json. Times are on the original recording's timeline."""

    model_config = ConfigDict(extra="forbid")

    schemaVersion: int = Field(default=1, ge=1, le=1)  # noqa: N815 - Jinni's field name
    videoId: VideoId  # noqa: N815
    sourceSha256: Sha256  # noqa: N815
    keepRanges: list[KeepRange] = Field(min_length=1)  # noqa: N815
    notes: str = ""

    @model_validator(mode="after")
    def _sorted_and_disjoint(self) -> Self:
        for a, b in zip(self.keepRanges, self.keepRanges[1:], strict=False):
            if b.start < a.end:
                raise ValueError(f"keep ranges overlap or are out of order at {a.end} / {b.start}")
        return self

    @property
    def edited_duration(self) -> float:
        return sum(k.end - k.start for k in self.keepRanges)
