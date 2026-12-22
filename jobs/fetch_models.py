# ruff: noqa: E501  (URL + SHA-256 pairs read best on one line)
"""Download the models baked into the shree-media image and check every file's SHA-256.

Run only in the Dockerfile's ``models`` stage (``python fetch_models.py /models``); stdlib only.
A file whose hash does not match stops the build.
"""

import hashlib
import sys
import urllib.request
from pathlib import Path

# faster-whisper "medium" (CTranslate2, float16; loaded as int8), Systran/faster-whisper-medium at
# a fixed revision. MIT licence (OpenAI Whisper). These are the weights the golden Whisper data was
# made with: a re-quantized int8 copy gives different words, so do not swap them.
WHISPER_REV = "08e178d48790749d25932bbc082711ddcfdfbc4f"
HF = f"https://huggingface.co/Systran/faster-whisper-medium/resolve/{WHISPER_REV}"
# MediaPipe Face Landmarker (float16, v1), the model the laptop's beauty engine uses. Apache-2.0.
MP = "https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1"

FILES = {
    "whisper-medium/model.bin": (f"{HF}/model.bin", "9b45e1009dcc4ab601eff815b61d80e60ce3fd8c74c1a14f4a282258286b51ae"),
    "whisper-medium/config.json": (f"{HF}/config.json", "3622a2ddc41ec0e0fd4e68c13c6830f03b90c38d89aaad184de02c8c642cf807"),
    "whisper-medium/tokenizer.json": (f"{HF}/tokenizer.json", "fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab"),
    "whisper-medium/vocabulary.txt": (f"{HF}/vocabulary.txt", "34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913"),
    "face_landmarker.task": (f"{MP}/face_landmarker.task", "64184e229b263107bc2b804c6625db1341ff2bb731874b0bcc2fe6544e0bc9ff"),
}  # fmt: skip


def fetch(url: str, dst: Path, sha256: str) -> None:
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


def main(root: str) -> None:
    for rel, (url, sha256) in FILES.items():
        fetch(url, Path(root) / rel, sha256)


if __name__ == "__main__":
    main(sys.argv[1])
