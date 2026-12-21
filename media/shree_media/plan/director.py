# ruff: noqa
# mypy: ignore-errors
"""Speech-driven director: virtual cameras, push-ins, keyword text, chapters, dissolves, grade and
audio settings (the "pro" block) + EDL rows.

Ported UNCHANGED from the laptop's tools/pro/director.py (the approved pro preset): the decision
logic below is a copy; only the inputs now come in as arguments (the analysis contracts) instead of
files, and keyword PNGs are rendered by shree_media.graphics. Tests compare it with the original.
"""

import math
import re

import numpy as np


def rms_db(x, sr, a, b):
    s = x[int(a * sr) : int(b * sr)]
    if len(s) < sr * 0.05:
        return -80.0
    # speech loudness = 80th percentile of 50 ms frames (robust to the gaps between words)
    n = int(sr * 0.05)
    k = len(s) // n
    fr = s[: k * n].reshape(k, n)
    e = 10 * np.log10(np.mean(fr**2, axis=1) + 1e-10)
    return float(np.percentile(e, 80))


def inside(t, spans):
    return any(a <= t < b for a, b in spans)


def overl(a, b, spans):
    return any(a < y and x < b for x, y in spans)


def direct(plan, P, pauses, words, x16, sr16, anchor=None):
    """plan: effects-plan dict (without "pro"); P: preset_pro dict; pauses: [(start, end)];
    words: [{"t": text, "s": start}]; x16: 16 kHz mono speech. Returns (pro dict, EDL rows)."""
    fps = plan["fps"]
    W, H = plan["width"], plan["height"]
    keeps = [(k["start"], k["end"]) for k in plan["keepRanges"]]
    free = [(s["start"], s["end"]) for s in plan["effects_free_sections"]]
    r0, r1 = plan["beauty"]["ranges"][0][0], plan["beauty"]["ranges"][-1][1]  # the reading
    broll = [(b["source_start"], b["source_end"]) for b in plan["broll"]]
    cards = [g for g in plan["graphics"] if g.get("type") == "info_card"]
    hold = [
        (s["start"], s["end"])
        for s in plan["protected_sections"]
        if any(k in s["label"] for k in ("card", "shuffl", "draw"))
    ]

    def to_edit(t):
        e = 0.0
        for a, b in keeps:
            if t >= b:
                e += b - a
            elif t >= a:
                return round(e + t - a, 3)
            else:
                return round(e, 3)
        return round(e, 3)

    snap = lambda t: round(round(t * fps) / fps, 4)
    pro = {"preset": P["name"], "preset_version": P["version"], "analysis": {}}

    # ---------- 1. speech phrases (between pauses) inside kept reading ----------
    sw = P["switching"]
    gaps = [(a, b) for a, b in pauses if b - a >= sw["cut_only_in_pauses_min_s"] and r0 < a and b < r1]
    phrases, t = [], r0
    for a, b in gaps:
        if a - t > 0.15:
            phrases.append([t, a])
        t = b
    if r1 - t > 0.15:
        phrases.append([t, r1])
    # clip phrases to keep ranges (removed material never shown)
    ph = []
    for a, b in phrases:
        for ka, kb in keeps:
            x, y = max(a, ka), min(b, kb)
            if y - x > 0.15:
                ph.append([x, y])
    phrases = ph
    emph = [w.lower() for w in sw["emphasis_words"]]
    for p in phrases:
        ws = [w["t"] for w in words if p[0] - 0.05 <= w["s"] < p[1]]
        txt = " ".join(ws)
        lex = sum(1 for e in emph if e in txt.lower()) + sum(1 for w in ws if re.fullmatch(r"\d+", w))
        p += [rms_db(x16, sr16, p[0], p[1]), lex, txt]
    L = np.array([p[2] for p in phrases])
    med = np.array([np.median(L[max(0, i - 25) : i + 25]) for i in range(len(L))])
    mad = np.array([np.median(np.abs(L[max(0, i - 25) : i + 25] - med[i])) + 0.5 for i in range(len(L))])
    for i, p in enumerate(phrases):
        p.append(sw["loudness_weight"] * (p[2] - med[i]) / mad[i] + sw["lexical_weight"] * min(p[3], 3))
    pro["analysis"] = {
        "phrases": len(phrases),
        "pauses_used": len(gaps),
        "method": "phrases split at silences >= %.2f s; score = loudness z-score (80th pct of 50 ms frames vs. rolling median) + emphasis words/numbers"
        % sw["cut_only_in_pauses_min_s"],
    }

    # ---------- 2. shots: merge phrases until min length; cut points only in pauses / at jump cuts ----------
    jumps = [keeps[i][1] for i in range(len(keeps) - 1) if r0 < keeps[i][1] < r1]
    chap_starts = sorted(g["source_start"] for g in cards)
    shots, cur = [], None
    for p in phrases:
        if cur is None:
            cur = {"start": p[0], "end": p[1], "ph": [p]}
            continue
        dur = p[0] - cur["start"]
        is_jump = any(cur["end"] - 0.01 <= j <= p[0] + 0.01 for j in jumps)
        is_chap = any(cur["end"] - 0.3 <= c <= p[0] + 1.2 for c in chap_starts)
        held = overl(cur["start"], p[1], hold) or overl(cur["end"], p[0] + 0.01, broll)
        want = dur >= sw["min_shot_s"] and not held
        if (want and (is_jump or is_chap or dur >= sw["min_shot_s"])) or dur >= sw["max_shot_s"]:
            cur["cut_reason"] = "jump cut" if is_jump else ("chapter" if is_chap else "sentence pause")
            shots.append(cur)
            cur = {"start": p[0], "end": p[1], "ph": [p]}
        else:
            cur["end"] = p[1]
            cur["ph"].append(p)
    if cur:
        shots.append(cur)
    for s in shots:
        sc = [q[5] for q in s["ph"]]
        d = [q[1] - q[0] for q in s["ph"]]
        sc = [float(v) for v in sc]
        d = [float(v) for v in d]
        s["score"] = sum(a * b for a, b in zip(sc, d)) / sum(d) * 0.6 + max(sc) * 0.4
        s["held"] = overl(s["start"], s["end"], hold)
        s["chapter"] = any(s["start"] - 0.3 <= c <= s["start"] + 2.0 for c in chap_starts)
    # ---------- 3. camera by importance, duration-weighted shares ----------
    cam = P["camera"]
    share = cam["target_share"]
    order = sorted([s for s in shots if not s["held"]], key=lambda s: -s["score"])
    tot = sum(s["end"] - s["start"] for s in shots)
    acc = 0
    for s in shots:
        s["cam"] = "A"
    for s in order:
        f = acc / tot
        s["cam"] = "C" if f < share["C"] else ("B" if f < share["C"] + share["B"] else "A")
        acc += s["end"] - s["start"]
    for s in shots:
        if s["start"] < r0 + sw.get("intro_wide_s", 25):
            s["cam"] = "A"
            s["held"] = True
            s["intro"] = True
        if s["chapter"] and not s["held"] and s["cam"] == "A":
            s["cam"] = sw["chapter_start_camera"]
        if s["held"]:
            s["cam"] = "A"
    # adjacent identical cameras: a jump cut needs a change (hides the jump), otherwise merge
    merged = [shots[0]]
    for s in shots[1:]:
        m = merged[-1]
        if s["cam"] == m["cam"]:
            if s.get("cut_reason") == "jump cut" or m.get("cut_reason") == "jump cut" and False:
                pass
            if (
                sw["change_camera_on_jump_cuts"]
                and any(abs(m["end"] - j) < 0.02 or (m["end"] <= j <= s["start"]) for j in jumps)
                and not s["held"]
            ):
                s["cam"] = "B" if m["cam"] == "A" else "A"
                s["why_changed"] = "camera change hides the jump cut"
                merged.append(s)
                continue
            m["end"] = s["end"]
            m["ph"] += s["ph"]
            m["score"] = max(m["score"], s["score"])
            continue
        merged.append(s)
    shots = merged
    scales = cam["scales_4k"] if min(W, H) >= 2000 else cam["scales_1080p"]

    # ---------- 4. push-ins on long important wide shots ----------
    z = P["zoom"]
    pi = z["push_in"]
    longA = sorted(
        [
            s
            for s in shots
            if s["cam"] == "A"
            and not s["held"]
            and s["end"] - s["start"] >= pi["min_shot_s"]
            and not overl(s["start"], s["end"], free)
        ],
        key=lambda s: -s["score"],
    )
    nA = len([s for s in shots if s["cam"] == "A"])
    for s in longA[: int(nA * pi["max_share_of_A"])] if (z["enabled"] and pi["enabled"]) else []:
        s["push"] = True

    out = []
    for i, s in enumerate(shots):
        a = snap(s["start"] - 0.10) if i else snap(r0)  # cut just before the phrase starts (inside the pause)
        b = snap(shots[i + 1]["start"] - 0.10) if i + 1 < len(shots) else snap(r1)
        if i and any(prev_end <= j <= s["start"] for j in jumps for prev_end in [shots[i - 1]["end"]]):
            a = snap(max([j for j in jumps if shots[i - 1]["end"] - 0.02 <= j <= s["start"]] or [a]))
            a = snap(min([k[0] for k in keeps if k[0] >= a - 0.01] or [a]))
        z0 = scales[s["cam"]]
        z1 = z0
        if s.get("push"):
            z0, z1 = pi["from"] * scales["A"], pi["to"] * scales["A"]
        ws = " ".join(q[4] for q in s["ph"])[:90]
        out.append(
            {
                "start": a,
                "end": b,
                "camera": s["cam"],
                "zoom_from": z0,
                "zoom_to": z1,
                "ease": pi["ease"] if s.get("push") else "none",
                "effect": "smooth push-in 100->105%"
                if s.get("push")
                else ("instant zoom cut" if s["cam"] != "A" else "wide"),
                "reason": s.get("why_changed")
                or (
                    "chapter start"
                    if s["chapter"] and not s["held"]
                    else (
                        (
                            "introduction - wide"
                            if s.get("intro")
                            else "card drawing - hands visible, kept wide"
                        )
                        if s["held"]
                        else f"importance score {s['score']:.2f}"
                    )
                ),
                "speech": ws,
            }
        )
    # fix overlaps / gaps (piecewise on the source clock)
    for i in range(1, len(out)):
        out[i]["start"] = max(out[i]["start"], out[i - 1]["start"] + 1 / fps)
        out[i - 1]["end"] = out[i]["start"]
    if anchor is None:
        anchor = {"x": W / 2, "y": H * 0.36, "samples": 0}
    # keep the chin in frame at the tightest camera
    zmax = max(scales.values())
    if "chin_y" in anchor and anchor["chin_y"] + (anchor["chin_y"] - anchor["y"]) * (zmax - 1) > H:
        anchor["note"] = "tight crop would touch the chin"
    durs = {
        c: round(
            sum(o["end"] - o["start"] for o in out if o["camera"] == c)
            / max(1e-6, sum(o["end"] - o["start"] for o in out)),
            3,
        )
        for c in "ABC"
    }
    pro["camera"] = {
        "enabled": cam["enabled"] and P["switching"]["enabled"],
        "anchor": anchor,
        "scales": scales,
        "range": [snap(r0), snap(r1)],
        "shots": out,
        "share": durs,
        "how": "eye-anchored digital crop: output = scale z about the eye point (sub-pixel warp), applied to the reading only, under all overlays",
    }

    # ---------- 5. keyword text (numbers / dates heard in the speech) ----------
    kt = P["keyword_text"]
    kws = []
    months = {
        "जनवरी": "JANUARY",
        "फरवरी": "FEBRUARY",
        "फ़रवरी": "FEBRUARY",
        "मार्च": "MARCH",
        "अप्रैल": "APRIL",
        "मई": "MAY",
        "जून": "JUNE",
        "जुलाई": "JULY",
        "अगस्त": "AUGUST",
        "सितंबर": "SEPTEMBER",
        "सितम्बर": "SEPTEMBER",
        "अक्टूबर": "OCTOBER",
        "नवंबर": "NOVEMBER",
        "नवम्बर": "NOVEMBER",
        "दिसंबर": "DECEMBER",
        "दिसम्बर": "DECEMBER",
    }
    for k, v in list(months.items()):
        months[v.lower()] = v
    busy = broll + [(g["source_start"] - 0.5, g["source_end"] + 0.5) for g in plan["graphics"]] + free
    last = -1e9
    shown = set()
    for i, w in enumerate(words):
        tok = w["t"].strip(".,?!।").lower()
        label = None
        if "month" in kt["kinds"] and tok in months:
            nxt = " ".join(x["t"] for x in words[i + 1 : i + 3])
            prev = words[i - 1]["t"].lower() if i else ""
            if prev in ("आफ्टर", "after"):
                label = ("After", months[tok])
            elif prev in ("बिफोर", "before"):
                label = ("Before", months[tok])
            elif "के बाद" in nxt or "after" in nxt.lower():
                label = ("After", months[tok])
            elif "से पहले" in nxt or "तक" in nxt.split()[:1] or "before" in nxt.lower():
                label = ("Before" if "पहले" in nxt else "Till", months[tok])
            else:
                label = ("", months[tok])
        elif "year" in kt["kinds"] and re.fullmatch(r"20[2-4]\d", tok):
            label = ("", tok)
        if not label or f"{label[0]} {label[1]}" in shown:
            continue
        t0 = w["s"]
        if not (r0 < t0 < r1) or not inside(t0, keeps) or t0 - last < kt["min_gap_s"]:
            continue
        t1 = t0 + kt["duration_s"]
        if kt["skip_when_card_or_broll_visible"] and overl(t0 - 0.2, t1, busy):
            continue
        if not any(a <= t0 and t1 <= b for a, b in keeps):
            continue
        kws.append(
            {
                "id": f"kw_{len(kws) + 1:02d}",
                "type": "keyword_text",
                "pre": label[0],
                "word": label[1],
                "spoken": " ".join(x["t"] for x in words[max(0, i - 1) : i + 3]),
                "source_start": snap(t0),
                "source_end": snap(t1),
                "x": kt["position"]["x"],
                "y": kt["position"]["y"],
            }
        )
        last = t0
        shown.add(f"{label[0]} {label[1]}")
    # cap density
    mins = (r1 - r0) / 60
    kws = kws[: int(math.ceil(mins * kt["max_per_minute"]))]
    pro["keyword_text"] = {
        "enabled": kt["enabled"],
        "items": kws if kt["enabled"] else [],
        "style": kt["style"],
        "animation": kt["animation"],
    }

    # ---------- 6. chapters ----------
    ch = P["chapters"]
    chap = []
    for g in cards:
        title = g.get("text", {}).get("title", "")
        chap.append(
            {
                "title": title,
                "source_start": g["source_start"],
                "edit_start": to_edit(g["source_start"]),
                "shown_as": "info card title (chapter intro skipped - the card already announces it)"
                if ch["skip_if_card_title_shown"]
                else "lower-third",
            }
        )
    pro["chapters"] = {"enabled": ch["enabled"], "items": chap, "style": ch["style"]}

    # ---------- 7. transitions: dissolve at jump cuts that open a new chapter ----------
    tr = P["transitions"]
    dis = []
    d = tr["chapter_cut"]["duration_s"]
    for i in range(len(keeps) - 1):
        b, a2 = keeps[i][1], keeps[i + 1][0]
        if not (r0 + 1 < b < r1 - 1):
            continue
        dd = round(min(d, a2 - b), 3)
        if dd < 0.2 or (dis and to_edit(a2) - dis[-1]["edit_t"] < 20):
            continue
        if (
            any(a2 - 0.5 <= c <= a2 + 8 for c in chap_starts)
            and not overl(a2, a2 + dd, broll)
            and not overl(b, b + dd, broll)
        ):
            dis.append(
                {
                    "edit_t": to_edit(a2),
                    "out_source": snap(b),
                    "in_source": snap(a2),
                    "duration": dd,
                    "why": "major topic change (next chapter starts within 8 s)",
                }
            )
    pro["transitions"] = {
        "enabled": tr["enabled"],
        "camera_switch": "hard cut",
        "dissolves": dis,
        "audio_micro_crossfade_ms": tr["audio_micro_crossfade_ms"],
    }

    # ---------- 8. grade (measured, gentle) ----------
    g = P["grade"]
    pro["grade"] = {"enabled": g["enabled"], "params": g, "range": [snap(r0), snap(r1)]}
    pro["audio"] = {"enabled": P["audio"]["enabled"], "params": P["audio"]}

    rows = []
    gfx = [
        (x["source_start"], x["source_end"], f"{x['id']} ({x.get('text', {}).get('title', x.get('type'))})")
        for x in plan["graphics"]
    ]
    for s in out:
        e0, e1 = to_edit(s["start"]), to_edit(s["end"])
        txt = [f"{k['pre']} {k['word']}".strip() for k in kws if s["start"] <= k["source_start"] < s["end"]]
        gr = [n for a, b, n in gfx if s["start"] <= a < s["end"]] + [
            f"B-roll {i + 1}" for i, (a, b) in enumerate(broll) if s["start"] <= a < s["end"]
        ]
        trn = [f"dissolve {x['duration']} s" for x in dis if e0 - 0.05 <= x["edit_t"] < e1]
        rows.append(
            [
                e0,
                e1,
                s["start"],
                s["end"],
                s["camera"],
                f"{s['zoom_from']:.2f}->{s['zoom_to']:.2f}"
                if s["ease"] != "none"
                else f"{s['zoom_from']:.2f}",
                s["effect"],
                "; ".join(txt),
                "; ".join(gr),
                "; ".join(trn) or "hard cut",
                "voice chain + loudness -15 LUFS",
                s["reason"],
            ]
        )
    return pro, rows
