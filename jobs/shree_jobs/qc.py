"""qc-job (M2-06): checks that keep a run honest, in the cloud.

Stage ``preflight`` (before any render spend; the orchestrator's preflight gate):

- ``rules``: the 5-assets package against the channel's editing rules (``freshcheck``): protected
  sections, only confirmed retakes cut (silence removal off), B-roll narration-synchronized and never
  over card handling, Shimmer with the approved settings on the reading only, cards, subtitles,
  cameras never upscaling, HQ_1080 delivery settings.
- ``cut``: every join of the cut on the original's own audio and words (``cutcheck``): no word
  clipped, joins in quiet audio.

The same checks as the laptop's ``dev_run validate-fresh`` / ``verify-cut``, on the same inputs, read
by their SHA-256 from the run's manifests. The approved Shimmer settings are those of the approved
package (``data/approved_shimmer.json``, kept equal to the fixture by a test), never the library's
copy, so the check cannot pass by comparing the preset with itself.

A FAIL is a result, not a job failure: the job succeeds and writes ``preflight.json`` with
``"result": "FAIL"``; the orchestrator stops the run (no retry, no render). Only a crash fails the job.

The final QC of the render against the original (stage None) follows in the next part of #25.
"""

from __future__ import annotations

import json
from importlib import resources
from typing import Any

from shree_contracts import EditDecisions, Phase, Words
from shree_contracts.analysis import Pauses

from shree_jobs.runtime.runner import JobContext

PREFLIGHT = "preflight"


def approved_shimmer() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(
        resources.files("shree_jobs.data").joinpath("approved_shimmer.json").read_text(encoding="utf-8")
    )
    return dict(data["parameters"])


def _outputs(ctx: JobContext, phase: Phase) -> dict[str, Any]:
    m = ctx.phase_manifest(phase)
    return {o.uri.rsplit("/", 1)[-1]: o for o in m.outputs if "/assets/" not in o.uri}


def _json(ctx: JobContext, f: Any) -> Any:
    return json.loads(ctx.fetch(f).read_text(encoding="utf-8"))


def rules(ctx: JobContext) -> dict[str, Any]:
    from shree_jobs.compare import verdict
    from shree_jobs.freshcheck import check

    assets, analysis = _outputs(ctx, Phase.ASSETS), _outputs(ctx, Phase.ANALYSIS)
    decided = next(iter(_outputs(ctx, Phase.DECISIONS).values()))
    decisions = EditDecisions.model_validate_json(ctx.fetch(decided, "decisions.json").read_bytes())
    words = Words.model_validate_json(ctx.fetch(analysis["words.json"]).read_bytes())
    pauses = Pauses.model_validate_json(ctx.fetch(analysis["pauses.json"]).read_bytes())
    checks = check(
        _json(ctx, assets["effects-plan.json"]), _json(ctx, assets["plan.json"]), decisions,
        srt=ctx.fetch(assets["subtitles.srt"]).read_text(encoding="utf-8"),
        validation=_json(ctx, assets["validation.json"]),
        pauses=[(p.start, p.end) for p in pauses.pauses],
        words=[(w.text, w.start, w.end) for w in words.words],
        approved_shimmer=approved_shimmer(),
    )  # fmt: skip
    return {"result": verdict(checks), "checks": [c.__dict__ for c in checks]}


def cut(ctx: JobContext) -> dict[str, Any]:
    from shree_media.audio import load_wav

    from shree_jobs.cutcheck import check_joins, room_tone

    plan = _json(ctx, _outputs(ctx, Phase.ASSETS)["plan.json"])
    keeps = [(k["start"], k["end"]) for k in plan["keepRanges"]]
    words = Words.model_validate_json(ctx.fetch(_outputs(ctx, Phase.ANALYSIS)["words.json"]).read_bytes())
    x, sr = load_wav(ctx.fetch(_outputs(ctx, Phase.INTAKE)["audio_plain.wav"]))
    joins = check_joins(keeps, x, sr, [(w.text, w.start, w.end) for w in words.words])
    floor, speech = room_tone(x, sr)
    statuses = {j.status for j in joins}
    result = "FAIL" if "FAIL" in statuses else "WARN" if "WARN" in statuses else "PASS"
    return {"result": result, "keep_ranges": keeps, "room_tone_db": round(floor, 1),
            "speech_threshold_db": round(speech, 1), "joins": [j.as_dict() for j in joins]}  # fmt: skip


def work(ctx: JobContext) -> None:
    if ctx.args.stage != PREFLIGHT:
        raise NotImplementedError("qc-job: only the preflight stage exists yet (final QC: #25, next part)")
    reports = {"rules": rules(ctx), "cut": cut(ctx)}
    for name, report in reports.items():
        (ctx.out_dir / f"{name}.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    summary = {
        "video": ctx.args.video_id, "run": ctx.args.run_id,
        "result": "FAIL" if any(r["result"] == "FAIL" for r in reports.values()) else
                  "WARN" if any(r["result"] == "WARN" for r in reports.values()) else "PASS",
        "checks": {name: r["result"] for name, r in reports.items()},
        "failed": {name: [c for c in r.get("checks", r.get("joins", [])) if c.get("status") == "FAIL"]
                   for name, r in reports.items() if r["result"] == "FAIL"},
    }  # fmt: skip
    (ctx.out_dir / "preflight.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"qc preflight {ctx.args.run_id}: {summary['result']} {summary['checks']}")
