"""Is the running ffmpeg the pinned one (``shree_media/data/ffmpeg.json``, M2-14)?

The image builds it from the pinned source; the check makes a stray ffmpeg on PATH (or a Dockerfile that
drifted) fail loudly instead of rendering with a different build, as the Dec 2026 batch did.
"""

from __future__ import annotations

import json
import subprocess
from importlib import resources
from typing import Any


def pin() -> dict[str, Any]:
    data = resources.files("shree_media.data").joinpath("ffmpeg.json").read_text(encoding="utf-8")
    return dict(json.loads(data))


def _run(*args: str) -> str:
    cmd = ["ffmpeg", "-hide_banner", *args]
    return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout  # noqa: S603 - fixed tool


def problems() -> list[str]:
    """What differs from the pin (empty: the running ffmpeg is the pinned build)."""
    p, out = pin(), []
    first = _run("-version").splitlines()[0]
    if not first.startswith(f"ffmpeg version {p['version']} ") and first != f"ffmpeg version {p['version']}":
        out.append(f"running {first!r}, pinned {p['version']}")
    conf = _run("-buildconf")
    out += [
        f"not built with --enable-{lib}"
        for lib in p["required"]["libraries"]
        if f"--enable-{lib}" not in conf
    ]
    for kind, flag in (("encoders", "-encoders"), ("decoders", "-decoders"), ("filters", "-filters")):
        names = {line.split()[1] for line in _run(flag).splitlines() if len(line.split()) > 1}
        out += [f"missing {kind[:-1]} {n}" for n in p["required"][kind] if n not in names]
    return out
