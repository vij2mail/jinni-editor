"""Compare an assets package (5-assets) with the approved edit of the same recording.

Used to validate assets-job in DEV on the golden videos: same standard as the golden tests in
media/tests/test_plan_golden.py, but on what the jobs produced in the cloud from scratch (their own
pauses, transcript, alignment and section detection). Every check is PASS, WARN (small, explainable
difference) or FAIL.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from shree_jobs import library

FPS = 30.0
FRAME = 1 / FPS


@dataclass(frozen=True)
class Check:
    name: str
    status: str  # PASS | WARN | FAIL
    detail: str


def _frames(dt: float) -> float:
    return abs(dt) * FPS


def _graded(name: str, worst_frames: float, ok: float, warn: float, what: str) -> Check:
    status = "PASS" if worst_frames <= ok + 1e-6 else "WARN" if worst_frames <= warn + 1e-6 else "FAIL"
    return Check(name, status, f"{what}; largest difference {worst_frames:.1f} frame(s)")


def _approved_clip(library_file: str) -> str:
    parts = library_file.replace("\\", "/").split("/")
    return library.broll_object(parts[-3], parts[-2], parts[-1])


def _effect_free(effects: dict[str, Any]) -> list[tuple[float, float, str]]:
    return [(s["start"], s["end"], s["label"]) for s in effects.get("effects_free_sections", [])]


def compare(
    ours_effects: dict[str, Any],
    ours_plan: dict[str, Any],
    approved_effects: dict[str, Any],
    approved_plan: dict[str, Any],
    *,
    srt: str,
    validation: dict[str, Any],
    approved_pro: dict[str, Any] | None = None,
) -> list[Check]:
    checks: list[Check] = []

    # 1. cut: keep ranges
    ours_k = [(k["start"], k["end"]) for k in ours_plan["keepRanges"]]
    gold_k = [(k["start"], k["end"]) for k in approved_plan["keepRanges"]]
    if len(ours_k) != len(gold_k):
        checks.append(Check("keep ranges", "FAIL", f"{len(ours_k)} ranges, approved {len(gold_k)}"))
    else:
        worst = max(
            max(_frames(a - c), _frames(b - d)) for (a, b), (c, d) in zip(ours_k, gold_k, strict=True)
        )
        checks.append(_graded("keep ranges", worst, 1, 5, f"{len(ours_k)} ranges as approved"))

    # 2. effect-free sections, found frame-exactly
    ours_p, gold_p = _effect_free(ours_effects), _effect_free(approved_effects)
    if len(ours_p) != len(gold_p):
        checks.append(Check("effect-free sections", "FAIL", f"{len(ours_p)} found, approved {len(gold_p)}"))
    else:
        worst = max(
            (
                max(_frames(a - c), _frames(b - d))
                for (a, b, _), (c, d, _) in zip(ours_p, gold_p, strict=True)
            ),
            default=0.0,
        )
        labels = ", ".join(lbl.split(" (")[0] for _, _, lbl in gold_p)
        checks.append(_graded("effect-free sections", worst, 1, 1, labels))
    free = ours_p
    on_screen = [(b["source_start"], b["source_end"], b["file"]) for b in ours_effects.get("broll", [])]
    on_screen += [(g["source_start"], g["source_end"], g["file"]) for g in ours_effects.get("graphics", [])]
    inside = [f for a, b, f in on_screen for c, d, _ in free if a < d - 1e-6 and b > c + 1e-6]
    checks.append(
        Check(
            "nothing over effect-free sections",
            "FAIL" if inside else "PASS",
            ", ".join(inside) or f"{len(on_screen)} overlays and B-roll clear of them",
        )
    )

    # 3. Shimmer
    ob, gb = ours_effects["beauty"], approved_effects["beauty"]
    params = {k: v for k, v in ob["parameters"].items() if k in gb["parameters"]}
    same = ob.get("preset") == "Shimmer" and params == gb["parameters"]
    checks.append(
        Check(
            "Shimmer preset and settings",
            "PASS" if same else "FAIL",
            "approved settings" if same else f"preset {ob.get('preset')}, settings differ",
        )
    )
    if len(ob["ranges"]) == len(gb["ranges"]):
        worst = max(
            max(_frames(a - c), _frames(b - d))
            for (a, b), (c, d) in zip(ob["ranges"], gb["ranges"], strict=True)
        )
        checks.append(_graded("Shimmer on the reading only", worst, 1, 1, "Shimmer ranges"))
    else:
        checks.append(
            Check(
                "Shimmer on the reading only",
                "FAIL",
                f"{len(ob['ranges'])} ranges, approved {len(gb['ranges'])}",
            )
        )

    # 4. narration-synchronized B-roll
    ours_b, gold_b = ours_effects.get("broll", []), approved_effects.get("broll", [])
    if len(ours_b) != len(gold_b):
        checks.append(Check("B-roll moments", "FAIL", f"{len(ours_b)} clips, approved {len(gold_b)}"))
    else:
        start = max(
            _frames(o["source_start"] - g["source_start"]) for o, g in zip(ours_b, gold_b, strict=True)
        )
        end = max(_frames(o["source_end"] - g["source_end"]) for o, g in zip(ours_b, gold_b, strict=True))
        late = [o["file"] for o in ours_b if o["source_end"] > o["sentence_end"] + 1e-6]
        clips = [
            o["file"]
            for o, g in zip(ours_b, gold_b, strict=True)
            if o["library_file"] != _approved_clip(g["library_file"]) or o["emotion"] != g["emotion"]
        ]
        checks.append(_graded("B-roll starts with the phrase", start, 1, 1, f"{len(ours_b)} clips"))
        checks.append(
            _graded("B-roll ends with the sentence", end, 5, 10, "fade-out at or before the sentence end")
        )
        checks.append(
            Check(
                "B-roll never runs past its sentence", "FAIL" if late else "PASS", ", ".join(late) or "none"
            )
        )
        checks.append(
            Check("B-roll clips and emotions", "FAIL" if clips else "PASS", ", ".join(clips) or "as approved")
        )
    skipped = validation.get("skipped_broll", [])
    checks.append(
        Check("B-roll moments skipped", "WARN" if skipped else "PASS", "; ".join(map(str, skipped)) or "none")
    )

    # 5. info cards, panel, subscribe
    def of(effects: dict[str, Any], kind: str) -> list[dict[str, Any]]:
        return [g for g in effects.get("graphics", []) if g["type"] == kind]

    oc, gc = of(ours_effects, "info_card"), of(approved_effects, "info_card")
    if len(oc) != len(gc):
        checks.append(Check("info cards", "FAIL", f"{len(oc)} cards, approved {len(gc)}"))
    else:
        text = [o["text"]["title"] for o, g in zip(oc, gc, strict=True) if o["text"] != g["text"]]
        place = [
            o["text"]["title"]
            for o, g in zip(oc, gc, strict=True)
            if (o["x"], o["y"], o["duration"]) != (g["x"], g["y"], g["duration"])
        ]
        worst = max(
            (_frames(o["source_start"] - g["source_start"]) for o, g in zip(oc, gc, strict=True)), default=0
        )
        checks.append(
            Check(
                "info card text",
                "FAIL" if text else "PASS",
                ", ".join(text) or f"{len(oc)} cards as approved",
            )
        )
        checks.append(
            Check(
                "info card place and length", "FAIL" if place else "PASS", ", ".join(place) or "as approved"
            )
        )
        checks.append(_graded("info card timing", worst, 1, 1, "card starts"))
    for kind, label in (("sun_sign_panel", "sun-sign panel"), ("subscribe_button", "subscribe button")):
        o, g = of(ours_effects, kind), of(approved_effects, kind)
        if len(o) != len(g):
            checks.append(Check(label, "FAIL", f"{len(o)}, approved {len(g)}"))
        elif o:
            checks.append(_graded(label, _frames(o[0]["source_start"] - g[0]["source_start"]), 1, 1, "start"))

    # 6. pro (virtual cameras, keyword text), when the approved pro plan exists
    pro = ours_effects.get("pro")
    if approved_pro is not None and pro is not None:
        gp = approved_pro["pro"]
        share = max(abs(pro["camera"]["share"].get(c, 0) - s) for c, s in gp["camera"]["share"].items())
        checks.append(
            Check(
                "virtual camera shares",
                "PASS" if share <= 0.02 else "WARN",
                f"largest difference {share:.3f}",
            )
        )
        kw = [(k["pre"], k["word"]) for k in pro["keyword_text"]["items"]]
        gkw = [(k["pre"], k["word"]) for k in gp["keyword_text"]["items"]]
        checks.append(
            Check(
                "keyword text (spoken months/years)",
                "PASS" if kw == gkw else "WARN",
                f"{len(kw)} items" + ("" if kw == gkw else f", approved {len(gkw)}"),
            )
        )

    # 7. subtitles and files
    cues = srt.count(" --> ")
    checks.append(Check("subtitles", "PASS" if 300 <= cues <= 400 else "WARN", f"{cues} cues"))
    checks.append(
        Check(
            "asset files",
            "PASS" if validation.get("files") else "FAIL",
            f"{len(validation.get('files', []))} files, present and long enough (job check)",
        )
    )
    return checks


def verdict(checks: list[Check]) -> str:
    if any(c.status == "FAIL" for c in checks):
        return "FAIL"
    return "WARN" if any(c.status == "WARN" for c in checks) else "PASS"
