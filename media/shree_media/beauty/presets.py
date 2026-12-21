"""Beauty presets (presets/<Name>.json in shree-library), with "extends" and overrides.

Ported from beauty_engine_v2.py: a preset may "extends" another and override any value; every
effect has "enabled" and "strength" 0-100; ``set`` overrides like "lipstick.strength=30".
"""

import copy
import hashlib
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

EFFECTS = ["skin_smoothing", "texture_preservation", "face_brightness", "skin_tone",
           "glow", "highlights", "shimmer", "blush", "lipstick", "lip_gloss",
           "eyeshadow", "eyeliner", "eyes", "eyebrows",
           "color_grade", "cinematic", "soft_light"]  # fmt: skip
FRAME_LOOKS = ("color_grade", "cinematic", "soft_light")


def deep_merge(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(a)
    for k, v in b.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_preset(
    name: str, preset_dir: str | Path, overrides: Sequence[str] = (), _seen: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """``name``: a preset name in ``preset_dir`` (e.g. "Shimmer") or a path to a JSON file."""
    path = (
        Path(name)
        if Path(name).suffix == ".json" and Path(name).exists()
        else Path(preset_dir) / f"{name}.json"
    )
    if not path.exists():
        raise FileNotFoundError(f"preset {name!r} not found in {preset_dir}")
    cfg: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    if cfg.get("extends"):
        if cfg["extends"] in _seen or cfg["extends"] == name:
            raise ValueError(f"preset loop at {name!r}")
        base = load_preset(cfg["extends"], preset_dir, (), _seen | {name})
        cfg = deep_merge(base, {k: v for k, v in cfg.items() if k != "extends"})
    for k in EFFECTS:
        cfg.setdefault(k, {"enabled": False, "strength": 0})
    cfg.setdefault("tracking", {"smoothing": 70, "hold_frames": 15, "min_confidence": 0.4})
    for ov in overrides:  # "lipstick.strength=30"
        key, val = ov.split("=", 1)
        parts = key.split(".")
        d = cfg
        for p in parts[:-1]:
            d = d.setdefault(p, {})
        try:
            value: Any = json.loads(val)
        except ValueError:
            value = val
        d[parts[-1]] = value
        if parts[-1] == "strength" and len(parts) == 2:
            cfg[parts[0]]["enabled"] = float(value) > 0
    return cfg


def preset_hash(cfg: dict[str, Any]) -> str:
    """Stable id of a resolved preset (chunks made with another preset are not reused)."""
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]


def amt(cfg: dict[str, Any], key: str) -> float:
    e = cfg.get(key) or {}
    if not e.get("enabled", False):
        return 0.0
    return max(0.0, min(100.0, float(e.get("strength", 0)))) / 100.0


def hex2bgr(h: str) -> np.ndarray:
    h = h.lstrip("#")
    return np.array([int(h[4:6], 16), int(h[2:4], 16), int(h[0:2], 16)], np.float32)


def needs_face(cfg: dict[str, Any]) -> bool:
    return any(amt(cfg, e) > 0 for e in EFFECTS if e not in FRAME_LOOKS)
