"""``jinni-upload FILE [FILE ...]``: upload raw recordings to DEV's shree-raw; processing starts by itself.

    uv run python -m jinni_uploader "C:\\SRC\\SEEMA VIJAY\\videos\\Scorpio.mov" "...\\Libra.mov"

Per file: progress, resumable (run the same command again after an interruption: it continues where
Cloud Storage stopped), create-only, verified before the manifest is written. Exit code 0 only if every
file was uploaded (or had been uploaded before). DEV only: the project is fixed.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from jinni_uploader.upload import Result, Uploader

PROJECT = "jinni-editor-dev"
STATE_DIR = Path.home() / ".jinni-uploader" / "sessions"


def print_progress(name: str, done: int, total: int) -> None:
    pct = 100 * done / total if total else 100
    print(
        f"\r  {name}: {pct:5.1f}%  ({done / 1024**2:,.0f} / {total / 1024**2:,.0f} MiB)", end="", flush=True
    )
    if done >= total:
        print()


def summary(results: list[Result]) -> int:
    print("\nSummary")
    for r in results:
        print(
            f"  {r.status:16} {r.file}"
            + (f"  video {r.video_id}" if r.video_id else "")
            + (f"  {r.detail}" if r.detail else "")
        )
    return 0 if all(r.status != "failed" for r in results) else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="jinni-upload", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("files", nargs="+", type=Path)
    ap.add_argument(
        "--state-dir", type=Path, default=STATE_DIR, help="where interrupted uploads are remembered"
    )
    a = ap.parse_args(argv)
    from jinni_uploader.transport import GcsTransport

    missing = [f for f in a.files if not f.is_file()]
    for f in missing:
        print(f"not a file: {f}")
    up = Uploader(GcsTransport(), f"gs://{PROJECT}-shree-raw", a.state_dir, progress=print_progress)
    results = [Result(f.name, "failed", detail="not a file") for f in missing]
    results += up.upload_batch([f for f in a.files if f.is_file()])
    return summary(results)


if __name__ == "__main__":
    sys.exit(main())
