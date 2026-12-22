"""Golden videos: the approved Gemini and Cancer edits, packaged for the `golden` tests.

The package is private media (Shree's recordings, licensed B-roll, transcripts), so it lives in the
dev project's golden bucket, never in this public repo. Layout (``gs://<bucket>/v1/``)::

    golden.json                      manifest: every file with its SHA-256, size and variants
    <videoId>/proxy.mp4              full proxy                         (variant "full")
    <videoId>/proxy_60s.mp4          first 60 s of the proxy (copied)   ("60s")
    <videoId>/asr.json               transcribe.so words (reused job, no new charge)
    <videoId>/whisper.json           shree_media.whisper on the proxy
    <videoId>/plain.wav              16 kHz analysis audio, plain
    <videoId>/normalised.wav         16 kHz analysis audio, normalised
    <videoId>/subtitles_v3.srt       approved subtitles
    <videoId>/assets_v3/, assets_pro/  approved B-roll clips, cards, layers, keyword PNGs
    beauty/                          the laptop's tools/beauty: beauty_engine_v2.py, presets/, models/

Every file except ``proxy.mp4`` is in both variants. The ``60s`` variant (about 300 MB) runs on
every pull request that touches media code; ``full`` runs weekly and on demand.

    python -m shree_evals.golden build --proxies <Proxies> --beauty <tools/beauty> \
        --analysis <dir> --out <dir>
    python -m shree_evals.golden fetch --bucket <bucket> --variant 60s --dest .golden
    python -m shree_evals.golden check --root .golden --variant 60s

Tests read ``SHREE_GOLDEN_ROOT`` (the fetched folder) and ``SHREE_GOLDEN_VARIANT``.
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

VERSION = "v1"
VARIANTS = ("60s", "full")
CLIP_S = 60


@dataclass(frozen=True)
class GoldenVideo:
    video_id: str
    name: str
    proxy_sha256: str


VIDEOS = (
    GoldenVideo("fd8bc9bdad744be4b90b29f5220e784a", "Gemini 2027",
                "474ecae301cbe3817a3e2ac6256ad204a32b7c0a961bf67d59764abfd21862b2"),
    GoldenVideo("806f84b81b9a403ba2d08a430cd56f2c", "Cancer 2027",
                "94c5d7fae0d17acb9ca84ea29db4f3ee67b31a82962ac5f1680fa50786a29845"),
)  # fmt: skip
ANALYSIS_FILES = ("asr.json", "whisper.json", "plain.wav", "normalised.wav")
PROXY_FILES = ("subtitles_v3.srt",)
ASSET_DIRS = ("assets_v3", "assets_pro")


GEMINI, CANCER = (v.video_id for v in VIDEOS)


# ---------------------------------------------------------------- for tests


def root() -> Path | None:
    r = os.environ.get("SHREE_GOLDEN_ROOT")
    return Path(r) if r else None


def variant() -> str:
    return os.environ.get("SHREE_GOLDEN_VARIANT", "60s")


def is_full() -> bool:
    return variant() == "full"


def golden_file(vid: str, name: str) -> Path:
    """A file of the fetched package; missing files are errors (the package is checked on fetch)."""
    r = root()
    if r is None:
        raise RuntimeError("SHREE_GOLDEN_ROOT not set")
    p = r / vid / name
    if not p.exists():
        raise FileNotFoundError(f"golden package is missing {vid}/{name}")
    return p


def golden_proxy(vid: str) -> Path:
    """The full proxy in the full variant, its first 60 s otherwise."""
    return golden_file(vid, "proxy.mp4" if is_full() else "proxy_60s.mp4")


# ---------------------------------------------------------------- package


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for b in iter(lambda: f.read(8 << 20), b""):
            h.update(b)
    return h.hexdigest()


def variants_of(rel: str) -> list[str]:
    return ["full"] if rel.endswith("/proxy.mp4") else list(VARIANTS)


def _copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        raise FileExistsError(dst)
    shutil.copy2(src, dst)


BEAUTY_FILES = (
    "beauty_engine_v2.py",
    "presets/Shimmer.json",
    "presets/None.json",
    "models/face_landmarker.task",
)


def build(proxies: Path, beauty: Path, analysis: Path, out: Path) -> Path:
    """Assemble the package from the laptop's Proxies folder + the analysis files (never overwrites)."""
    if out.exists() and any(out.iterdir()):
        raise FileExistsError(f"{out} is not empty")
    for v in VIDEOS:
        src, dst = proxies / v.video_id, out / v.video_id
        if (got := sha256(src / "proxy.mp4")) != v.proxy_sha256:
            raise ValueError(f"{v.name}: proxy SHA-256 {got} is not the golden proxy")
        _copy(src / "proxy.mp4", dst / "proxy.mp4")
        clip = ["ffmpeg", "-v", "error", "-nostdin", "-n", "-i", str(src / "proxy.mp4"), "-t", str(CLIP_S),
                "-map", "0", "-c", "copy", str(dst / "proxy_60s.mp4")]  # fmt: skip
        subprocess.run(clip, check=True)  # noqa: S603
        for name in ANALYSIS_FILES:
            _copy(analysis / v.video_id / name, dst / name)
        for name in PROXY_FILES:
            _copy(src / name, dst / name)
        for d in ASSET_DIRS:
            for f in sorted((src / d).glob("*")) if (src / d).is_dir() else []:
                _copy(f, dst / d / f.name)
    for name in BEAUTY_FILES:
        _copy(beauty / name, out / "beauty" / name)
    files = sorted(p for p in out.rglob("*") if p.is_file())
    manifest = {
        "version": VERSION,
        "videos": [{"videoId": v.video_id, "name": v.name, "proxySha256": v.proxy_sha256} for v in VIDEOS],
        "files": {
            p.relative_to(out).as_posix(): {"sha256": sha256(p), "bytes": p.stat().st_size,
                                            "variants": variants_of(p.relative_to(out).as_posix())}
            for p in files
        },
    }  # fmt: skip
    (out / "golden.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    return out


def check(root: Path, variant: str) -> list[str]:
    """Problems with a fetched package (missing files, wrong SHA-256); empty = good."""
    manifest = json.loads((root / "golden.json").read_text(encoding="utf-8"))
    problems = []
    for rel, meta in manifest["files"].items():
        if variant not in meta["variants"]:
            continue
        p = root / rel
        if not p.is_file():
            problems.append(f"missing {rel}")
        elif p.stat().st_size != meta["bytes"] or sha256(p) != meta["sha256"]:
            problems.append(f"SHA-256 mismatch {rel}")
    return problems


def fetch(bucket: str, variant: str, dest: Path) -> None:
    """Download one variant with the gcloud CLI (credentials from the environment), then check it."""
    if variant not in VARIANTS:
        raise ValueError(f"variant must be one of {VARIANTS}")
    dest.mkdir(parents=True, exist_ok=True)
    cmd = ["gcloud", "storage", "rsync", "--recursive", f"gs://{bucket}/{VERSION}", str(dest)]
    if variant == "60s":
        cmd.append(r"--exclude=.*/proxy\.mp4$")
    subprocess.run(cmd, check=True)  # noqa: S603
    if problems := check(dest, variant):
        raise RuntimeError("golden package is incomplete:\n  " + "\n  ".join(problems))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m shree_evals.golden")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--proxies", type=Path, required=True)
    b.add_argument("--beauty", type=Path, required=True, help="the laptop's Workshop/tools/beauty folder")
    b.add_argument("--analysis", type=Path, required=True)
    b.add_argument("--out", type=Path, required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--bucket", required=True)
    f.add_argument("--variant", choices=VARIANTS, default="60s")
    f.add_argument("--dest", type=Path, default=Path(".golden"))
    c = sub.add_parser("check")
    c.add_argument("--root", type=Path, required=True)
    c.add_argument("--variant", choices=VARIANTS, default="60s")
    a = ap.parse_args(argv)
    if a.cmd == "build":
        print(build(a.proxies, a.beauty, a.analysis, a.out))
    elif a.cmd == "fetch":
        fetch(a.bucket, a.variant, a.dest)
    else:
        problems = check(a.root, a.variant)
        print("\n".join(problems) or "golden package OK")
        return 1 if problems else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
