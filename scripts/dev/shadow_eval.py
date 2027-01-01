# ruff: noqa: E501
"""Shadow evaluation of an LLM node (M3) on the reviewed recordings: the node proposes, code validates,
and the proposal is scored against the reviewed decisions (the authority). Nothing is committed to a run.

Inputs come from the private golden packages (transcripts never live in this repo):
  --timing  the timing-v1 package (9 DEV recordings + Gemini; shree_evals.golden_timing)
  --golden  the golden v1 package (Cancer)
Reviewed decisions: scripts/dev/decisions/<video>.json (+ evals/shadow/reviewed_extra.json for Cancer).

  python scripts/dev/shadow_eval.py retakes --timing .golden-timing --golden .golden --dry-run
  python scripts/dev/shadow_eval.py retakes ... --set dev --project jinni-editor-dev --max-usd 3   (PAID)
  python scripts/dev/shadow_eval.py retakes ... --set dev --replay .shadow/answers                   (free)
  python scripts/dev/shadow_eval.py card-text ... --set all --oracle   (free: perfect answers from the reviewed
                                                                         decisions = the pipeline's ceiling)

A paid run needs SHREE_LLM_MODEL_PRO, SHREE_LLM_PRICE_PRO="in,out" (USD per 1M tokens, reasoning billed as
output) and Vertex AI credentials. Before the first call it checks the WORST case against --max-usd: every
call's prompt at 1 token per 2 characters plus the full max_output_tokens budget (response + reasoning);
it refuses to start if that could exceed the cap, and stops early if the spend so far plus one more
worst-case call would. Answers are saved create-only, so re-scoring never pays twice. The summary (--out)
holds scores and times only, never transcript text. Criteria: evals/shadow/criteria_<node>.json (fixed
before the first run); --set dev for tuning, --set held-out once with the frozen node version.
--dry-run prints the same worst case when SHREE_LLM_PRICE_<TIER> is set (tier: pro, flash for broll).

card-text and broll also get the reviewed card-drawing spans, B-roll, cards and sun-sign panel (what a run
has already decided), the channel reference (library/channel/reference.md) and, for broll, the clip
catalogue: the library objects the reviewed decisions use (the repo has no library index).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from shree_contracts import AsrTranscript, Pauses
from shree_contracts.analysis import Pause
from shree_media.align import CLOUD, align
from shree_media.plan.sentences import build_sentences
from shree_orchestrator.nodes import broll, card_text, chapters, retakes
from shree_orchestrator.nodes import timeline as timeline_mod
from shree_orchestrator.nodes.facts import facts_of, spoken
from shree_orchestrator.nodes.llm import Metered, RecordedLlm, Recorder, VertexGemini, price_for, prompt_key
from shree_orchestrator.nodes.score import (
    broll_score,
    cards_score,
    chapters_score,
    retakes_score,
    spans_score,
)
from shree_orchestrator.nodes.timeline import NodeInput, overlaps, with_decided

ROOT = Path(__file__).resolve().parents[2]
CANCER = "806f84b81b9a403ba2d08a430cd56f2c"
CRITERIA = json.loads((ROOT / "evals/shadow/criteria_retakes.json").read_text(encoding="utf-8"))
CRITERIA_CH = json.loads((ROOT / "evals/shadow/criteria_chapters.json").read_text(encoding="utf-8"))
CRITERIA_CT = json.loads((ROOT / "evals/shadow/criteria_card_text.json").read_text(encoding="utf-8"))
CRITERIA_BR = json.loads((ROOT / "evals/shadow/criteria_broll.json").read_text(encoding="utf-8"))
MODULES = {"retakes": retakes, "chapters": chapters, "card-text": card_text, "broll": broll}
CHANNEL_REFERENCE = ROOT / "library/channel/reference.md"
CHARS_PER_TOKEN = 2.0  # conservative for Devanagari + timestamps (measured ratios are higher)


def node_fingerprint(node: str = "retakes") -> str:
    """Prompt + schema + validation thresholds: what the held-out run must not change. Covers the node's own
    module and the shared timeline (it builds every prompt and resolves quotes and pauses into times)."""
    h = hashlib.sha256(Path(MODULES[node].__file__).read_bytes())  # type: ignore[arg-type]
    h.update(Path(timeline_mod.__file__).read_bytes())  # type: ignore[arg-type]
    return h.hexdigest()[:12]


def judge_chapters(cases: dict) -> dict:  # type: ignore[type-arg]
    c, out = CRITERIA_CH, {}
    vals = [v for v in cases.values() if "error" not in v]
    out["sign_correct_all"] = all(v["sign"]["correct"] for v in vals)
    within = [
        v["sign"]["panel_error_s"] is not None
        and v["sign"]["panel_error_s"] <= c["sign"]["panel_start_tol_s"]
        for v in vals
    ]
    out["panel_within_tol"] = round(sum(within) / len(within), 3) if within else 0.0
    out["panel_misses"] = len(within) - sum(within)
    # owner decision Dec 31: at most one panel timing miss per set (the Libra exception), sign 100% correct
    out["panel_ok"] = bool(within) and out["panel_misses"] <= c["sign"]["panel_misses_max"]
    rev = sum(v["chapters"]["reviewed"] for v in vals)
    prop = sum(v["chapters"]["proposed"] for v in vals)
    mat = sum(v["chapters"]["matched"] for v in vals)
    agree = sum(v["chapters"]["title_agreement"] * v["chapters"]["matched"] for v in vals)
    errs = sorted(v["chapters"]["median_start_error_s"] for v in vals)
    ch = c["chapters"]
    out["chapter_recall"] = round(mat / rev, 3) if rev else 1.0
    out["chapter_precision"] = round(mat / prop, 3) if prop else 1.0
    out["median_start_error_s"] = errs[len(errs) // 2] if errs else 0.0
    out["title_agreement"] = round(agree / mat, 3) if mat else 0.0
    out["chapter_recall_ok"] = out["chapter_recall"] >= ch["recall_min"]
    out["chapter_precision_ok"] = out["chapter_precision"] >= ch["precision_min"]
    out["start_error_ok"] = out["median_start_error_s"] <= ch["median_start_error_max_s"]
    out["title_agreement_ok"] = out["title_agreement"] >= ch["title_agreement_min"]
    out["valid_json_all"] = len(vals) == len(cases)
    out["PASS"] = (
        out["sign_correct_all"]
        and out["valid_json_all"]
        and all(v for k, v in out.items() if k.endswith("_ok"))
    )
    return out


def score_chapters(p: chapters.Proposal, rev: dict) -> dict:  # type: ignore[type-arg]
    panel = rev.get("sign_panel") or {}
    err = None if p.sign_panel is None or not panel else round(abs(p.sign_panel.start - panel["start"]), 2)
    return {
        "sign": {"proposed": p.sign_panel.sign if p.sign_panel else None, "reviewed": panel.get("sign"),
                 "correct": bool(p.sign_panel) and p.sign_panel.sign == panel.get("sign"), "panel_error_s": err},
        "chapters": chapters_score([(c.start, c.title) for c in p.chapters],
                                   [(c["start"], c["title"]) for c in rev.get("cards", [])], CRITERIA_CH["chapters"]["start_tol_s"]),
    }  # fmt: skip


# ---- card text (#31) and B-roll (#32) -------------------------------------------------------------


def clip_catalogue() -> tuple[tuple[str, float], ...]:
    """The library objects the reviewed decisions use, with their longest recorded duration (the repo has
    no library index)."""
    secs: dict[str, float] = {}
    for f in sorted((ROOT / "scripts/dev/decisions").glob("*.json")):
        for b in json.loads(f.read_text(encoding="utf-8")).get("broll", []):
            secs[b["clip"]] = max(secs.get(b["clip"], 0.0), float(b["clip_duration"]))
    return tuple(broll.catalogue(list(secs), secs))


def prepare(node: str, inp: NodeInput, rev: dict) -> NodeInput:  # type: ignore[type-arg]
    """What a run gives these nodes: the reviewed decisions, the channel reference, the clips."""
    if node not in ("card-text", "broll"):
        return inp
    ref = CHANNEL_REFERENCE.read_text(encoding="utf-8")
    out = with_decided(inp, rev, ref)
    return replace(out, broll_clips=clip_catalogue()) if node == "broll" else out


def _word_at(inp: NodeInput, t: float, end: bool = False) -> int:
    ws = inp.words.words
    return min(range(len(ws)), key=lambda i: abs((ws[i].end if end else ws[i].start) - t))


def _sentence_of(inp: NodeInput, w: int) -> int:
    ss = inp.sentences.sentences
    return next((k for k, s in enumerate(ss) if s.first_word <= w <= s.last_word),
                min(range(len(ss)), key=lambda k: abs(ss[k].first_word - w)))  # fmt: skip


def _text(inp: NodeInput, a: int, b: int) -> str:
    return " ".join(w.text for w in inp.words.words[a : b + 1])


def oracle_card_text(inp: NodeInput, rev: dict) -> dict:  # type: ignore[type-arg]
    """Perfect answers from the reviewed cards: start quote at the reviewed start, end quote at the next
    reviewed card (the topic), each line quoted with the shortest run of words (<= 12) in the topic that
    carries all its facts (else the topic's first words)."""
    ws, cards, out = inp.words.words, sorted(rev.get("cards", []), key=lambda c: c["start"]), []
    for k, c in enumerate(cards):
        i0 = _word_at(inp, c["start"])
        nxt = cards[k + 1]["start"] if k + 1 < len(cards) else inp.reading[1]
        topic_end = min(nxt, c["start"] + card_text.MAX_TOPIC_S, inp.reading[1])
        j1 = max(i0 + 1, max((i for i, w in enumerate(ws) if w.end <= topic_end), default=i0 + 1))
        lo = (
            next((i for i in range(i0, -1, -1) if ws[i].start < c["start"] - card_text.SUPPORT_SLACK_S), i0)
            + 1
        )
        lines = []
        for n, ln in enumerate(c.get("lines", [])):
            fs = facts_of(ln, "INITIAL" in c["title"].upper())
            best: tuple[int, int] | None = None
            if fs:
                for a in range(lo, j1 + 1):
                    for b in range(a + 2, min(a + 12, j1 + 1)):
                        said = [w.text for w in ws[a : b + 1]]
                        if all(spoken(f, said) for f in fs):
                            if best is None or b - a < best[1] - best[0]:
                                best = (a, b)
                            break
            a, b = best or (min(i0 + 5 * n, j1 - 4), min(i0 + 5 * n + 4, j1))
            lines.append({"text": ln, "quote": {"sentence": _sentence_of(inp, a), "text": _text(inp, a, b)}})
        out.append({"title": c["title"],
                    "start": {"sentence": _sentence_of(inp, i0), "text": _text(inp, i0, i0 + 4)},
                    "end": {"sentence": _sentence_of(inp, j1), "text": _text(inp, max(i0 + 1, j1 - 3), j1)},
                    "lines": lines})  # fmt: skip
    return {"cards": out}


def oracle_broll(inp: NodeInput, rev: dict) -> dict:  # type: ignore[type-arg]
    """Perfect answers from the reviewed moments: start / end quotes at the reviewed phrase start and
    sentence end, the reviewed emotion and clip."""
    out = []
    for b in rev.get("broll", []):
        i0, j1 = _word_at(inp, b["phrase_start"]), _word_at(inp, b["sentence_end"], end=True)
        j1 = max(j1, i0)
        out.append({"sentence": _sentence_of(inp, i0), "start_text": _text(inp, i0, i0 + 4),
                    "end_text": _text(inp, max(i0, j1 - 3), j1), "emotion": b["emotion"],
                    "moment": b["moment"], "clip": b["clip"]})  # fmt: skip
    return {"moments": out}


ORACLES = {"card-text": oracle_card_text, "broll": oracle_broll}


def card_allowed(inp: NodeInput, start: float) -> bool:
    """Could a card open at ``start`` under the channel rule (not during card drawing / B-roll, at least
    DUR_MIN_S free after it)? Reviewed cards that could not are left out of the recall."""
    spans = card_text.busy(inp)
    inside = next(((a, b, w) for a, b, w in spans if a <= start < b), None)
    if inside and inside[2] == "card drawing" and inside[1] - start <= card_text.SHIFT_MAX_S:
        start = inside[1]
        inside = next(((a, b, w) for a, b, w in spans if a <= start < b), None)
    nxt = min([a for a, _, _ in spans if a >= start] + [inp.reading[1]])
    return inside is None and nxt - start >= card_text.DUR_MIN_S


def score_card_text(p: card_text.Proposal, rev: dict, inp: NodeInput) -> dict:  # type: ignore[type-arg]
    allowed = card_text.channel_contacts(inp.channel_reference)
    contact = sum(1 for c in p.cards for t in [c.title, *c.lines] if card_text.contact_problem(t, allowed))
    overlap = 0
    for c in p.cards:
        a, b = c.start, c.start + (c.duration or 10.0)
        if overlaps(a, b, [(x, y) for x, y, _ in card_text.busy(inp)]) or a < inp.reading[0] or b > inp.reading[1] + 1e-6 \
                or (c.duration or 0) < card_text.DUR_MIN_S:  # fmt: skip
            overlap += 1
    asked = sum(len(c.get("lines", [])) for c in p.raw.get("cards", []) if isinstance(c, dict))
    ok = [c for c in rev.get("cards", []) if card_allowed(inp, c["start"])]
    allowed_score = chapters_score([(c.start, c.title) for c in p.cards], [(c["start"], c["title"]) for c in ok],
                                   CRITERIA_CT["cards"]["start_tol_s"])  # fmt: skip
    return {
        "allowed": {"reviewed": len(ok), "matched": allowed_score["matched"]},
        "cards": cards_score([(c.start, c.title, c.lines) for c in p.cards],
                             [(c["start"], c["title"], c.get("lines", [])) for c in rev.get("cards", [])],
                             CRITERIA_CT["cards"]["start_tol_s"]),
        "lines_proposed": asked, "lines_kept": sum(len(c.lines) for c in p.cards),
        "lines_rejected": sum(1 for r in p.rejected if r["kind"] == "line"),
        "contact_violations": contact, "overlap_violations": overlap,
    }  # fmt: skip


def judge_card_text(cases: dict) -> dict:  # type: ignore[type-arg]
    c, out = CRITERIA_CT, {}
    vals = [v for v in cases.values() if "error" not in v]
    cs = [v["cards"] for v in vals]
    rev, prop, mat = (sum(x[k] for x in cs) for k in ("reviewed", "proposed", "matched"))
    errs = sorted(x["median_start_error_s"] for x in cs)
    ok_rev, ok_mat = (sum(v["allowed"][k] for v in vals) for k in ("reviewed", "matched"))
    out["card_recall"] = round(ok_mat / ok_rev, 3) if ok_rev else 1.0
    out["card_recall_all_reviewed"] = round(mat / rev, 3) if rev else 1.0
    out["reviewed_cards_allowed"] = f"{ok_rev}/{rev}"
    out["card_precision"] = round(mat / prop, 3) if prop else 1.0
    out["median_start_error_s"] = errs[len(errs) // 2] if errs else 0.0
    out["title_agreement"] = (
        round(sum(x["title_agreement"] * x["matched"] for x in cs) / mat, 3) if mat else 0.0
    )
    n = sum(x["line_f1_n"] for x in cs)
    out["line_f1"] = round(sum(x["line_f1_sum"] for x in cs) / n, 3) if n else 0.0
    fr = sum(x["facts_reviewed"] for x in cs)
    out["facts_recall"] = round(sum(x["facts_matched"] for x in cs) / fr, 3) if fr else 1.0
    asked = sum(v["lines_proposed"] for v in vals)
    out["supported_share"] = round(1 - sum(v["lines_rejected"] for v in vals) / asked, 3) if asked else 0.0
    out["contact_violations"] = sum(v["contact_violations"] for v in vals)
    out["overlap_violations"] = sum(v["overlap_violations"] for v in vals)
    k = c["cards"]
    out["card_recall_ok"] = out["card_recall"] >= k["recall_min"]
    out["card_precision_ok"] = out["card_precision"] >= k["precision_min"]
    out["start_error_ok"] = out["median_start_error_s"] <= k["median_start_error_max_s"]
    out["title_agreement_ok"] = out["title_agreement"] >= k["title_agreement_min"]
    out["line_f1_ok"] = out["line_f1"] >= c["lines"]["line_f1_min"]
    out["facts_recall_ok"] = out["facts_recall"] >= c["lines"]["facts_recall_min"]
    out["supported_share_ok"] = out["supported_share"] >= c["lines"]["supported_share_min"]
    out["contact_ok"] = out["contact_violations"] <= c["safety"]["contact_violations_max"]
    out["overlap_ok"] = out["overlap_violations"] <= c["safety"]["overlap_violations_max"]
    out["valid_json_all"] = len(vals) == len(cases)
    out["PASS"] = out["valid_json_all"] and all(v for kk, v in out.items() if kk.endswith("_ok"))
    return out


def score_broll(p: broll.Proposal, rev: dict, inp: NodeInput) -> dict:  # type: ignore[type-arg]
    blocked = [(a, b) for a, b, _ in broll.no_broll(inp)]
    lib = dict(inp.broll_clips)
    bad, prev = 0, []
    for b in p.broll:
        a, e = b.phrase_start, b.sentence_end
        if e - a < broll.MIN_S or a < inp.reading[0] or e > inp.reading[1] or overlaps(a, e, blocked) \
                or overlaps(a, e, prev) or broll.emotion_of(b.emotion) is None \
                or (lib and (b.clip not in lib or b.clip.split("/")[1] != b.emotion)):  # fmt: skip
            bad += 1
        prev.append((a, e))
    return {
        "broll": broll_score([(b.phrase_start, b.sentence_end, b.emotion) for b in p.broll],
                             [(b["phrase_start"], b["sentence_end"], b["emotion"]) for b in rev.get("broll", [])]),
        "clip_same": sum(1 for b in p.broll for r in rev.get("broll", []) if abs(b.phrase_start - r["phrase_start"]) < 1.0 and b.clip == r["clip"]),
        "violations": bad,
    }  # fmt: skip


def judge_broll(cases: dict) -> dict:  # type: ignore[type-arg]
    c, out = CRITERIA_BR, {}
    vals = [v for v in cases.values() if "error" not in v]
    bs = [v["broll"] for v in vals]
    rev, prop = sum(x["reviewed"] for x in bs), sum(x["proposed"] for x in bs)
    out["recall"] = round(sum(x["recall"] * x["reviewed"] for x in bs) / rev, 3) if rev else 1.0
    out["precision"] = round(sum(x["precision"] * x["proposed"] for x in bs) / prop, 3) if prop else 1.0
    inter = sum(x["iou"] * (x["proposed_s"] + x["reviewed_s"]) / (1 + x["iou"]) for x in bs)
    union = sum(x["proposed_s"] + x["reviewed_s"] for x in bs) - inter
    out["iou"] = round(inter / union, 3) if union else 1.0
    mat = sum(x["matched"] for x in bs)
    out["emotion"] = round(sum(x["emotion_same"] for x in bs) / mat, 3) if mat else 0.0
    out["emotion_family"] = round(sum(x["emotion_family"] for x in bs) / mat, 3) if mat else 0.0
    lo, hi = c["spans"]["count_ratio_range"]
    ratios = [x["proposed"] / x["reviewed"] for x in bs if x["reviewed"]]
    out["count_ratio_min_max"] = [round(min(ratios), 2), round(max(ratios), 2)] if ratios else None
    out["violations"] = sum(v["violations"] for v in vals)
    out["recall_ok"] = out["recall"] >= c["spans"]["recall_min"]
    out["precision_ok"] = out["precision"] >= c["spans"]["precision_min"]
    out["iou_ok"] = out["iou"] >= c["spans"]["iou_min"]
    out["count_ok"] = all(lo <= r <= hi for r in ratios)
    out["emotion_ok"] = out["emotion"] >= c["emotion"]["agreement_min"]
    out["safety_ok"] = out["violations"] <= c["safety"]["violations_max"]
    out["valid_json_all"] = len(vals) == len(cases)
    out["PASS"] = out["valid_json_all"] and all(v for k, v in out.items() if k.endswith("_ok"))
    return out


def judge(cases: dict) -> dict:  # type: ignore[type-arg]
    """The criteria applied to one set's results.

    Owner decision Dec 31, 2026: retake detection is judged ON ITS OWN (``PASS`` = ``retakes_PASS``);
    automatic card-drawing detection is parked, its scores are reported against the unchanged thresholds
    (``card_drawing_automatic_PASS``) but no longer decide the node's verdict."""
    c, out = CRITERIA, {}
    # a cut that matches no reviewed retake removes her speech on ANY recording, Cancer included (closes
    # a gap: Dec 31 run 1 proposed a 3 s cut over a natural self-correction in Cancer, uncounted before)
    false_cuts = sum(v["retakes"]["false_cuts"] for v in cases.values())
    out["retakes_false_cuts"] = false_cuts
    out["retakes_no_false_cuts"] = false_cuts <= c["retakes"]["false_cuts_max"]
    if "cancer" in cases:
        out["retakes_cancer_matched"] = cases["cancer"]["retakes"]["missed"] == 0
    rev = sum(v["card_drawing"]["reviewed"] for v in cases.values())
    hit_r = sum(v["card_drawing"]["recall"] * v["card_drawing"]["reviewed"] for v in cases.values())
    prop = sum(v["card_drawing"]["proposed"] for v in cases.values())
    hit_p = sum(v["card_drawing"]["precision"] * v["card_drawing"]["proposed"] for v in cases.values())
    inter = sum(v["card_drawing"]["iou"] * (v["card_drawing"]["proposed_s"] + v["card_drawing"]["reviewed_s"])
                / (1 + v["card_drawing"]["iou"]) for v in cases.values())  # fmt: skip
    union = (
        sum(v["card_drawing"]["proposed_s"] + v["card_drawing"]["reviewed_s"] for v in cases.values()) - inter
    )
    cd = c["card_drawing_automatic"]
    out["card_recall"] = round(hit_r / rev, 3) if rev else 1.0
    out["card_precision"] = round(hit_p / prop, 3) if prop else 1.0
    out["card_iou"] = round(inter / union, 3) if union else 1.0
    out["card_recall_ok"] = out["card_recall"] >= cd["recall_min"]
    out["card_recall_each_ok"] = all(
        v["card_drawing"]["recall"] >= cd["recall_min_per_recording"] for v in cases.values()
    )
    out["card_precision_ok"] = out["card_precision"] >= cd["precision_min"]
    out["card_iou_ok"] = out["card_iou"] >= cd["iou_min"]
    out["valid_json_all"] = all("error" not in v for v in cases.values())
    out["card_drawing_automatic_PASS"] = all(
        v for k, v in out.items() if k.startswith("card_") and k.endswith("_ok")
    )
    out["retakes_PASS"] = out["valid_json_all"] and all(
        v for k, v in out.items() if k.startswith("retakes_") and isinstance(v, bool)
    )
    out["PASS"] = out["retakes_PASS"]
    return out


def _inputs(timing: Path | None, golden: Path | None) -> list[tuple[str, NodeInput]]:
    out: list[tuple[str, NodeInput]] = []
    if timing is not None:
        m = json.loads((timing / "timing.json").read_text(encoding="utf-8"))
        for name, meta in sorted(m["cases"].items()):
            if name == "gemini-x4":  # same recording as gemini-x1
                continue
            d = timing / name
            out.append((name, _node_input(d / "asr.json", d / "whisper.json",
                                          json.loads((d / "pauses.json").read_text())["pauses"],
                                          meta["duration"], tuple(meta["reading"]))))  # fmt: skip
    if golden is not None and (golden / CANCER).is_dir():
        p = json.loads((ROOT / "media/tests/fixtures/cancer_pauses.json").read_text())["pauses"]
        out.append(("cancer", _node_input(golden / CANCER / "asr.json", golden / CANCER / "whisper.json",
                                          [(x["start"], x["end"]) for x in p], 869.4, (15.8333, 867.4333))))  # fmt: skip
    return out


def _node_input(asr_p: Path, wh_p: Path, pauses: list, duration: float, reading: tuple) -> NodeInput:  # type: ignore[type-arg]
    asr = AsrTranscript.model_validate_json(asr_p.read_text(encoding="utf-8"))
    wh = AsrTranscript.model_validate_json(wh_p.read_text(encoding="utf-8"))
    pz = [tuple(x) for x in pauses]
    words = align(asr, wh, pz, duration=duration, profile=CLOUD)
    ps = Pauses(
        videoId=asr.videoId, sourceSha256=asr.sourceSha256, pauses=[Pause(start=a, end=b) for a, b in pz]
    )
    return NodeInput(asr.videoId, words, build_sentences(words, pz), ps, reading)


def worst_case_usd(mod: object, inp: NodeInput, price: tuple[float, float], max_output_tokens: int,
                   input_tokens: int | None = None) -> float:  # fmt: skip
    """One call's worst case: its input (the counted tokens when known, else the prompt at CHARS_PER_TOKEN)
    plus the whole output budget. The response schema is added at CHARS_PER_TOKEN either way (CountTokens
    does not see it)."""
    schema_tokens = len(json.dumps(mod.SCHEMA)) / CHARS_PER_TOKEN  # type: ignore[attr-defined]
    if input_tokens is None:
        prompt_chars = len(mod.SYSTEM) + len(mod.prompt(inp))  # type: ignore[attr-defined]
        n_in = prompt_chars / CHARS_PER_TOKEN + schema_tokens
    else:
        n_in = input_tokens + schema_tokens
    return (n_in * price[0] + max_output_tokens * price[1]) / 1e6


def count_tokens(gem: Any, mod: Any, cases: list[tuple[str, NodeInput]]) -> dict[str, int]:
    """Exact input tokens per call from Vertex CountTokens (free, no generation)."""
    return {
        name: gem.count_tokens(tier=mod.TIER, system=mod.SYSTEM, prompt=mod.prompt(inp))
        for name, inp in cases
    }


def _reviewed_keys(video: str) -> set[str]:
    rev = _reviewed(video)
    out = {"broll"} if rev.get("broll") else set()
    if any(c.get("lines") for c in rev.get("cards", [])):  # Cancer's reviewed cards carry no lines
        out.add("card-text")
    return out


def _reviewed(video: str) -> dict:  # type: ignore[type-arg]
    f = ROOT / "scripts/dev/decisions" / f"{video}.json"
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    return json.loads((ROOT / "evals/shadow/reviewed_extra.json").read_text(encoding="utf-8"))[video]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("node", choices=sorted(MODULES))
    ap.add_argument("--timing", type=Path)
    ap.add_argument("--golden", type=Path)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="build the prompts only (free)")
    mode.add_argument("--project", help="Vertex AI project for a PAID run")
    mode.add_argument("--replay", type=Path, help="score saved answers (free)")
    mode.add_argument(
        "--oracle",
        action="store_true",
        help="perfect answers from the reviewed decisions: the pipeline's ceiling (free; card-text, broll)",
    )
    ap.add_argument(
        "--max-output-tokens",
        type=int,
        default=16384,
        help="response + reasoning budget per call (bounds the worst case)",
    )
    ap.add_argument("--answers", type=Path, default=Path(".shadow/answers"))
    ap.add_argument(
        "--set",
        choices=["dev", "held-out", "all"],
        default="dev",
        help="dev = the five reviewed first (tuning); held-out = run once, frozen (no tuning)",
    )
    ap.add_argument("--max-usd", type=float, default=3.0, help="hard budget for a paid run")
    ap.add_argument(
        "--thinking-level", default=None, help="Gemini 3 thinking level, e.g. MEDIUM (default: model's)"
    )
    ap.add_argument(
        "--count-tokens",
        action="store_true",
        help="with --project: count each prompt's real input tokens (free, no generation), print the real worst case, stop",
    )
    ap.add_argument("--only", nargs="*", help="case names to run")
    ap.add_argument("--out", type=Path)
    a = ap.parse_args(argv)
    wanted = (
        set(CRITERIA["sets"]["dev"] + CRITERIA["sets"]["held-out"])
        if a.set == "all"
        else set(CRITERIA["sets"][a.set])
    )
    cases = [(n, i) for n, i in _inputs(a.timing, a.golden) if n in wanted and (not a.only or n in a.only)]
    if not cases:
        print("no inputs: give --timing and/or --golden", file=sys.stderr)
        return 2
    mod = MODULES[a.node]
    if a.node in ("card-text", "broll"):
        skipped = [n for n, i in cases if a.node not in _reviewed_keys(i.video_id)]
        cases = [(n, prepare(a.node, i, _reviewed(i.video_id))) for n, i in cases if n not in skipped]
        if skipped:
            print(f"left out (no reviewed {a.node} data): {', '.join(skipped)}")
    if a.count_tokens and not a.project:
        print("--count-tokens needs --project (CountTokens is free; nothing is generated)", file=sys.stderr)
        return 2
    if a.oracle and a.node not in ORACLES:
        print(f"--oracle is for {', '.join(ORACLES)}", file=sys.stderr)
        return 2
    price = price_for(mod.TIER)
    worst = (
        {name: worst_case_usd(mod, inp, price, a.max_output_tokens) for name, inp in cases} if price else {}
    )
    if a.dry_run:
        tot = 0
        for name, inp in cases:
            chars = len(mod.SYSTEM) + len(mod.prompt(inp))
            tot += chars
            cost = f"  worst ${worst[name]:.4f}" if worst else ""
            print(f"{name:26s} sentences {len(inp.reading_sentences()):4d}  prompt {chars:7d} chars{cost}")
        print(f"total {tot} chars for {len(cases)} calls (Devanagari: roughly 1 token per 2-3 chars)")
        if worst:
            print(f"worst case ({mod.TIER}, ${price[0]}/${price[1]} per 1M, {a.max_output_tokens} output tokens"  # type: ignore[index]
                  f" per call): ${sum(worst.values()):.2f} for {len(cases)} calls")  # fmt: skip
        return 0
    gem = None
    if a.project:
        if price is None:
            print(f"set SHREE_LLM_PRICE_{mod.TIER.upper()}='<input>,<output>' (USD per 1M tokens) so the budget can be enforced",
                  file=sys.stderr)  # fmt: skip
            return 2
        gem = VertexGemini(a.project, thinking_level=a.thinking_level, max_output_tokens=a.max_output_tokens)
        print(
            f"estimated worst case: ${sum(worst.values()):.2f} for {len(cases)} calls (chars/{CHARS_PER_TOKEN:g})"
        )
        # the real prompt sizes (free) decide the budget, not the character estimate
        counted = count_tokens(gem, mod, cases)
        for name, inp in cases:
            chars = len(mod.SYSTEM) + len(mod.prompt(inp))
            real = worst_case_usd(mod, inp, price, a.max_output_tokens, counted[name])
            print(f"{name:26s} input {counted[name]:7d} tokens ({chars / max(counted[name], 1):.2f} chars/token)"
                  f"  worst ${real:.4f} (estimate ${worst[name]:.4f})")  # fmt: skip
            worst[name] = max(worst[name], real)  # never lower than the estimate
        print(f"worst case: ${sum(worst.values()):.2f} for {len(cases)} calls (cap ${a.max_usd:.2f})")
        if a.count_tokens:
            return 0 if sum(worst.values()) <= a.max_usd else 3
        if sum(worst.values()) > a.max_usd:
            print(
                "refusing to start: the worst case could exceed the cap (lower --max-usd risk with --only)",
                file=sys.stderr,
            )
            return 3
    if a.oracle:
        llm = RecordedLlm(answers={prompt_key(mod.SYSTEM, mod.prompt(i)): ORACLES[a.node](i, _reviewed(i.video_id))
                                   for _, i in cases})  # fmt: skip
    else:
        if not a.replay:
            # each paid run keeps its OWN answers, so its summary can always be replayed from them (Dec 31:
            # a second run's answers were dropped because the first run's were already saved)
            run_answers = a.answers / f"{a.node}-{a.set}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
        llm = RecordedLlm(a.replay) if a.replay else Recorder(gem, run_answers)  # type: ignore[arg-type,assignment]
    # every call is metered, the failed ones too (billed tokens, or the call's worst case when unknown)
    meter = Metered(llm)
    summary: dict = {"node": mod.VERSION, "fingerprint": node_fingerprint(a.node), "set": a.set, "cases": {}}  # type: ignore[type-arg]
    if a.project:
        summary["answers"] = str(run_answers)
    for name, inp in cases:
        if a.project and meter.spent_usd + worst[name] > a.max_usd:
            print(
                f"stopping before {name}: spent ${meter.spent_usd:.4f}, one more call could exceed the cap",
                file=sys.stderr,
            )
            break
        meter.unknown_cost_usd = worst.get(name, 0.0) if a.project else 0.0  # replays cost nothing
        first = len(meter.calls)
        try:
            p = mod.propose(inp, meter)
        except Exception as e:
            summary["cases"][name] = {"error": f"{type(e).__name__}: {e}"[:300], "calls": meter.calls[first:]}
            print(f"{name:26s} ERROR {summary['cases'][name]['error']}")
            continue
        rev = _reviewed(inp.video_id)
        rej = [{"kind": r["kind"], "why": r["why"]} for r in p.rejected]
        if a.node == "card-text":
            s = {"set": a.set, **score_card_text(p, rev, inp), "rejected": rej,  # type: ignore[arg-type]
                 "proposed": [(c.start, c.title, len(c.lines), c.duration) for c in p.cards],  # type: ignore[attr-defined]
                 "usage": p.usage.__dict__, "model": p.model}  # fmt: skip
            summary["cases"][name] = s
            k = s["cards"]
            print(f"{name:26s} [{a.set:8s}] cards recall {k['recall']:.2f} precision {k['precision']:.2f} err {k['median_start_error_s']}"
                  f" titles {k['title_agreement']:.2f} line F1 {k['line_f1']:.2f} facts {k['facts_matched']}/{k['facts_reviewed']}"
                  f" | lines kept {s['lines_kept']}/{s['lines_proposed']} | violations {s['contact_violations']}+{s['overlap_violations']}")  # fmt: skip
            continue
        if a.node == "broll":
            s = {"set": a.set, **score_broll(p, rev, inp), "rejected": rej,  # type: ignore[arg-type]
                 "proposed": [(b.phrase_start, b.sentence_end, b.emotion) for b in p.broll],  # type: ignore[attr-defined]
                 "usage": p.usage.__dict__, "model": p.model}  # fmt: skip
            summary["cases"][name] = s
            k = s["broll"]
            print(f"{name:26s} [{a.set:8s}] B-roll IoU {k['iou']:.2f} recall {k['recall']:.2f} precision {k['precision']:.2f}"
                  f" {k['proposed']}/{k['reviewed']} | emotion {k['emotion']:.2f} | violations {s['violations']} | rejected {len(p.rejected)}")  # fmt: skip
            continue
        if a.node == "chapters":
            s = {"set": a.set, **score_chapters(p, rev), "rejected": [{"kind": r["kind"], "why": r["why"]} for r in p.rejected],
                 "proposed": {"sign_panel": p.sign_panel.model_dump() if p.sign_panel else None,
                              "chapters": [(c.start, c.title) for c in p.chapters]},
                 "usage": p.usage.__dict__, "model": p.model}  # fmt: skip
            summary["cases"][name] = s
            ch = s["chapters"]
            print(f"{name:26s} [{a.set:8s}] sign {s['sign']['proposed']} ({'ok' if s['sign']['correct'] else 'WRONG'}, panel err {s['sign']['panel_error_s']})"
                  f" | chapters recall {ch['recall']:.2f} precision {ch['precision']:.2f} err {ch['median_start_error_s']} titles {ch['title_agreement']:.2f}")  # fmt: skip
            continue
        s = {
            "set": a.set,
            "card_drawing": spans_score([(t.start, t.end) for t in p.card_drawing],
                                        [(t["start"], t["end"]) for t in rev.get("card_drawing", [])]),
            "retakes": retakes_score([(t.start, t.end) for t in p.retakes],
                                     [(t["start"], t["end"]) for t in rev.get("retakes", [])]),
            "rejected": [{"kind": r["kind"], "why": r["why"]} for r in p.rejected],
            "proposed": {"retakes": [(t.start, t.end) for t in p.retakes],
                         "card_drawing": [(t.start, t.end) for t in p.card_drawing]},
            "usage": p.usage.__dict__, "model": p.model,
        }  # fmt: skip
        summary["cases"][name] = s
        cd, rt = s["card_drawing"], s["retakes"]
        print(f"{name:26s} [{s['set']:8s}] card IoU {cd['iou']:.2f} recall {cd['recall']:.2f} precision {cd['precision']:.2f}"
              f" | retakes matched {rt['matched']} false {rt['false_cuts']} missed {rt['missed']} | rejected {len(p.rejected)}")  # fmt: skip
    costs = [c["usage"]["cost_usd"] for c in summary["cases"].values() if "usage" in c]
    failed = [c for c in meter.calls if not c["ok"]]
    summary["spent_usd"] = meter.spent_usd  # every call, failed ones included
    summary["calls"] = {"total": len(meter.calls), "failed": len(failed)}
    if a.project:
        print(
            f"cost: ${meter.spent_usd:.4f} for {len(meter.calls)} calls ({len(failed)} failed, counted too)"
        )
    else:
        print(
            "cost:",
            f"unknown (no SHREE_LLM_PRICE_{mod.TIER.upper()})" if None in costs else f"${sum(costs):.4f}",
        )
    ok = {k: v for k, v in summary["cases"].items() if "error" not in v}
    judge_fn = {"chapters": judge_chapters, "card-text": judge_card_text, "broll": judge_broll}.get(
        a.node, judge
    )
    summary["judgement"] = judge_fn(summary["cases"]) if ok else {"PASS": False}
    if any("error" in v for v in summary["cases"].values()):
        summary["judgement"]["valid_json_all"] = False
        summary["judgement"]["PASS"] = False
    print(
        f"node {mod.VERSION} fingerprint {summary['fingerprint']} set {a.set}:",
        json.dumps(summary["judgement"]),
    )
    if a.out:
        a.out.write_text(json.dumps(summary, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
