"""ffprobe a media file into the few facts the pipeline needs."""

import json
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from shree_contracts import MediaProbe

from shree_media.ffmpeg import run_tool
from shree_media.timebase import as_fraction

ENTRIES = (
    "stream=index,codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate,sample_rate,channels,"
    "start_time,nb_frames,duration,pix_fmt,color_transfer,color_primaries,color_space,color_range"
    ":stream_side_data=rotation:format=duration"
)


@dataclass(frozen=True)
class MediaInfo:
    width: int
    height: int
    fps: Fraction
    duration: float
    video_index: int
    video_start: float
    video_duration: float | None
    nb_frames: int | None
    pix_fmt: str | None
    color_transfer: str | None
    color_primaries: str | None
    color_space: str | None
    color_range: str | None
    rotation: int
    has_audio: bool
    audio_index: int | None = None
    audio_start: float = 0.0
    audio_duration: float | None = None
    sample_rate: int | None = None
    channels: int | None = None

    @property
    def audio_offset(self) -> float:
        """Seconds the audio stream starts after the video (negative: before)."""
        return self.audio_start - self.video_start if self.has_audio else 0.0

    @property
    def total_frames(self) -> int:
        """Frame count from the container if known, else from the video duration."""
        if self.nb_frames is not None:
            return self.nb_frames
        dur = self.video_duration if self.video_duration else self.duration
        return round(Fraction(str(dur)) * self.fps)


def _f(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _i(v: Any) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def parse_probe(data: dict[str, Any]) -> MediaInfo:
    """Turn ffprobe ``-of json`` output into MediaInfo (separate from running ffprobe, for tests)."""
    streams = data.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    if v is None:
        raise ValueError("no video stream")
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    rate = v.get("r_frame_rate") or v.get("avg_frame_rate")
    if not rate or rate == "0/0":
        raise ValueError("video stream has no frame rate")
    rotation = 0
    for side in v.get("side_data_list", []) or []:
        if "rotation" in side:
            rotation = int(side["rotation"])
    return MediaInfo(
        width=int(v["width"]),
        height=int(v["height"]),
        fps=as_fraction(rate),
        duration=float(data["format"]["duration"]),
        video_index=int(v["index"]),
        video_start=_f(v.get("start_time")) or 0.0,
        video_duration=_f(v.get("duration")),
        nb_frames=_i(v.get("nb_frames")),
        pix_fmt=v.get("pix_fmt"),
        color_transfer=v.get("color_transfer"),
        color_primaries=v.get("color_primaries"),
        color_space=v.get("color_space"),
        color_range=v.get("color_range"),
        rotation=rotation,
        has_audio=a is not None,
        audio_index=int(a["index"]) if a else None,
        audio_start=(_f(a.get("start_time")) or 0.0) if a else 0.0,
        audio_duration=_f(a.get("duration")) if a else None,
        sample_rate=_i(a.get("sample_rate")) if a else None,
        channels=_i(a.get("channels")) if a else None,
    )


def probe(path: str | Path) -> MediaInfo:
    out = run_tool(["ffprobe", "-v", "error", "-show_entries", ENTRIES, "-of", "json", str(path)])
    return parse_probe(json.loads(out))


run_ffprobe = probe  # the package exports the function as ``shree_media.probe``, hiding this module


def count_frames(path: str | Path) -> int:
    """Exact number of video frames (packets of the first video stream), without decoding."""
    out = run_tool(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
                    "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)])  # fmt: skip
    return int(out.strip().split(",")[0])


def to_contract(info: MediaInfo, *, video_id: str, source_sha256: str, total_frames: int) -> MediaProbe:
    """``probe.json`` for later phases; ``total_frames`` from ``count_frames`` (exact)."""
    return MediaProbe(
        videoId=video_id,
        sourceSha256=source_sha256,
        width=info.width,
        height=info.height,
        fps_num=info.fps.numerator,
        fps_den=info.fps.denominator,
        total_frames=total_frames,
        duration=info.duration,
        audio_offset=info.audio_offset,
        sample_rate=info.sample_rate,
        channels=info.channels,
        pix_fmt=info.pix_fmt,
        color_transfer=info.color_transfer,
        color_primaries=info.color_primaries,
        color_space=info.color_space,
        color_range=info.color_range,
        rotation=info.rotation,
    )
