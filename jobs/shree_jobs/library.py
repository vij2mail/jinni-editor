"""Where jobs find things in shree-library (``<project>-shree-library``; seeded in M4-04).

Layout (object names in the bucket)::

    presets/<Name>.json        beauty presets ("Shimmer"; "extends" resolves inside presets/)
    channel/reference.md       the channel reference file: the ONLY source of contact details
    branding/logo.png          Shree lotus logo (top-right static layer)
    horoscope/<sign>.<ext>     one animated emblem per sign (gif/png/webp), e.g. horoscope/gemini.gif
    broll/<Emotion>/<source>-<slug>.<ext>
                               B-roll clips, e.g. broll/Love/claude-crush-proposing-with-a-rose.mp4;
                               EditDecisions.broll[].clip is the full object name
    templates/intro.mp4        channel intro (reference only: recordings already contain it)
    music/<slug>.<ext>         background music (reference only: the pipeline adds no music)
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
MODELS = "models/"  # pinned model files (Whisper, the opening references): SHA-256 in shree_media/data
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
_PROFILE_URL = re.compile(r"instagram\.com/([A-Za-z0-9._]{1,30})", re.IGNORECASE)


def instagram_handle(reference_md: str) -> str:
    """The Instagram handle from the channel reference file: on a line that mentions Instagram, an
    ``@handle`` or a profile link (``instagram.com/<handle>``). Raises if the file names none:
    nothing is guessed."""
    for line in reference_md.splitlines():
        if "instagram" not in line.lower():
            continue
        if m := _HANDLE.search(line) or _PROFILE_URL.search(line):
            return "@" + m.group(1).rstrip(".")
    raise LibraryError(f"no Instagram handle found in {CHANNEL_REFERENCE}")


# ---- naming (seed_library.py and the dev decisions use the same rules) ------------------------

#: Workshop folder name (lower case) -> library emotion folder. "Relationship" held copies of Love.
EMOTIONS = {
    "anger": "Anger", "determination": "Determination", "disgust": "Disgust", "fear": "Fear",
    "happiness": "Happiness", "love": "Love", "relationship": "Love", "neutral": "Neutral",
    "neutral-calm": "Neutral-calm", "sadness": "Sadness", "surprise": "Surprise", "misc": "Misc",
}  # fmt: skip
SIGNS = ("aries", "taurus", "gemini", "cancer", "leo", "virgo",
         "libra", "scorpio", "sagittarius", "capricorn", "aquarius", "pisces")  # fmt: skip


def slug(text: str) -> str:
    """Lower case ASCII, words joined by '-'
    ("Travel abroad, airplane window" -> travel-abroad-airplane-window).
    """
    import unicodedata

    t = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-")


def broll_object(source: str, emotion_folder: str, filename: str) -> str:
    """``broll/<Emotion>/<source>-<slug>.<ext>`` for a Workshop clip."""
    emotion = EMOTIONS.get(emotion_folder.strip().lower())
    if emotion is None:
        raise LibraryError(f"unknown B-roll emotion folder {emotion_folder!r}")
    stem, _, ext = filename.rpartition(".")
    return f"broll/{emotion}/{slug(source)}-{slug(stem)}.{ext.lower()}"


def emblem_object(filename: str) -> str:
    """``horoscope/<sign>.<ext>`` from an emblem file whose name starts with the sign."""
    first = slug(filename.rpartition(".")[0]).split("-")[0]
    if first not in SIGNS:
        raise LibraryError(f"emblem file {filename!r} does not start with a zodiac sign")
    return f"{EMBLEMS}{first}.{filename.rpartition('.')[2].lower()}"


def emblem_name(sign: str, names: list[str]) -> str:
    """The emblem object for ``sign`` among the library's ``horoscope/`` object names."""
    want = sign.strip().lower()
    for name in names:
        stem, dot, ext = name.rsplit("/", 1)[-1].rpartition(".")
        if dot and stem.lower() == want and f".{ext.lower()}" in EMBLEM_EXTS:
            return name
    raise LibraryError(f"no emblem for sign {sign!r} under {EMBLEMS} ({', '.join(EMBLEM_EXTS)})")
