"""Fetch the pinned models, and publish Whisper to the library bucket. Stdlib only.

    python jobs/fetch_models.py fetch face-landmarker /models          # Dockerfile (baked in)
    python jobs/fetch_models.py fetch whisper-medium /tmp/models       # CI: model for the smoke test
    python jobs/fetch_models.py publish whisper-medium --bucket B      # once per project (Vijay)

Pins (URLs, SHA-256s, bucket path): media/shree_media/data/models.json. ``fetch`` writes
``<dest>/<path>/<file>`` and stops on any hash mismatch. ``publish`` fetches into a temporary folder
and copies each file to ``gs://<bucket>/models/<path>/`` with ``if-generation-match: 0`` (never
overwrites); a file already there with the same MD5 is skipped, a different one is an error.
"""

import argparse
import base64
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

PINS = Path(__file__).resolve().parents[1] / "media" / "shree_media" / "data" / "models.json"


def load_pins(path: Path = PINS) -> dict:
    return {k: v for k, v in json.loads(path.read_text(encoding="utf-8")).items() if not k.startswith("_")}


def _download(url: str, dst: Path, sha256: str) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=120) as r, dst.open("wb") as f:  # noqa: S310 (pinned https URLs)
        while chunk := r.read(1 << 20):
            h.update(chunk)
            f.write(chunk)
    if h.hexdigest() != sha256:
        dst.unlink()
        raise SystemExit(f"SHA-256 mismatch for {url}: got {h.hexdigest()}, expected {sha256}")
    print(f"{dst} ok ({dst.stat().st_size} bytes)")


def fetch(name: str, dest: Path, pins: dict | None = None) -> Path:
    m = (pins or load_pins())[name]
    folder = dest / m["path"]
    for rel, sha256 in m["files"].items():
        _download(f"{m['source']}/{rel}", folder / rel, sha256)
    return folder


def _md5_b64(path: Path) -> str:
    h = hashlib.md5()  # noqa: S324 (compared with the MD5 Cloud Storage keeps, not for security)
    with path.open("rb") as f:
        while chunk := f.read(8 << 20):
            h.update(chunk)
    return base64.b64encode(h.digest()).decode()


def _gcloud() -> str:
    exe = shutil.which("gcloud")  # gcloud.cmd on Windows
    if exe is None:
        raise SystemExit("gcloud not found on PATH")
    return exe


def publish(name: str, bucket: str) -> None:
    gcloud, m = _gcloud(), load_pins()[name]
    with tempfile.TemporaryDirectory() as tmp:
        folder = fetch(name, Path(tmp))
        for rel in m["files"]:
            local, url = folder / rel, f"gs://{bucket}/models/{m['path']}/{rel}"
            got = subprocess.run([gcloud, "storage", "objects", "describe", url, "--format=value(md5_hash)"],  # noqa: S603
                                 capture_output=True, text=True, check=False)  # fmt: skip
            if got.returncode == 0:
                if got.stdout.strip() != _md5_b64(local):
                    raise SystemExit(f"{url} exists with different content - not overwriting")
                print(f"{url} already there (same MD5), skipped")
                continue
            subprocess.run([gcloud, "storage", "cp", "--if-generation-match=0", str(local), url], check=True)  # noqa: S603
            print(f"{url} uploaded")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="fetch_models.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("name")
    f.add_argument("dest", type=Path)
    p = sub.add_parser("publish")
    p.add_argument("name")
    p.add_argument("--bucket", required=True, help="e.g. jinni-editor-dev-shree-library")
    a = ap.parse_args(argv)
    if a.cmd == "fetch":
        fetch(a.name, a.dest)
    else:
        publish(a.name, a.bucket)
    return 0


if __name__ == "__main__":
    sys.exit(main())
