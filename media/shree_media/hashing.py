"""SHA-256 of large media files (streamed; originals can be several GB)."""

import hashlib
from pathlib import Path

CHUNK = 8 * 1024 * 1024


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()
