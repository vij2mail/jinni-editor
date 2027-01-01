"""Check an assets package (5-assets) of a FRESH recording, one with no approved edit to compare with.

``shree_jobs.compare`` measures a golden video against its approved edit. A new recording has none, so
this checks the package against the channel's editing rules instead (CLAUDE.md, "Editing rules the code
must keep"), using only the run's own decisions, analysis and outputs. Nothing is taken from another
video's edit except the channel-wide approved Shimmer settings, which are the same for every video.

Every check is PASS, WARN (allowed, but a person should look) or FAIL (a rule is broken). The cut's
audio (no narration clipped, joins in quiet audio) is checked separately by ``shree_jobs.cutcheck``
(``dev_run verify-cut``), on the run's original-recording audio.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Sequence
from typing import Any

from shree_contracts import EditDecisions

from shree_jobs.compare import Check

FPS = 30.0
FRAME = 1 / FPS
EPS = 1e-3
MIN_BROLL_S = 2.0
BROLL_FADE_S = 0.5
SENTENCE_PAUSE_S = 0.25  # cuts and camera changes only inside pauses at least this long
#: the director cuts 0.10 s before the next phrase starts (inside the pause), so a shot after a held
#: card-drawing span may begin up to that much (plus frame rounding) before the span ends
DIRECTOR_LEAD_S = 0.10
CARD_RIGHT, CARD_BOTTOM = 1910, 1010
#: virtual camera scales (CLAUDE.md): A/B/C on 1080p; 115/125 % only for 4K
CAMERA_SCALES_1080 = {"A": 1.0, "B": 1.1, "C": 1.18}
MONTHS = {
    "JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE", "JULY",
    "AUGUST", "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER",
}  # fmt: skip
SUBTITLE_COVERAGE_WARN = 0.98  # share of the kept reading's words that must appear in the subtitles

Span = tuple[float, float]


def _overlap(a: float, b: float, c: float, d: float) -> bool:
    return a < d - EPS and b > c + EPS


def _on_frame(t: float, fps: float) -> bool:
    return abs(t * fps - round(t * fps)) < 0.01


def _inside_one(a: float, b: float, keeps: Sequence[Span]) -> bool:
    return any(k0 - EPS <= a and b <= k1 + EPS for k0, k1 in keeps)


def _fmt(spans: Sequence[Any], n: int = 6) -> str:
    s = ", ".join(map(str, spans[:n]))
    return s + (f" (+{len(spans) - n} more)" if len(spans) > n else "")


def _srt_cues(srt: str) -> list[tuple[float, float, str]]:
    def t(x: str) -> float:
        h, m, rest = x.strip().split(":")
        s, ms = rest.split(",")
        return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000

    cues = []
    for block in re.split(r"\n\s*\n", srt.strip()):
        lines = block.strip().splitlines()
        if len(lines) >= 3 and " --> " in lines[1]:
            a, b = lines[1].split(" --> ")
            cues.append((t(a), t(b), " ".join(lines[2:])))
    return cues


def check(
    effects: dict[str, Any],
    plan: dict[str, Any],
    decisions: EditDecisions,
    *,
    srt: str,
    validation: dict[str, Any],
    pauses: Sequence[Span],
    words: Sequence[tuple[str, float, float]],
    approved_shimmer: dict[str, Any],
) -> list[Check]:
    """``pauses``: the run's pauses.json (-35 dB, >= 0.18 s); ``words``: (text, start, end) of words.json."""
    checks: list[Check] = []
    fps = float(effects.get("fps", FPS))
    duration = float(effects["timeline"]["source_duration"])
    keeps = [(float(k["start"]), float(k["end"])) for k in plan["keepRanges"]]
    free = [(s["start"], s["end"], s["label"]) for s in effects.get("effects_free_sections", [])]
    labels = " ".join(lbl for _, _, lbl in free).lower()

    # 1. the cut itself
    bad = []
    for i, (a, b) in enumerate(keeps):
        if b <= a or not (_on_frame(a, fps) or a == 0) or not (_on_frame(b, fps) or abs(b - duration) < EPS):
            bad.append(f"keep[{i}] {a}-{b}")
        if i and a < keeps[i - 1][1] - EPS:
            bad.append(f"keep[{i}] overlaps keep[{i - 1}]")
    if keeps and (keeps[0][0] > EPS or abs(keeps[-1][1] - duration) > EPS):
        bad.append("the cut must start at 0 and end at the end of the recording")
    kept = sum(b - a for a, b in keeps)
    if abs(kept - float(effects["timeline"]["edited_duration"])) > 2 * FRAME:
        bad.append(f"edited duration {effects['timeline']['edited_duration']} != kept {kept:.3f}")
    checks.append(
        Check(
            "keep ranges well-formed",
            "FAIL" if bad else "PASS",
            _fmt(bad)
            or f"{len(keeps)} ranges on frame boundaries; {duration - kept:.1f} s removed of {duration:.1f} s",  # noqa: E501
        )
    )

    # 2. protected sections never cut, retakes always cut
    protected = [(p["start"], p["end"], p["label"]) for p in effects.get("protected_sections", [])]
    drawing = [(d.start, d.end) for d in decisions.card_drawing]
    cut_into = [f"{lbl} {a}-{b}" for a, b, lbl in protected if not _inside_one(a + FRAME, b - FRAME, keeps)]
    missing = [f"card drawing {a}-{b}" for a, b in drawing if not any(
        abs(a - p0) < EPS and abs(b - p1) < EPS for p0, p1, _ in protected)]  # fmt: skip
    checks.append(
        Check(
            "protected sections kept in full",
            "FAIL" if cut_into or missing else "PASS",
            _fmt(cut_into + missing)
            or f"opening, end card and {len(drawing)} card-drawing spans (natural pauses kept)",
        )
    )
    # silence removal off (default): the timeline is the original's except confirmed retakes
    removed: list[Span] = []
    t = 0.0
    for a, b2 in keeps:
        if a - t > FRAME / 2:
            removed.append((t, a))
        t = b2
    if duration - t > FRAME / 2:
        removed.append((t, duration))
    retakes = [(r.start, r.end) for r in decisions.retakes]
    policy = validation.get("silence_removal")
    gone = sum(b2 - a for a, b2 in removed)
    if policy == "off":
        tol = FRAME + EPS
        extra = [f"{a:.2f}-{b2:.2f}" for a, b2 in removed
                 if not any(r0 - tol <= a and b2 <= r1 + tol for r0, r1 in retakes)]  # fmt: skip
        checks.append(
            Check(
                "only confirmed retakes removed",
                "FAIL" if extra else "PASS",
                f"cut outside a retake: {_fmt(extra)}"
                if extra
                else f"silence removal off; {len(removed)} cut(s), {gone:.2f} s, all confirmed retakes",
            )
        )
    else:
        # not recorded (a package from before the policy) or switched on by the job env: never silent
        why = (
            "switched on (SHREE_SILENCE_REMOVAL=on, owner decision only)"
            if policy == "on"
            else "not recorded in validation.json"
        )
        checks.append(
            Check("only confirmed retakes removed", "WARN",
                  f"silence removal {why}: {gone:.1f} s removed, {len(removed)} cut(s); the policy is off")
        )  # fmt: skip
    kept_retakes = [f"{r.start}-{r.end}" for r in decisions.retakes
                    if any(_overlap(r.start + FRAME, r.end - FRAME, a, b) for a, b in keeps)]  # fmt: skip
    checks.append(
        Check(
            "retakes removed (last take kept)",
            "FAIL" if kept_retakes else "PASS",
            _fmt(kept_retakes) or f"{len(decisions.retakes)} retake(s) in the decisions, all cut",
        )
    )

    # 3. effect-free sections: found, and nothing drawn over them
    need = ("intro", "welcome", "disclaimer", "thank you")
    absent = [n for n in need if n not in labels]
    checks.append(
        Check(
            "effect-free sections found",
            "FAIL" if absent else "PASS",
            f"missing: {', '.join(absent)}" if absent else ", ".join(f"{lbl} {a}-{b}" for a, b, lbl in free),
        )
    )
    pro = effects.get("pro") or {}
    on_screen = [(b["source_start"], b["source_end"], b["file"]) for b in effects.get("broll", [])]
    on_screen += [(g["source_start"], g["source_end"], g["file"]) for g in effects.get("graphics", [])]
    kw_items = (pro.get("keyword_text") or {}).get("items", [])
    on_screen += [(k["source_start"], k["source_end"], k["id"]) for k in kw_items]
    layered = [(a, b, f"beauty {a}-{b}") for a, b in effects["beauty"]["ranges"]]
    for s in effects.get("static_layers", []):
        layered += [(a, b, f"{s['id']} {a}-{b}") for a, b in s["ranges"]]
    if (pro.get("camera") or {}).get("enabled"):
        layered += [(a, b, f"camera range {a}-{b}") for a, b in [pro["camera"]["range"]]]
    inside = [f for a, b, f in on_screen + layered for c, d, _ in free if _overlap(a, b, c, d)]
    checks.append(
        Check(
            "nothing over effect-free sections",
            "FAIL" if inside else "PASS",
            _fmt(inside) or f"{len(on_screen)} overlays/B-roll, Shimmer, branding and cameras clear of them",
        )
    )

    # 4. Shimmer: approved settings, reading only
    b = effects["beauty"]
    params = {k: v for k, v in b["parameters"].items() if k in approved_shimmer}
    same = b.get("preset") == "Shimmer" and params == approved_shimmer
    checks.append(
        Check(
            "Shimmer preset and settings",
            "PASS" if same else "FAIL",
            "approved channel settings" if same else f"preset {b.get('preset')}, settings differ",
        )
    )
    reading = next(((a, b2) for a, b2, lbl in free if "disclaimer" in lbl.lower()), (0.0, 0.0))[1]
    end_card = next((a for a, _, lbl in free if "thank you" in lbl.lower()), duration)
    rng = b["ranges"]
    ok = (
        len(rng) == 1 and abs(rng[0][0] - reading) < FRAME / 2 and abs(rng[0][1] - (end_card - FRAME)) < FRAME
    )
    checks.append(
        Check(
            "Shimmer on the reading only",
            "PASS" if ok else "FAIL",
            f"{rng} (reading {reading}-{end_card})",
        )
    )

    # 5. narration-synchronized B-roll
    broll = effects.get("broll", [])
    problems: list[str] = []
    for c in broll:
        a, e, f = c["source_start"], c["source_end"], c["file"]
        d = min(decisions.broll, key=lambda x: abs(x.phrase_start - a), default=None)
        if d is None or abs(a - d.phrase_start) > FRAME / 2 + EPS:  # starts with its phrase, on a frame
            problems.append(f"{f}: starts at {a}, not at a decided phrase start")
            d = None
        if e > c["sentence_end"] + EPS:
            problems.append(f"{f}: runs past its sentence ({e} > {c['sentence_end']})")
        if e - a < MIN_BROLL_S - EPS:
            problems.append(f"{f}: only {e - a:.2f} s")
        if d is not None and e - a > d.clip_duration + EPS:
            problems.append(f"{f}: {e - a:.2f} s, longer than its clip ({d.clip_duration} s)")
        if not _inside_one(a, e, keeps):
            problems.append(f"{f}: crosses a cut")
        if c.get("audio") != "muted" or abs(float(c.get("fade", 0)) - BROLL_FADE_S) > EPS:
            problems.append(f"{f}: must be muted with {BROLL_FADE_S} s fades")
    for x, y in itertools.pairwise(broll):
        if _overlap(x["source_start"], x["source_end"], y["source_start"], y["source_end"]):
            problems.append(f"{x['file']} overlaps {y['file']}")
    checks.append(
        Check(
            "B-roll narration-synchronized",
            "FAIL" if problems else "PASS",
            _fmt(problems)
            or f"{len(broll)} clips start with their phrase and fade out by their sentence end, muted",
        )
    )
    covering = [f"{c['file']} over card handling {a}-{e}" for c in broll for a, e in drawing
                if _overlap(c["source_start"], c["source_end"], a, e)]  # fmt: skip
    checks.append(
        Check(
            "B-roll never covers card drawing/handling",
            "FAIL" if covering else "PASS",
            _fmt(covering) or f"{len(drawing)} card spans (selection, reveal, display) always show her",
        )
    )
    # card-drawing gate (owner decision Dec 31, 2026): overlays only where the timing is confirmed
    confirmed = decisions.card_drawing_confirmed
    graphics = effects.get("graphics", [])
    cards = [g for g in graphics if g["type"] == "info_card"]
    if confirmed:
        who = f" (review {decisions.card_drawing_review})" if decisions.card_drawing_review else ""
        checks.append(Check("card-drawing timing confirmed", "PASS",
                            f"{len(drawing)} span(s) confirmed by a person{who}"))  # fmt: skip
    else:
        placed_anyway = [c["file"] for c in broll] + [g["id"] for g in cards]
        checks.append(
            Check(
                "card-drawing timing confirmed",
                "FAIL" if placed_anyway else "WARN",
                f"unverified, yet overlays placed: {_fmt(placed_anyway)}"
                if placed_anyway
                else "overlays disabled: card-drawing timing unverified (no B-roll, no info cards); "
                "confirm the spans in review-ui (Card drawing) and reprocess from the decisions to get them",
            )
        )
    skipped = validation.get("skipped_broll", [])
    placed = len(broll) == len(decisions.broll) and not skipped
    checks.append(
        Check(
            "B-roll moments placed",
            "PASS" if placed else "WARN",
            f"{len(broll)} of {len(decisions.broll)} placed"
            + (f"; skipped: {'; '.join(skipped)}" if skipped else ""),
        )
    )
    wrong = [c["library_file"] for c in broll
             if not c["library_file"].startswith(f"broll/{c['emotion']}/")]  # fmt: skip
    clips = [c["library_file"] for c in broll]
    twice = sorted({x for x in clips if clips.count(x) > 1})
    checks.append(
        Check(
            "B-roll clips match their emotion",
            "FAIL" if wrong else "WARN" if twice else "PASS",
            (f"emotion folder differs: {_fmt(wrong)}" if wrong else "")
            + (f"clip used more than once: {_fmt(twice)}" if twice else "")
            or f"{len(set(clips))} different library clips, each from its emotion folder",
        )
    )

    # 6. info cards, sun-sign panel, subscribe button
    card_bad = [
        g["text"]["title"] for g in cards
        if (g["x"] + g["width"], g["y"] + g["height"]) != (CARD_RIGHT, CARD_BOTTOM)
        or not 6 - EPS <= g["duration"] <= 12 + EPS
        or g["x"] < 0
    ]  # fmt: skip
    skipped_cards = validation.get("skipped_cards", [])
    want_cards = len(decisions.cards) - len(skipped_cards) if confirmed else 0
    if len(cards) != want_cards:
        card_bad.append(f"{len(cards)} cards, decisions have {len(decisions.cards)}"
                        + (f" ({len(skipped_cards)} skipped)" if skipped_cards else ""))  # fmt: skip
    clash = [
        f"{x['id']}/{y['id']}"
        for i, x in enumerate(graphics) for y in graphics[i + 1:]
        if _overlap(x["source_start"], x["source_end"], y["source_start"], y["source_end"])
        and _overlap(x["x"], x["x"] + x["width"], y["x"], y["x"] + y["width"])
        and _overlap(x["y"], x["y"] + x["height"], y["y"], y["y"] + y["height"])
    ]  # fmt: skip
    checks.append(
        Check(
            "info cards placed",
            "FAIL" if card_bad or clash else "PASS",
            _fmt(card_bad + [f"overlap on screen: {c}" for c in clash])
            or f"{len(cards)} cards anchored bottom-right, 6-12 s each, none on top of another overlay",
        )
    )
    if skipped_cards and confirmed:
        checks.append(Check("info cards skipped", "WARN", "; ".join(skipped_cards)))
    during = [f"{g['text']['title']} over card drawing {a}-{e}" for g in cards for a, e in drawing
              if _overlap(g["source_start"], g["source_end"], a, e)]  # fmt: skip
    enforced = bool(validation.get("cards_clear_of_card_drawing"))  # assets-job's builder keeps them apart
    checks.append(
        Check(
            "info cards never during card drawing",
            ("FAIL" if enforced else "WARN") if during else "PASS",
            (_fmt(during) + ("" if enforced else " (package from before the rule)")) if during
            else f"{len(cards)} card(s) clear of {len(drawing)} card-drawing span(s)",
        )
    )  # fmt: skip
    anchor = (pro.get("camera") or {}).get("anchor") or {}
    face_right = None
    if anchor.get("samples") and anchor.get("chin_y") and anchor.get("forehead_y"):
        face_right = anchor["x"] + 0.75 * (anchor["chin_y"] - anchor["forehead_y"])
    widest = min(cards, key=lambda g: g["x"], default=None)
    if widest is None:
        checks.append(Check("info cards clear of her face", "PASS", "no cards"))
    elif face_right is None:
        checks.append(
            Check(
                "info cards clear of her face",
                "PASS" if widest["x"] >= 960 or min(g["y"] for g in cards) >= 540 else "WARN",
                f"no face anchor in this plan; widest card {widest['text']['title']!r} "
                f"starts at x={widest['x']}, "
                f"cards start at y>={min(g['y'] for g in cards)} (lower half of the frame, below her face)",
            )
        )
    else:
        over = [g["text"]["title"] for g in cards if g["x"] < face_right and g["y"] < anchor["chin_y"]]
        checks.append(
            Check(
                "info cards clear of her face",
                "WARN" if over else "PASS",
                f"face ~x<{face_right:.0f}, y<{anchor['chin_y']:.0f}; "
                + (f"cards reaching it: {_fmt(over)}" if over else "every card below or right of it"),
            )
        )
    over_broll = [
        f"{g['text']['title']} / {c['file']}" for g in cards for c in broll
        if _overlap(g["source_start"], g["source_end"], c["source_start"], c["source_end"])
    ]  # fmt: skip
    checks.append(
        Check(
            "info cards over B-roll",
            "PASS",
            f"{len(over_broll)} (allowed, as in the approved edits): {_fmt(over_broll)}"
            if over_broll
            else "none",
        )
    )
    panels = [g for g in graphics if g["type"] == "sun_sign_panel"]
    want = decisions.sign_panel
    panel_ok = (want is None and not panels) or (
        want is not None
        and len(panels) == 1
        and (panels[0].get("panel") or {}).get("sign", want.sign) == want.sign
    )
    panel_text = (panels[0].get("panel") or {}) if panels else {}
    checks.append(
        Check(
            "sun-sign panel",
            "PASS" if panel_ok else "FAIL",
            f"{panel_text.get('title', panels[0]['id'])} ({panel_text.get('sign', '?')}) "
            f"at {panels[0]['source_start']} s"
            if panels
            else "none",
        )
    )
    subs = [g for g in graphics if g["type"] == "subscribe_button"]
    sub_ok = (decisions.subscribe_at is None) == (not subs)
    checks.append(
        Check(
            "subscribe button",
            "PASS" if sub_ok else "FAIL",
            f"{subs[0]['source_start']}-{subs[0]['source_end']} s" if subs else "none",
        )
    )

    # 7. virtual cameras and keyword text (the pro block)
    cam = pro.get("camera") or {}
    if pro and not cam.get("enabled"):
        zoomed = [s for s in cam.get("shots", []) if max(s.get("zoom_from", 1), s.get("zoom_to", 1)) > 1.0005]
        checks.append(
            Check(
                "virtual cameras",
                "FAIL" if zoomed else "PASS",
                "off: original framing, no digital zoom "
                f"({validation.get('framing', 'no cameras in the plan')})"
                if not zoomed
                else f"cameras off but {len(zoomed)} shots still zoom",
            )
        )
    if cam.get("enabled"):
        scales = cam.get("scales", {})
        is_1080 = int(effects.get("height", 1080)) <= 1080
        scale_ok = not is_1080 or all(
            abs(scales.get(k, -1) - v) < 1e-6 for k, v in CAMERA_SCALES_1080.items()
        )
        shots = cam.get("shots", [])
        breaks = [(a, b) for a, b in pauses if b - a >= SENTENCE_PAUSE_S - EPS]
        joins = [b for _, b in keeps[:-1]] + [a for a, _ in keeps[1:]]
        in_speech = []
        for x, y in itertools.pairwise(shots):
            if x["camera"] == y["camera"]:
                continue
            t = y["start"]
            if not (any(a - 2 * FRAME <= t <= b + 2 * FRAME for a, b in breaks)
                    or any(abs(t - j) <= FRAME + EPS for j in joins)):  # fmt: skip
                in_speech.append(round(t, 3))
        not_wide = sorted({
            round(s["start"], 2) for s in shots for a, b in drawing
            if _overlap(s["start"], s["end"], a, b - DIRECTOR_LEAD_S - FRAME) and s["camera"] != "A"
        })  # fmt: skip
        greeting = shots[0]["camera"] if shots else "A"
        cam_problems = (
            ([] if scale_ok else [f"scales {scales} (1080p allows {CAMERA_SCALES_1080})"])
            + [f"camera change in speech at {_fmt(in_speech)}"] * bool(in_speech)
            + [f"zoomed during card drawing at {_fmt(not_wide)}"] * bool(not_wide)
            + ([] if greeting == "A" else [f"greeting shot is {greeting}, not wide"])
        )
        checks.append(
            Check(
                "virtual cameras",
                "FAIL" if cam_problems else "PASS",
                _fmt(cam_problems)
                or f"{len(shots)} shots, share {cam.get('share')}; changes only in pauses or at cuts; "
                "greeting and card drawing wide",
            )
        )
        if not anchor.get("samples"):
            checks.append(
                Check(
                    "virtual camera eye anchor",
                    "WARN",
                    f"no eye anchor measured: B/C crops zoom about the default point "
                    f"({anchor.get('x')}, {anchor.get('y')}), not her eyes; at 118 % a point d px away "
                    "shifts by 0.18*d px. Check the zoomed shots in the quality samples",
                )
            )
    kw_bad = [
        k["word"] for k in kw_items if not (k["word"].upper() in MONTHS or re.fullmatch(r"20\d\d", k["word"]))
    ]
    kw_clash = [
        k["id"] for k in kw_items for g in [*graphics, *broll]
        if _overlap(k["source_start"], k["source_end"], g["source_start"], g["source_end"])
    ]  # fmt: skip
    checks.append(
        Check(
            "keyword text (spoken months/years only)",
            "FAIL" if kw_bad or kw_clash else "PASS",
            _fmt(
                [f"not a month/year: {w}" for w in kw_bad]
                + [f"{i} while a card/B-roll is on screen" for i in kw_clash]
            )
            or f"{len(kw_items)} items: {', '.join(k['word'] for k in kw_items) or 'none'}",
        )
    )

    # 8. subtitles: the kept reading, in order, inside the edit
    cues = _srt_cues(srt)
    edited = float(effects["timeline"]["edited_duration"])
    order = [i for i, (x, y) in enumerate(itertools.pairwise(cues)) if y[0] < x[1] - EPS or x[1] < x[0]]
    outside = [i for i, (a, e, _) in enumerate(cues) if a < 0 or e > edited + EPS]
    in_reading = [
        t for t, a, e in words
        if reading <= (a + e) / 2 < end_card and _inside_one((a + e) / 2, (a + e) / 2, keeps)
    ]  # fmt: skip
    sub_words = " ".join(c[2] for c in cues).split()
    coverage = len(sub_words) / len(in_reading) if in_reading else 1.0
    missing_first = [t for t, a, e in words if a < reading <= (a + e) / 2][:3]
    status = (
        "FAIL" if order or outside or not cues else "WARN" if coverage < SUBTITLE_COVERAGE_WARN else "PASS"
    )
    detail = f"{len(cues)} cues, {len(sub_words)} of {len(in_reading)} kept reading words ({coverage:.1%})"
    if order or outside:
        detail += f"; out of order {order[:5]}, outside the edit {outside[:5]}"
    if missing_first:
        detail += f"; words starting before the reading start are left out: {' '.join(missing_first)}"
    checks.append(Check("subtitles", status, detail))

    # 9. delivery target and files
    w, h = int(effects.get("width", 0)), int(effects.get("height", 0))
    render = effects.get("render", {}).get("video", "")
    checks.append(
        Check(
            "final delivery 1080p from the original",
            "PASS" if (w, h) == (1920, 1080) and "original" in render else "FAIL",
            f"{w}x{h}, {render}",
        )
    )
    checks.append(
        Check(
            "asset files",
            "PASS" if validation.get("files") else "FAIL",
            f"{len(validation.get('files', []))} files, present and long enough (job check)",
        )
    )
    return checks
