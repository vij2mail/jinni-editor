# ruff: noqa: E501
"""Shadow evaluation of an LLM node (M3) on the reviewed recordings: the node proposes, code validates,
and the proposal is scored against the reviewed decisions (the authority). Nothing is committed to a run.

Inputs come from the private golden packages (transcripts never live in this repo):
  --timing  the timing-v1 package (9 DEV recordings + Gemini; shree_evals.golden_timing)
  --golden  the golden v1 package (Cancer)
Reviewed decisions: scripts/dev/decisions/<video>.json (+ evals/shadow/reviewed_extra.json for Cancer).

  python scripts/dev/shadow_eval.py retakes --timing .golden-timing --golden .golden --dry-run
  python scripts/dev/shadow_eval.py retakes ... --project jinni-editor-dev --answers .shadow/answers   (PAID)
  python scripts/dev/shadow_eval.py retakes ... --replay .shadow/answers                              (free)

A paid run needs SHREE_LLM_MODEL_PRO (and SHREE_LLM_PRICE_PRO="in,out" USD per 1M tokens for the cost line)
and Vertex AI credentials. Answers are saved create-only, so re-scoring never pays twice. The summary
(--out) holds scores and times only, never transcript text.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from shree_contracts import AsrTranscript, Pauses
from shree_contracts.analysis import Pause
from shree_media.align import CLOUD, align
from shree_media.plan.sentences import build_sentences
from shree_orchestrator.nodes import retakes
from shree_orchestrator.nodes.llm import RecordedLlm, Recorder, VertexGemini
from shree_orchestrator.nodes.score import retakes_score, spans_score
from shree_orchestrator.nodes.timeline import NodeInput

ROOT = Path(__file__).resolve().parents[2]
CANCER = "806f84b81b9a403ba2d08a430cd56f2c"
# the five recordings the owner reviewed first (issue #29/#30): tune on these; the rest is held out
DEV_SET = {"gemini-x1", "dev-leo-7836eb1b", "dev-taurus-0e16025f", "dev-virgo-50438455", "cancer"}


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
    ap.add_argument("node", choices=["retakes"])
    ap.add_argument("--timing", type=Path)
    ap.add_argument("--golden", type=Path)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="build the prompts only (free)")
    mode.add_argument("--project", help="Vertex AI project for a PAID run")
    mode.add_argument("--replay", type=Path, help="score saved answers (free)")
    ap.add_argument("--answers", type=Path, default=Path(".shadow/answers"))
    ap.add_argument("--only", nargs="*", help="case names to run")
    ap.add_argument("--out", type=Path)
    a = ap.parse_args(argv)
    cases = [(n, i) for n, i in _inputs(a.timing, a.golden) if not a.only or n in a.only]
    if not cases:
        print("no inputs: give --timing and/or --golden", file=sys.stderr)
        return 2
    if a.dry_run:
        tot = 0
        for name, inp in cases:
            chars = len(retakes.SYSTEM) + len(retakes.prompt(inp))
            tot += chars
            print(f"{name:26s} sentences {len(inp.reading_sentences()):4d}  prompt {chars:7d} chars")
        print(f"total {tot} chars for {len(cases)} calls (Devanagari: roughly 1 token per 2-3 chars)")
        return 0
    llm = RecordedLlm(a.replay) if a.replay else Recorder(VertexGemini(a.project), a.answers)
    summary = {"node": retakes.VERSION, "cases": {}}
    for name, inp in cases:
        p = retakes.propose(inp, llm)
        rev = _reviewed(inp.video_id)
        s = {
            "set": "dev" if name in DEV_SET else "held-out",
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
    costs = [c["usage"]["cost_usd"] for c in summary["cases"].values()]
    print("cost:", "unknown (no SHREE_LLM_PRICE_PRO)" if None in costs else f"${sum(costs):.4f}")
    if a.out:
        a.out.write_text(json.dumps(summary, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
