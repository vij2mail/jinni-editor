"""Word-timing regression suite (Dec 30, 2026): the cloud profile's timing guards and the per-run subtitle
check (``shree_media.align.CLOUD``, ``shree_media.timing_qc``) on real DEV analysis outputs.

The package holds transcripts (private), so it lives in the dev golden bucket (``gs://<bucket>/timing-v1/``),
never in this public repo; the expected numbers (no transcripts) are ``evals/timing/expected.json``. It has no
media: per case the analysis files the aligner reads, as analyze-job wrote them. Layout::

    timing.json                manifest: cases (video, run, duration, reading span) + every file's SHA-256
    <case>/asr.json            transcribe.so words (reused job, no new charge)
    <case>/whisper.json        Whisper words (faster-whisper medium, production settings)
    <case>/pauses.json         {"pauses": [[start, end], ...]} (silencedetect)
    <case>/reference.json      Gemini (both runs), Leo, Virgo: independent word times for asr.json's words
                               (MMS forced alignment, torchaudio MMS_FA), [start, end, score] or null

Cases: the nine DEV recordings analysed in the Dec 2026 batch (single-task Whisper) plus the Gemini parity
pair (``parity-fd8bc9bd-20261229-1953-x1`` single-task / ``-x4`` four tasks); x1 holds the 8.2 s stretched
word that squeezed about 40 words into 2 s.

    python -m shree_evals.golden_timing fetch --bucket <bucket> --dest .golden-timing
    python -m shree_evals.golden_timing check --root .golden-timing

Tests read ``SHREE_GOLDEN_TIMING_ROOT``; CI sets ``SHREE_REQUIRE_GOLDEN_TIMING=1`` so a missing package fails.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from shree_evals.golden import sha256

VERSION = "timing-v1"
EXPECTED = Path(__file__).resolve().parents[1] / "timing" / "expected.json"


def root() -> Path | None:
    r = os.environ.get("SHREE_GOLDEN_TIMING_ROOT")
    return Path(r) if r else None


def required() -> bool:
    return os.environ.get("SHREE_REQUIRE_GOLDEN_TIMING") == "1"


def manifest(r: Path) -> dict:
    return json.loads((r / "timing.json").read_text(encoding="utf-8"))


def check(r: Path) -> list[str]:
    m = manifest(r)
    problems = []
    for rel, meta in m["files"].items():
        p = r / rel
        if not p.is_file():
            problems.append(f"missing {rel}")
        elif p.stat().st_size != meta["bytes"] or sha256(p) != meta["sha256"]:
            problems.append(f"SHA-256 mismatch {rel}")
    for case in m["cases"]:
        for name in ("asr.json", "whisper.json", "pauses.json"):
            if f"{case}/{name}" not in m["files"]:
                problems.append(f"{case}/{name} not in timing.json")
    return problems


def fetch(bucket: str, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    cmd = ["gcloud", "storage", "rsync", "--recursive", f"gs://{bucket}/{VERSION}", str(dest)]
    subprocess.run(cmd, check=True)  # noqa: S603 - fixed tool (gcloud, as in shree_evals.golden)
    if problems := check(dest):
        raise RuntimeError("timing golden package is incomplete:\n  " + "\n  ".join(problems))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m shree_evals.golden_timing")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--bucket", required=True)
    f.add_argument("--dest", type=Path, default=Path(".golden-timing"))
    c = sub.add_parser("check")
    c.add_argument("--root", type=Path, required=True)
    a = ap.parse_args(argv)
    if a.cmd == "fetch":
        fetch(a.bucket, a.dest)
    elif problems := check(a.root):
        print("\n".join(problems))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
