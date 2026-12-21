"""EDL: the human-readable edit decision list (EDL_pro.csv), one row per shot.

Timecodes are ``MM:SS.mmm`` (or ``H:MM:SS.mmm`` past an hour). ``read_edl_csv`` and
``write_edl_csv`` keep the column names and order of the laptop file, so the CSV opens the
same way in a spreadsheet.
"""

import csv
import io
import re
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from shree_contracts.effects_plan import Camera

COLUMNS = (
    "EDIT START",
    "EDIT END",
    "SOURCE START",
    "SOURCE END",
    "CAMERA VIEW",
    "ZOOM",
    "ZOOM EFFECT",
    "TEXT OVERLAY",
    "GRAPHICS",
    "TRANSITION",
    "AUDIO",
    "REASON",
)
_TC = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{2}(?:\.\d{1,3})?)$")


def parse_timecode(text: str) -> float:
    m = _TC.match(text.strip())
    if not m:
        raise ValueError(f"bad timecode {text!r} (want MM:SS.mmm or H:MM:SS.mmm)")
    h, mm, ss = m.groups()
    return round(int(h or 0) * 3600 + int(mm) * 60 + float(ss), 3)


def format_timecode(t: float) -> str:
    ms = round(t * 1000)
    h, rest = divmod(ms, 3_600_000)
    m, rest = divmod(rest, 60_000)
    s = rest / 1000
    return f"{h}:{m:02d}:{s:06.3f}" if h else f"{m:02d}:{s:06.3f}"


def _zoom(text: str) -> tuple[float, float]:
    """'1.10' (held) or '1.00->1.05' (a push-in)."""
    a, _, b = text.partition("->")
    return float(a), float(b or a)


class EdlRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    edit_start: float = Field(ge=0)
    edit_end: float = Field(gt=0)
    source_start: float = Field(ge=0)
    source_end: float = Field(gt=0)
    camera: Camera
    zoom_from: float = Field(ge=1)
    zoom_to: float = Field(ge=1)
    zoom_effect: str
    text_overlay: str = ""
    graphics: str = ""
    transition: str
    audio: str
    reason: str

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.edit_end <= self.edit_start or self.source_end <= self.source_start:
            raise ValueError(f"row at {self.edit_start}: end must be after start")
        return self


class Edl(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rows: list[EdlRow] = Field(min_length=1)

    @model_validator(mode="after")
    def _contiguous(self) -> Self:
        for a, b in zip(self.rows, self.rows[1:], strict=False):
            if abs(b.edit_start - a.edit_end) > 0.002:
                raise ValueError(f"EDL rows must be contiguous on the cut: {a.edit_end} -> {b.edit_start}")
        return self


def read_edl_csv(text: str) -> Edl:
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if tuple(reader.fieldnames or ()) != COLUMNS:
        raise ValueError(f"unexpected EDL columns: {reader.fieldnames}")
    rows = [
        EdlRow(
            edit_start=parse_timecode(r["EDIT START"]),
            edit_end=parse_timecode(r["EDIT END"]),
            source_start=parse_timecode(r["SOURCE START"]),
            source_end=parse_timecode(r["SOURCE END"]),
            camera=Camera(r["CAMERA VIEW"]),
            zoom_from=_zoom(r["ZOOM"])[0],
            zoom_to=_zoom(r["ZOOM"])[1],
            zoom_effect=r["ZOOM EFFECT"],
            text_overlay=r["TEXT OVERLAY"],
            graphics=r["GRAPHICS"],
            transition=r["TRANSITION"],
            audio=r["AUDIO"],
            reason=r["REASON"],
        )
        for r in reader
    ]
    return Edl(rows=rows)


def write_edl_csv(edl: Edl) -> str:
    out = io.StringIO()
    w = csv.writer(out, quoting=csv.QUOTE_NONNUMERIC, lineterminator="\n")
    w.writerow(COLUMNS)
    for r in edl.rows:
        w.writerow(
            [
                format_timecode(r.edit_start),
                format_timecode(r.edit_end),
                format_timecode(r.source_start),
                format_timecode(r.source_end),
                r.camera.value,
                f"{r.zoom_from:.2f}" if r.zoom_from == r.zoom_to else f"{r.zoom_from:.2f}->{r.zoom_to:.2f}",
                r.zoom_effect,
                r.text_overlay,
                r.graphics,
                r.transition,
                r.audio,
                r.reason,
            ]
        )
    return out.getvalue()
