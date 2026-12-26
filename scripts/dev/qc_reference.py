# ruff: noqa: E501
"""DEV only (#25 part 2): run the final QC on an APPROVED reference edit, read-only, to compare the agreed
thresholds with what the approved videos measure.

    qc_reference.py gemini
    qc_reference.py cancer --original "<Cancer original .mov>"
    qc_reference.py VIDEO --reference EDIT.mp4 --original ORIGINAL.mov [--package DIR] [--face-model FILE]

Uses the approved v3 package from the repo's golden fixtures (``contracts/tests/fixtures/<video>/``:
plan_v3.json, effects-plan_v3.json: what the references were rendered from), the package's overlay
assets and the face landmarker from the Workshop. The original must have the fixture's SHA-256. Nothing
is written anywhere except the report: ``.qc-reference/qc-reference-<name>-<stamp>.json`` (+ stills)
in this repo folder (ignored by git). No cloud access.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "contracts" / "tests" / "fixtures"
WORKSHOP = Path(r"C:\SRC\SEEMA VIJAY\claude_Edited_videos\Workshop")
OPS = WORKSHOP / "Oprations"
GOLDEN_PACKAGE = OPS / "Golden" / "package_v1"
FACE_MODEL = GOLDEN_PACKAGE / "beauty" / "models" / "face_landmarker.task"
REFERENCES = {
    "gemini": ("fd8bc9bdad744be4b90b29f5220e784a",
               OPS / "Completed" / "fd8bc9bdad744be4b90b29f5220e784a_video-output-7BB60CEF-8361-4455-AB5B-B689AF1501AB-1_edited_v1.mp4",
               OPS / "Queue" / "fd8bc9bdad744be4b90b29f5220e784a_video-output-7BB60CEF-8361-4455-AB5B-B689AF1501AB-1.mov"),
    "cancer": ("806f84b81b9a403ba2d08a430cd56f2c",
               OPS / "Completed" / "806f84b81b9a403ba2d08a430cd56f2c_video-output-75773417-8219-4491-B4DE-27228D107DDC-1_edited_v1.mp4",
               None),
}  # fmt: skip


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(8 * 1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("video", help="gemini | cancer | a video id")
    ap.add_argument("--reference", type=Path)
    ap.add_argument("--original", type=Path)
    ap.add_argument("--package", type=Path, help="folder holding assets_v3/ (default: the golden package)")
    ap.add_argument("--face-model", type=Path, default=FACE_MODEL)
    ap.add_argument("--out", type=Path, default=ROOT / ".qc-reference")
    ap.add_argument("--skip-hash", action="store_true", help="do not check the original's SHA-256")
    a = ap.parse_args(argv)

    name = a.video.lower()
    video, reference, original = REFERENCES.get(name, (a.video, None, None))
    reference, original = a.reference or reference, a.original or original
    if reference is None or original is None:
        raise SystemExit("give --reference and --original (for cancer: --original, the original .mov)")
    fix = FIXTURES / video
    eff = json.loads((fix / "effects-plan_v3.json").read_text(encoding="utf-8"))
    plan = json.loads((fix / "plan_v3.json").read_text(encoding="utf-8"))
    want = json.loads((fix / "manifest.json").read_text(encoding="utf-8"))["sourceSha256"]
    for p in (reference, original):
        if not Path(p).is_file():
            raise SystemExit(f"not found: {p}")
    if not a.skip_hash:
        got = sha256(Path(original))
        if got != want:
            raise SystemExit(
                f"{original} is not this video's original (SHA-256 {got[:12]}..., expected {want[:12]}...)"
            )
    package = a.package or GOLDEN_PACKAGE / video

    def asset(file: str) -> Path | None:
        p = package / file
        return p if p.is_file() else None

    from shree_jobs.compare import verdict
    from shree_jobs.finalqc import check_final

    print(f"QC of the approved {name} reference (read-only): {reference}")
    out = check_final(Path(original), Path(reference), eff, plan, [], {}, face_model=a.face_model, asset=asset,
                      enforce_metrics=False)  # fmt: skip
    width = max(len(c.name) for c in out.checks)
    for c in out.checks:
        print(f"{c.status:5} {c.name:{width}}  {c.detail}")
    a.out.mkdir(parents=True, exist_ok=True)
    stem = a.out / f"qc-reference-{name}-{datetime.now(UTC).strftime('%Y%m%d-%H%M')}"
    report = {"video": video, "name": name, "reference": str(reference), "original": str(original),
              "package": "contracts/tests/fixtures (v3)", "result": verdict(out.checks),
              "checks": [c.__dict__ for c in out.checks], "metrics": out.metrics, "stills": out.stills,
              "joins": out.joins}  # fmt: skip
    Path(f"{stem}.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str), encoding="utf-8"
    )
    if out.sheet is not None:
        import cv2

        cv2.imwrite(f"{stem}_stills.jpg", out.sheet, [cv2.IMWRITE_JPEG_QUALITY, 92])
    print(f"report: {stem}.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
