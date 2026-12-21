"""Editing engine ported from the laptop scripts (M1). Pure functions, no cloud calls."""

from shree_media.align import align
from shree_media.audio import ANALYSIS_RATE, Variant, extract_speech, load_wav
from shree_media.ffmpeg import Encode, FFmpegError, cut, cut_filtergraph, require_tools
from shree_media.hashing import sha256_file
from shree_media.pauses import detect_pauses, parse_silencedetect
from shree_media.probe import MediaInfo, parse_probe, probe
from shree_media.sections import SectionError
from shree_media.sections import detect as detect_sections
from shree_media.timebase import SAMPLE_RATE, FrameRange, frame_ranges, frame_to_sample, seconds_to_frame

__version__ = "0.1.0"

__all__ = [
    "ANALYSIS_RATE",
    "SAMPLE_RATE",
    "Encode",
    "FFmpegError",
    "FrameRange",
    "MediaInfo",
    "SectionError",
    "Variant",
    "align",
    "cut",
    "cut_filtergraph",
    "detect_pauses",
    "detect_sections",
    "extract_speech",
    "frame_ranges",
    "frame_to_sample",
    "load_wav",
    "parse_probe",
    "parse_silencedetect",
    "probe",
    "require_tools",
    "seconds_to_frame",
    "sha256_file",
]
