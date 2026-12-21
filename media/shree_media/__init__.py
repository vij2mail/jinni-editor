"""Editing engine ported from the laptop scripts (M1). Pure functions, no cloud calls."""

from shree_media.ffmpeg import Encode, FFmpegError, cut, cut_filtergraph, require_tools
from shree_media.hashing import sha256_file
from shree_media.probe import MediaInfo, parse_probe, probe
from shree_media.timebase import SAMPLE_RATE, FrameRange, frame_ranges, frame_to_sample, seconds_to_frame

__version__ = "0.1.0"

__all__ = [
    "SAMPLE_RATE",
    "Encode",
    "FFmpegError",
    "FrameRange",
    "MediaInfo",
    "cut",
    "cut_filtergraph",
    "frame_ranges",
    "frame_to_sample",
    "parse_probe",
    "probe",
    "require_tools",
    "seconds_to_frame",
    "sha256_file",
]
