"""Where the jobs find their models, and the SHA-256 check before one is used.

Pins live in ``shree_media/data/models.json``. Inside the shree-media image:

* the Face Landmarker is baked in at ``$SHREE_FACE_MODEL``;
* Whisper is NOT in the image: analyze-job mounts the library bucket's ``models/`` folder read-only
  at ``$SHREE_MODELS_DIR`` (Cloud Storage volume mount, M2-07), so the 1.5 GB model is read from
  Cloud Storage without a copy in the job's in-memory ``/tmp``.
"""

import hashlib
import json
import os
from importlib import resources
from pathlib import Path
from typing import Any

MODELS_DIR_ENV = "SHREE_MODELS_DIR"
DEFAULT_MODELS_DIR = "/mnt/models"


class ModelIntegrityError(RuntimeError):
    """A model file is missing or is not the pinned one."""


def pins() -> dict[str, Any]:
    data = json.loads(resources.files("shree_media.data").joinpath("models.json").read_text(encoding="utf-8"))
    return {k: v for k, v in data.items() if not k.startswith("_")}


def model_dir(name: str, root: str | Path | None = None) -> Path:
    """Folder of model ``name`` under the models root (``$SHREE_MODELS_DIR``, default /mnt/models)."""
    base = Path(root) if root is not None else Path(os.environ.get(MODELS_DIR_ENV, DEFAULT_MODELS_DIR))
    return base / pins()[name]["path"]


def mounted_dir(name: str, root: str | Path | None = None) -> Path:
    """``model_dir`` that must exist: a clear error when the library bucket is not mounted."""
    folder = model_dir(name, root)
    if not folder.is_dir():
        raise ModelIntegrityError(
            f"{name} model not found at {folder}: is the library bucket's models/ folder mounted at "
            f"${MODELS_DIR_ENV} (read-only Cloud Storage volume, M2-07)? Upload it once with "
            "scripts/models/publish_whisper.cmd."
        )
    return folder


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(8 << 20):
            h.update(chunk)
    return h.hexdigest()


def verify(name: str, folder: str | Path) -> None:
    """Check every pinned file of ``name`` in ``folder``; raise ModelIntegrityError on any mismatch."""
    folder = Path(folder)
    problems = []
    for rel, want in pins()[name]["files"].items():
        p = folder / rel
        if not p.is_file():
            problems.append(f"missing {p}")
        elif (got := _sha256(p)) != want:
            problems.append(f"{p}: SHA-256 {got}, pinned {want}")
    if problems:
        raise ModelIntegrityError(f"{name} model is not the pinned one:\n  " + "\n  ".join(problems))
