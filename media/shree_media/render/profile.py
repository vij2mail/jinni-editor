"""Render quality profiles and the framing policy (DEV quality investigation, Dec 2026).

Findings that set the ``HQ_1080`` profile (``scripts/dev/quality.py`` on dev-gemini-01):

* **Colour drift between stages.** Each stage hands frames to the next as raw BGR. Left to FFmpeg's
  defaults, the YUV->RGB decode and the RGB->YUV encode use different matrices and inexact rounding,
  so every hand-off moved colour (about 3 levels of blue per round trip; 7.5 levels on the GCP render),
  giving a yellow, flat look. With the BT.709 matrix, TV range and accurate rounding spelled out, three
  round trips drift < 0.1 level.
* **Digital zoom on a 1080p source is an upscale.** At 118 % the eyes kept 83-95 % of the original's
  fine detail; Lanczos or better intermediates do not get it back. A crop is only clean when the source
  has at least the delivery's pixels for it.
* **Sharpening before the zoom** (amount 0.25) added 7-13 % artificial edge contrast on wide shots.
  One mild sharpen on the final framing keeps the look natural.
* The final encode (x264 slow CRF 16) and Shimmer itself lose nothing beyond the intended smoothing.

``LAPTOP`` is the laptop's behaviour, kept for the golden regression tests; render-job uses ``HQ_1080``.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

#: accurate rounding + full chroma interpolation: conversions that do not drift
SWS_FLAGS = "accurate_rnd+full_chroma_int"
#: container/stream tags plus the H.264 VUI itself (h264_metadata): some FFmpeg builds drop primaries and
#: transfer when a filter graph set the frame properties; the bitstream filter writes them regardless
_VUI = (
    "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:"
    "video_full_range_flag=0"
)
BT709_TAGS = ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
              "-color_range", "tv", "-bsf:v", _VUI]  # fmt: skip
FINAL_ENCODE_TAGS = BT709_TAGS  # the delivered file says what it is (players then never guess)
DECODE_BGR = f"scale=in_color_matrix=bt709:in_range=tv:flags={SWS_FLAGS}"  # YUV (BT.709, TV) -> BGR
ENCODE_YUV = f"scale=out_color_matrix=bt709:out_range=tv:flags={SWS_FLAGS}"  # BGR/RGBA -> YUV (BT.709, TV)


@dataclass(frozen=True)
class Profile:
    name: str
    intermediate_pix_fmt: str  # chroma of the Shimmer / pro intermediates
    intermediate_crf: int
    x264_preset: str
    exact_color: bool  # BT.709 + TV range + accurate rounding on every conversion, files tagged BT.709
    interpolation: str  # camera warp
    sharpen_after_zoom: bool
    sharpen_amount: float | None  # None: the plan's grade amount
    # whole-mix true-peak ceiling of the delivered audio (dBTP); None: no limiter (the laptop graph)
    max_true_peak_dbtp: float | None = None
    # M2-13: source-faithful audio (the original's, one static gain per reading segment, approved rides, peak
    # limiting only; ``shree_media.mastering.source``) instead of the laptop's voice chain
    source_audio: bool = False


LAPTOP = Profile("laptop", "yuv420p", 12, "slow", False, "cubic", False, None)
HQ_1080 = Profile("hq-1080", "yuv444p", 8, "slow", True, "lanczos", True, 0.12, -1.5, source_audio=True)


def encode_args(exact: bool) -> list[str]:
    """Extra ffmpeg output arguments for a raw BGR -> x264 encode."""
    return ["-vf", ENCODE_YUV, *BT709_TAGS] if exact else []


def camera_allowed(source_height: int, delivery_height: int, max_scale: float) -> bool:
    """A virtual-camera crop is clean only if the source still has the delivery's pixels after cropping."""
    return source_height / max_scale >= delivery_height - 0.5


def framing(
    preset: dict[str, Any], source_w: int, source_h: int, delivery_h: int
) -> tuple[dict[str, Any], str]:
    """The pro preset with virtual cameras (and push-ins) switched off when they would upscale.

    1080p delivered at 1080p: original framing, no digital zoom. A 4K source delivered at 1080p keeps its
    cameras (crops come from the 4K pixels); delivered at 4K it gets none either."""
    p = copy.deepcopy(preset)
    cam = p["camera"]
    scales = cam["scales_4k"] if min(source_w, source_h) >= 2000 else cam["scales_1080p"]
    zmax = max([*scales.values(), p["zoom"]["push_in"]["to"] if p["zoom"]["push_in"]["enabled"] else 1.0])
    if camera_allowed(source_h, delivery_h, zmax):
        return p, f"virtual cameras on: {source_h}p source, {delivery_h}p delivery, crops up to {zmax:.2f}x"
    cam["enabled"] = False
    cam["target_share"] = {"A": 1.0, "B": 0.0, "C": 0.0}
    cam["scales_1080p"] = cam["scales_4k"] = {"A": 1.0, "B": 1.0, "C": 1.0}
    p["switching"]["change_camera_on_jump_cuts"] = False
    p["switching"]["chapter_start_camera"] = "A"
    p["zoom"]["enabled"] = False
    p["zoom"]["push_in"]["enabled"] = False
    return p, (
        f"original framing: a {source_h}p source delivered at {delivery_h}p has no pixels for a "
        f"{zmax:.2f}x crop (it would be an upscale)"
    )


__all__ = ["FINAL_ENCODE_TAGS", "HQ_1080", "LAPTOP", "Profile", "camera_allowed", "encode_args", "framing"]
