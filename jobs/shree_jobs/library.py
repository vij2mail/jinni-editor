"""Where jobs find things in shree-library (``<project>-shree-library``; seeded in M4-04).

Layout (object names in the bucket)::

    presets/<Name>.json        beauty presets ("Shimmer"; "extends" resolves inside presets/)
    channel/reference.md       the channel reference file: the ONLY source of contact details
    branding/logo.png          Shree lotus logo (top-right static layer)
    horoscope/<sign>.<ext>     one animated emblem per sign (gif/png/webp), e.g. horoscope/gemini.gif
    broll/<Emotion>/<clip>     B-roll clips; EditDecisions.broll[].clip is the full object name
    models/...                 Whisper (read through analyze-job's mount, not here)

Contact details are never written in code: they are read from ``channel/reference.md`` each run.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping

PRESETS = "presets/"
CHANNEL_REFERENCE = "channel/reference.md"
LOGO = "branding/logo.png"
EMBLEMS = "horoscope/"
EMBLEM_EXTS = (".gif", ".png", ".webp")
PREFIX_ENV = "SHREE_LIBRARY_PREFIX"


class LibraryError(LookupError):
    pass


def prefix(env: Mapping[str, str] | None = None) -> str:
    """``gs://<project>-shree-library`` (or ``SHREE_LIBRARY_PREFIX`` for laptop and test runs)."""
    env = os.environ if env is None else env
    if p := env.get(PREFIX_ENV):
        return p.rstrip("/")
    project = env.get("GOOGLE_CLOUD_PROJECT")
    if not project:
        raise LibraryError(f"set {PREFIX_ENV} or GOOGLE_CLOUD_PROJECT to find the library bucket")
    return f"gs://{project}-shree-library"


_HANDLE = re.compile(r"@([A-Za-z0-9._]{1,30})")


def instagram_handle(reference_md: str) -> str:
    """The Instagram handle from the channel reference file (first ``@handle`` on a line that
    mentions Instagram). Raises if the file names none: nothing is guessed."""
    for line in reference_md.splitlines():
        if "instagram" in line.lower() and (m := _HANDLE.search(line)):
            return "@" + m.group(1).rstrip(".")
    raise LibraryError(f"no Instagram handle found in {CHANNEL_REFERENCE}")


def emblem_name(sign: str, names: list[str]) -> str:
    """The emblem object for ``sign`` among the library's ``horoscope/`` object names."""
    want = sign.strip().lower()
    for name in names:
        stem, dot, ext = name.rsplit("/", 1)[-1].rpartition(".")
        if dot and stem.lower() == want and f".{ext.lower()}" in EMBLEM_EXTS:
            return name
    raise LibraryError(f"no emblem for sign {sign!r} under {EMBLEMS} ({', '.join(EMBLEM_EXTS)})")
