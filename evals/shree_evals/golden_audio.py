# ruff: noqa: E501
"""Audio regression suite (M2-15): excerpts of the Dec 2026 batch's ORIGINAL recordings, mastered by the
render's own audio path (``shree_media.mastering.source``) and checked against expected numbers.

The excerpts are private media, so they live in the dev golden bucket (``gs://<bucket>/audio-v1/``), never
in this public repo; the expected numbers (no media) are ``evals/audio/expected.json``. Layout::

    audio.json                 manifest: every excerpt with its SHA-256, size and source span
    <case>.flac                48 kHz stereo, 24-bit, cut from the recording's audio (sample-exact)
    models/openings/...        the pinned opening reference(s) (``shree_media/data/openings.json``)

Each case covers what the batch taught: the shared pre-produced opening next to her narration (the
segments must be found without timestamps and each brought to -16 LUFS), the protected intro tail, and
Scorpio's emphasised word with its owner-approved -7 dB ride.

    python -m shree_evals.golden_audio build --recordings <dir of {Name}-original-audio.m4a> \
        --models <dir holding openings/> --out <dir>
    python -m shree_evals.golden_audio fetch --bucket <bucket> --dest .golden-audio
    python -m shree_evals.golden_audio check --root .golden-audio

Tests read ``SHREE_GOLDEN_AUDIO_ROOT``.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from shree_evals.golden import sha256

VERSION = "audio-v1"
EXPECTED = Path(__file__).resolve().parents[1] / "audio" / "expected.json"


@dataclass(frozen=True)
class Case:
    """An excerpt ``start``-``end`` s of a recording; ``reading`` is in excerpt seconds (what is outside it
    is protected); ``rides`` are owner-approved (excerpt seconds)."""

    name: str
    recording: str  # {recording}-original-audio.m4a
    video_id: str
    start: float
    end: float
    reading: tuple[float, float]
    rides: tuple[tuple[float, float, float], ...] = ()
    accepts: tuple[tuple[float, float], ...] = ()  # owner-accepted moments (excerpt seconds)
    excerpt: str = ""  # another case's excerpt file (same audio, other decisions)

    @property
    def file(self) -> str:
        return f"{self.excerpt or self.name}.flac"


# Capricorn 484.2 s: one < 10 ms peak, 4.6 dB over the limiter ceiling where the original is under full
# scale (not a transient by the approved rule). With this excerpt's own gain (+4.0 dB) it holds the render.
HELD_MOMENT = (44.175, 44.295)
HELD = Case("capricorn-held", "Capricorn", "51c48aa8", 440.0, 520.0, (1.0, 79.0))


# The reading starts at 15.833 s in every batch recording; each excerpt keeps 8 s of the protected intro.
CASES = (
    Case("capricorn-opening", "Capricorn", "51c48aa8", 7.833, 157.833, (8.0, 148.0)),
    Case("libra-opening", "Libra", "6d1b6f3f", 7.833, 157.833, (8.0, 148.0)),
    Case("pisces-opening", "Pisces", "db245d22", 7.833, 157.833, (8.0, 148.0)),
    Case("scorpio-opening", "Scorpio", "61033a0a", 7.833, 157.833, (8.0, 148.0)),
    # Scorpio's "obstacle" (420.30-421.25 s in the recording, approved -7 dB, Dec 2026)
    Case("scorpio-ride", "Scorpio", "61033a0a", 400.0, 440.0, (1.0, 39.0), ((20.30, 21.25, -7.0),)),
    # a held recording: QC holds it and lists the moment; it passes only with a person's decision
    HELD,
    Case("capricorn-held-accepted", "Capricorn", "51c48aa8", 440.0, 520.0, (1.0, 79.0),
         accepts=(HELD_MOMENT,), excerpt="capricorn-held"),
    Case("capricorn-held-ride", "Capricorn", "51c48aa8", 440.0, 520.0, (1.0, 79.0),
         rides=((*HELD_MOMENT, -5.6),), excerpt="capricorn-held"),
)  # fmt: skip


def root() -> Path | None:
    r = os.environ.get("SHREE_GOLDEN_AUDIO_ROOT")
    return Path(r) if r else None


def expected() -> dict:
    return json.loads(EXPECTED.read_text(encoding="utf-8"))


def build(recordings: Path, models: Path, out: Path) -> Path:
    """Cut every excerpt, copy the pinned references (SHA-256 checked; never overwrites), write ``audio.json``."""
    from shree_media.mastering import segments

    out.mkdir(parents=True, exist_ok=True)
    files = {}
    for ref in segments.references():
        src = segments.reference_path(ref, models)  # raises on a wrong file
        dst = out / "models" / ref["path"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            raise FileExistsError(dst)
        dst.write_bytes(src.read_bytes())
        files[f"models/{ref['path']}"] = {"sha256": sha256(dst), "bytes": dst.stat().st_size}
    for c in CASES:
        if c.excerpt:
            continue
        src = recordings / f"{c.recording}-original-audio.m4a"
        dst = out / c.file
        if dst.exists():
            raise FileExistsError(dst)
        s0, n = round(c.start * 48000), round((c.end - c.start) * 48000)
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-n", "-i", str(src), "-af",  # noqa: S603,S607 - fixed tool
                        f"aresample=48000:resampler=soxr,asetpts=N/SR/TB,atrim=start_sample={s0}:end_sample={s0 + n}",
                        "-c:a", "flac", "-sample_fmt", "s32", "-ar", "48000", str(dst)], check=True)  # fmt: skip
        files[dst.name] = {"sha256": sha256(dst), "bytes": dst.stat().st_size, "recording": c.recording,
                           "videoId": c.video_id, "source_s": [c.start, c.end]}  # fmt: skip
    (out / "audio.json").write_text(
        json.dumps({"version": VERSION, "files": files}, indent=1), encoding="utf-8"
    )
    return out


def check(root: Path) -> list[str]:
    manifest = json.loads((root / "audio.json").read_text(encoding="utf-8"))
    problems = []
    for name in sorted({c.file for c in CASES}) + [k for k in manifest["files"] if k.startswith("models/")]:
        meta, p = manifest["files"].get(name), root / name
        if meta is None:
            problems.append(f"{name} not in audio.json")
        elif not p.is_file():
            problems.append(f"missing {name}")
        elif p.stat().st_size != meta["bytes"] or sha256(p) != meta["sha256"]:
            problems.append(f"SHA-256 mismatch {name}")
    return problems


def fetch(bucket: str, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    cmd = ["gcloud", "storage", "rsync", "--recursive", f"gs://{bucket}/{VERSION}", str(dest)]
    subprocess.run(cmd, check=True)  # noqa: S603 - fixed tool (gcloud, as in shree_evals.golden)
    if problems := check(dest):
        raise RuntimeError("audio golden package is incomplete:\n  " + "\n  ".join(problems))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m shree_evals.golden_audio")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--recordings", type=Path, required=True)
    b.add_argument(
        "--models", type=Path, required=True, help="folder holding openings/ (the library's models/)"
    )
    b.add_argument("--out", type=Path, required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--bucket", required=True)
    f.add_argument("--dest", type=Path, default=Path(".golden-audio"))
    c = sub.add_parser("check")
    c.add_argument("--root", type=Path, required=True)
    a = ap.parse_args(argv)
    if a.cmd == "build":
        print(build(a.recordings, a.models, a.out))
    elif a.cmd == "fetch":
        fetch(a.bucket, a.dest)
    elif problems := check(a.root):
        print("\n".join(problems))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())


def run_case(c: Case, pkg: Path, work: Path) -> dict:
    """Master one excerpt exactly as the render does and return the numbers the suite compares."""
    from shree_media.mastering import segments, source

    rec = pkg / c.file
    match = segments.match_any(rec, c.reading[0], root=pkg / "models")
    parts = segments.segments_for(c.reading, match)
    spec = source.Spec(c.reading, [source.Segment(k, a, b) for k, a, b in parts], list(c.rides),
                       accepts=list(c.accepts))  # fmt: skip
    frames = round((c.end - c.start) * 30)
    cuts = source.Cuts([(0, frames)], 30.0)
    m = source.master(rec, spec, cuts, 0.0, work / c.name)
    rep = source.check(Path(m.track), Path(m.reference), spec, cuts, m.limiter_dbfs)
    return {
        "segments": [[k, round(a, 3), round(b, 3)] for k, a, b in parts],
        "gains_db": [s.gain_db for s in spec.segments],
        "delivered_lufs": [s["delivered"]["I"] for s in rep.segments],
        "true_peak_dbtp": rep.whole["TP"],
        "lags": sorted({w["lag_samples"] for w in rep.windows}),
        "snr_drop_db": [round(n["snr_original_db"] - n["snr_delivered_db"], 1) for n in rep.noise],
        "protected_correlation": [p["correlation"] for p in rep.protected],
        "worst_residual_db": max(w["residual_db"] for w in rep.windows),
        "held_windows": sum(1 for w in rep.windows if w["residual_db"] > source.RESIDUAL_MAX_DB),
        "suggested_rides": len(rep.suggested_rides),
        "suggested": [[x["start"], x["end"], x["gain_db"]] for x in rep.suggested_rides],
        "passed": rep.passed,
        "problems": rep.problems,
    }
