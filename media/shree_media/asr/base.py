"""One interface for every speech-to-text provider (transcribe.so now, Chirp 3 later: M7-01)."""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from shree_contracts import AsrTranscript

#: default ceiling per video. transcribe.so is about $1 per audio hour, so a 15-minute reading
#: costs about $0.25; anything above this is a mistake (wrong file, retries) and is refused.
DEFAULT_SPEND_CAP_USD = 1.00


class AsrError(RuntimeError):
    """The provider failed or returned something unusable."""


class SpendCapExceededError(AsrError):
    """The quoted price is above the per-video cap; nothing was charged."""

    def __init__(self, quoted_usd: float, cap_usd: float) -> None:
        self.quoted_usd = quoted_usd
        self.cap_usd = cap_usd
        super().__init__(f"quoted ${quoted_usd:.2f} is above the per-video cap of ${cap_usd:.2f}")


@dataclass(frozen=True)
class AsrRequest:
    """What to transcribe. ``audio`` is the 16 kHz analysis WAV, already on the video clock."""

    audio: Path
    duration: float
    video_id: str
    source_sha256: str
    language: str = "hi"
    spend_cap_usd: float = DEFAULT_SPEND_CAP_USD
    existing_id: str | None = None  # a transcript made earlier (e.g. on the laptop) to reuse

    @property
    def client_reference(self) -> str:
        """Tag stored with the provider's job, so a later run finds and reuses it."""
        return f"jinni:{self.source_sha256}"

    @property
    def legacy_references(self) -> list[str]:
        """Tags the laptop workflow used (Dec 2026): first 8 hex of the video id, or op1-/op2- +
        those 8. Looked up too, so recordings transcribed on the laptop are not paid for again."""
        v8 = self.video_id[:8]
        return [v8, f"op1-{v8}", f"op2-{v8}"]


class AsrProvider(Protocol):
    name: str

    def transcribe(self, req: AsrRequest) -> AsrTranscript:
        """Reuse an existing transcript of this recording if there is one, else pay for one
        (never above ``req.spend_cap_usd``). Returns the provider's words, untouched."""
        ...
