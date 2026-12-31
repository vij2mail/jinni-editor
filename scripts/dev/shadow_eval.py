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

A paid run needs SHREE_LLM_MODEL_PRO, SHREE_LLM_PRICE_PRO="in,out" (USD per 1M tokens, reasoning billed as
output) and Vertex AI credentials. Before the first call it checks the WORST case against --max-usd: every
call's prompt at 1 token per 2 characters plus the full max_output_tokens budget (response + reasoning);
it refuses to start if that could exceed the cap, and stops early if the spend so far plus one more
worst-case call would. Answers are saved create-only, so re-scoring never pays twice. The summary (--out)
holds scores and times only, never transcript text. Criteria: evals/shadow/criteria_retakes.json (fixed
before the first run); --set dev for tuning, --set held-out once with the frozen node version.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

from shree_contracts import AsrTranscript, Pauses
from shree_contracts.analysis import Pause
from shree_media.align import CLOUD, align
from shree_media.plan.sentences import build_sentences
from shree_orchestrator.nodes import chapters, retakes
from shree_orchestrator.nodes.llm import RecordedLlm, Recorder, VertexGemini, price_for
from shree_orchestrator.nodes.score import chapters_score, retakes_score, spans_score
from shree_orchestrator.nodes.timeline import NodeInput

ROOT = Path(__file__).resolve().parents[2]
CANCER = "806f84b81b9a403ba2d08a430cd56f2c"
CRITERIA = json.loads((ROOT / "evals/shadow/criteria_retakes.json").read_text(encoding="utf-8"))
CRITERIA_CH = json.loads((ROOT / "evals/shadow/criteria_chapters.json").read_text(encoding="utf-8"))
MODULES = {"retakes": retakes, "chapters": chapters}
CHARS_PER_TOKEN = 2.0  # conservative for Devanagari + timestamps (measured ratios are higher)


def node_fingerprint(node: str = "retakes") -> str:
    """Prompt + schema + validation thresholds: what the held-out run must not change."""
    src = (ROOT / f"orchestrator/shree_orchestrator/nodes/{node}.py").read_bytes()
    return hashlib.sha256(src).hexdigest()[:12]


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
    out["panel_ok"] = out["panel_within_tol"] >= c["sign"]["panel_within_tol_min"]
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


def judge(cases: dict) -> dict:  # type: ignore[type-arg]
    """The criteria applied to one set's results."""
    c, out = CRITERIA, {}
    false_cuts = sum(v["retakes"]["false_cuts"] for k, v in cases.items() if k != "cancer")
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
    cd = c["card_drawing"]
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
    out["PASS"] = all(
        v for k, v in out.items() if k.endswith("_ok") or k.startswith("retakes_") or k == "valid_json_all"
    )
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
    ap.add_argument("--max-output-tokens", type=int, default=16384,
                    help="response + reasoning budget per call (bounds the worst-case cost)")  # fmt: skip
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
    if a.dry_run:
        tot = 0
        for name, inp in cases:
            chars = len(mod.SYSTEM) + len(mod.prompt(inp))
            tot += chars
            print(f"{name:26s} sentences {len(inp.reading_sentences()):4d}  prompt {chars:7d} chars")
        print(f"total {tot} chars for {len(cases)} calls (Devanagari: roughly 1 token per 2-3 chars)")
        return 0
    gem = None
    worst: dict[str, float] = {}
    if a.project:
        price = price_for(mod.TIER)
        if price is None:
            print(f"set SHREE_LLM_PRICE_{mod.TIER.upper()}='<input>,<output>' (USD per 1M tokens) so the budget can be enforced",
                  file=sys.stderr)  # fmt: skip
            return 2
        gem = VertexGemini(a.project, thinking_level=a.thinking_level, max_output_tokens=a.max_output_tokens)
        for name, inp in cases:
            n_in = (len(mod.SYSTEM) + len(mod.prompt(inp)) + len(json.dumps(mod.SCHEMA))) / CHARS_PER_TOKEN
            worst[name] = (n_in * price[0] + gem.max_output_tokens * price[1]) / 1e6
        print(f"worst case: ${sum(worst.values()):.2f} for {len(cases)} calls (cap ${a.max_usd:.2f})")
        if sum(worst.values()) > a.max_usd:
            print(
                "refusing to start: the worst case could exceed the cap (lower --max-usd risk with --only)",
                file=sys.stderr,
            )
            return 3
    llm = RecordedLlm(a.replay) if a.replay else Recorder(gem, a.answers)  # type: ignore[arg-type]
    summary: dict = {"node": mod.VERSION, "fingerprint": node_fingerprint(a.node), "set": a.set, "cases": {}}  # type: ignore[type-arg]
    spent = 0.0
    for name, inp in cases:
        if a.project and spent + worst[name] > a.max_usd:
            print(
                f"stopping before {name}: spent ${spent:.4f}, one more call could exceed the cap",
                file=sys.stderr,
            )
            break
        try:
            p = mod.propose(inp, llm)
        except Exception as e:
            summary["cases"][name] = {"error": f"{type(e).__name__}: {e}"[:300]}
            print(f"{name:26s} ERROR {summary['cases'][name]['error']}")
            continue
        spent += p.usage.cost_usd or 0.0
        rev = _reviewed(inp.video_id)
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
    print("cost:", "unknown (no SHREE_LLM_PRICE_PRO)" if None in costs else f"${sum(costs):.4f}")
    ok = {k: v for k, v in summary["cases"].items() if "error" not in v}
    judge_fn = judge_chapters if a.node == "chapters" else judge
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
