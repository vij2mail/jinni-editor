"""manifest.json: written last by Jinni next to the original upload; intake verifies it."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from shree_contracts.plan import Sha256, VideoId

Seconds = Annotated[float, Field(ge=0)]


class StreamInfo(BaseModel):
    """ffprobe summary of one media file (the original or its proxy)."""

    model_config = ConfigDict(extra="forbid")

    duration: Seconds
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    audio: bool
    audioDuration: Seconds | None = None  # noqa: N815 - Jinni's field names
    videoIndex: int = Field(ge=0)  # noqa: N815
    audioIndex: int | None = Field(default=None, ge=0)  # noqa: N815
    transfer: str
    primaries: str
    space: str
    range: str
    pixelFormat: str  # noqa: N815
    rotation: int = 0
    dolbyVision: bool = False  # noqa: N815


class Manifest(BaseModel):
    """Jinni manifest.json (schema version 1)."""

    model_config = ConfigDict(extra="forbid")

    schemaVersion: int = Field(default=1, ge=1, le=1)  # noqa: N815
    videoId: VideoId  # noqa: N815
    sourceFile: str = Field(min_length=1)  # noqa: N815
    sourceBytes: int = Field(gt=0)  # noqa: N815
    sourceSha256: Sha256  # noqa: N815
    source: StreamInfo
    proxyFile: str | None = None  # noqa: N815
    proxyBytes: int | None = Field(default=None, gt=0)  # noqa: N815
    proxySha256: Sha256 | None = None  # noqa: N815
    proxy: StreamInfo | None = None
    sizeLimitBytes: int | None = Field(default=None, gt=0)  # noqa: N815
    timeline: str = ""
