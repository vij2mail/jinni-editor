"""Pre-commit guard: refuse media files and anything that looks like a service-account key."""

import json
import sys
from pathlib import Path

MEDIA = {".mp4", ".mov", ".mkv", ".wav", ".webm", ".m4a", ".mp3", ".mpeg"}


def bad(path: Path) -> str | None:
    if path.suffix.lower() in MEDIA:
        return "media files belong in Cloud Storage, not git"
    if path.suffix.lower() == ".json" and path.stat().st_size < 20_000:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if isinstance(data, dict) and data.get("type") == "service_account" and "private_key" in data:
            return "looks like a GCP service-account key"
    return None


def main(argv: list[str]) -> int:
    problems = [(p, r) for p in map(Path, argv) if p.is_file() and (r := bad(p))]
    for p, r in problems:
        print(f"{p}: {r}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
