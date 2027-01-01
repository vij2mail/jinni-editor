# ruff: noqa: E501
"""End-to-end, offline: the card-drawing confirmation workflow (owner decisions Dec 31, 2026, 19:54).

The same in-process DEV chain as ``test_e2e_flow.py`` (uploader -> intake-api -> callback-api -> stub jobs ->
review-ui with IAP -> approval node -> delivery), with one difference: assets-job's stub ALSO runs the real
plan builder (``shree_media.plan.build``, as assets-job calls it: ``cards_clear_of_card_drawing=True``) on the
committed decisions and the stub analysis, and keeps what it placed in ``plan-check.json``. So the tests see
the B-roll and info cards each run really gets.

1. A new cloud run defaults to UNVERIFIED card drawing (the decisions file does not state it, no review):
   no B-roll, no info cards, the reason in the plan notes and the run's log, the overlay shadow nodes skipped.
2. After the render, a changed card-drawing version is "Save and reprocess from decisions" (one form): the
   committed decisions never change; the NEW run reuses intake + analysis, gets the old decisions with the
   confirmed spans, and places B-roll and cards clear of every span. The old run and its outputs stay.
3. Zero spans need "There is no card drawing in this recording" as well; non-reviewers are refused.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from shree_contracts import (
    CardDrawingReview,
    EditDecisions,
    JobName,
    Pauses,
    Phase,
    PhaseManifest,
    ReviewAction,
    ReviewDoc,
    Sections,
    Words,
)
from shree_orchestrator.card_drawing import CLOUD_DEFAULT_NOTE, OVERLAYS_OFF_NOTE
from shree_orchestrator.delivery import output_uris
from shree_orchestrator.layout import manifest_uri

sys.path.insert(0, str(Path(__file__).resolve().parent))  # the chain and its fakes (--import-mode=importlib)
from test_e2e_flow import OUT, WORK, Chain, E2EJobs, analysis, sections

ROOT = Path(__file__).resolve().parents[2]
CLIP = "broll/Happiness/new-job.mp4"


class PlanJobs(E2EJobs):
    """E2EJobs whose assets stub also builds the real plan from the committed decisions (plan-check.json)."""

    def _work(self, args: Any) -> Any:
        base = super()._work(args)
        if args.job is not JobName.ASSETS:
            return base

        def work(ctx: Any) -> None:
            base(ctx)
            from shree_media.plan.build import Inputs, build

            m = ctx.phase_manifest(Phase.DECISIONS)
            decisions = EditDecisions.model_validate_json(ctx.storage.read_bytes(m.outputs[0].uri))
            files = analysis(args.video_id, self.sha)
            pauses = [(p.start, p.end) for p in Pauses.model_validate_json(files["pauses.json"]).pauses]
            shimmer = json.loads(
                (ROOT / "jobs/shree_jobs/data/approved_shimmer.json").read_text(encoding="utf-8")
            )
            edit = build(
                Inputs(
                    video_id=args.video_id, source_sha256=self.sha, source_file="reading.mov", fps=30.0,
                    width=1920, height=1080, duration=100.0,
                    sections=Sections.model_validate_json(sections(args.video_id, self.sha)), trim_pauses=[],
                    pauses=pauses, words=Words.model_validate_json(files["words.json"]), decisions=decisions,
                    beauty_preset={"name": "Shimmer", **shimmer["parameters"]},
                    pro_preset=json.loads((ROOT / "media/shree_media/data/preset_pro.json").read_text(encoding="utf-8")),
                    speech_16k=np.full(100 * 16000, 0.02, np.float32), cards_clear_of_card_drawing=True,
                ),
                card_size=lambda t: (600, 400), keyword_size=lambda w, p, s: (200, 130),
            )  # fmt: skip
            check = {
                "card_drawing_status": decisions.card_drawing_status,
                "card_drawing": [(c.start, c.end) for c in decisions.card_drawing],
                "broll": [(b.source_start, b.source_end) for b in edit.effects.broll],
                "cards": [
                    (g.source_start, g.source_end, g.text.title if g.text else "")
                    for g in edit.effects.graphics
                    if g.type.value == "info_card"
                ],
                "skipped": edit.skipped,
                "skipped_cards": edit.skipped_cards,
                "overlays": edit.overlays,
                "effects_notes": edit.effects.notes,
                "plan_notes": edit.plan.notes,
            }
            (ctx.out_dir / "plan-check.json").write_text(json.dumps(check, ensure_ascii=False))

        return work


def file_decisions(c: Chain) -> EditDecisions:
    """The reviewed decisions file as committed from the laptop: spans, B-roll and cards, NO status key."""
    return EditDecisions.model_validate_json(json.dumps({
        "videoId": c.video, "sourceSha256": c.sha, "reading": "Singh (Leo) 2027 (reviewed)",
        "card_drawing": [{"start": 31.0, "end": 38.0, "reason": "shuffle (from the file, unchecked)"}],
        "cards": [{"start": 34.0, "title": "OBSTACLES", "lines": ["patience", "trust"]},
                  {"start": 41.35, "title": "CAREER", "lines": ["new job", "growth"]}],
        "broll": [{"phrase_start": 30.75, "sentence_end": 33.15, "phrase": "चलिए कार्ड निकालते हैं", "emotion": "Happiness",
                   "moment": "shuffling", "clip": CLIP, "clip_duration": 12.0},
                  {"phrase_start": 41.35, "sentence_end": 43.75, "phrase": "करियर की बात करें", "emotion": "Happiness",
                   "moment": "new job", "clip": CLIP, "clip_duration": 12.0}],
    }))  # fmt: skip


def plan_check(c: Chain, run: str) -> dict[str, Any]:
    m = PhaseManifest.model_validate_json(
        c.storage.read_bytes(manifest_uri(f"{WORK}/{c.video}/{run}", Phase.ASSETS))
    )
    return dict(
        json.loads(c.storage.read_bytes(next(o.uri for o in m.outputs if o.uri.endswith("plan-check.json"))))
    )


def committed(c: Chain, run: str) -> tuple[PhaseManifest, bytes]:
    m = PhaseManifest.model_validate_json(
        c.storage.read_bytes(manifest_uri(f"{WORK}/{c.video}/{run}", Phase.DECISIONS))
    )
    return m, c.storage.read_bytes(m.outputs[0].uri)


def overlaps(a: float, b: float, spans: list[list[float]]) -> bool:
    return any(a < e and s < b for s, e in spans)


def test_new_cloud_run_is_unverified_and_a_change_after_render_reprocesses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = Chain(tmp_path, monkeypatch, jobs=PlanJobs)
    c.to_decisions()
    v, run = c.video, c.run
    assert c.orch()["state"] == "waiting" and c.orch()["step"] == "decisions"

    # non-reviewers: refused (IAP + the reviewers list); a zero-span save without the extra tick: refused
    assert c.ui_get(f"/runs/{run}/card-drawing", email="stranger@example.com").status_code == 403
    assert (
        c.ui_post(
            f"/runs/{run}/card-drawing", c.card_drawing_form([c.shuffle()]), email="stranger@example.com"
        ).status_code
        == 403
    )
    r = c.ui_post(f"/runs/{run}/card-drawing", c.card_drawing_form([]))
    assert r.status_code == 400 and "There is no card drawing in this recording" in r.text.replace(
        "&#39;", "'"
    )
    assert not c.card_reviews.history(v)

    # 1. the reviewed file arrives WITHOUT "card_drawing_status" and nobody confirmed anything in review-ui:
    #    a new cloud run -> committed UNVERIFIED (its spans kept), no B-roll, no info cards, noted everywhere
    c.reviewed.decisions = reviewed = file_decisions(c)
    c.drive()
    assert c.orch()["state"] == "awaiting_approval", c.orch()
    dm, old_bytes = committed(c, run)
    old = EditDecisions.model_validate_json(old_bytes)
    assert old.card_drawing_status == "unverified" and old.card_drawing == reviewed.card_drawing
    assert old.broll == reviewed.broll and old.cards == reviewed.cards  # kept for later; not placed
    assert dm.attempt.endswith("+card-drawing:unverified")
    check = plan_check(c, run)
    assert check["broll"] == [] and check["cards"] == [] and check["overlays"].startswith("off")
    assert (
        "card-drawing timing unverified" in check["effects_notes"]
        and "card-drawing timing unverified" in check["plan_notes"]
    )
    assert len(check["skipped"]) == 2 and len(check["skipped_cards"]) == 2
    assert any(OVERLAYS_OFF_NOTE in line and CLOUD_DEFAULT_NOTE in line for line in c.logs)
    assert sorted(c.llm.calls) == [
        "chapters",
        "retakes",
    ]  # the overlay nodes (card-text, broll): skipped, unpaid
    page = c.ui_get(f"/runs/{run}/card-drawing").text
    assert "unverified" in page and "Save and reprocess from decisions" in page

    # 2. after the render: the reviewer corrects the span; "Save and reprocess from decisions" is the only way
    span = c.shuffle()
    r = c.ui_post(f"/runs/{run}/card-drawing", c.card_drawing_form([span]))  # no "Start a NEW run" tick
    assert r.status_code == 400 and "Start a NEW run" in r.text and not c.card_reviews.history(v)
    before = c.storage.snapshot()
    calls_before = len(c.jobs.calls)
    r = c.ui_post(f"/runs/{run}/card-drawing", c.card_drawing_form([span], new_run=True))
    assert r.status_code == 303 and r.headers["location"] == f"/runs/{run}?done=reprocess", r.text
    (version,) = c.card_reviews.history(v)
    assert isinstance(version, CardDrawingReview) and [(s.start, s.end) for s in version.spans] == [span]
    (req,) = [ReviewDoc.model_validate(d) for d in c.db.collection("reviews").store.values()]
    assert req.action is ReviewAction.REPROCESS and req.reprocess_from is Phase.DECISIONS
    assert req.card_drawing_review == version.review_id and req.reprocess_estimate_usd is not None
    assert c.storage.snapshot() == before  # review-ui wrote nothing to Cloud Storage

    # the approval node (next sweep) forks the NEW run and commits its decisions; the sweeps then drive it
    assert c.sweep()[run] == "reprocessed"
    new = str(c.doc("review_actions", req.review_id)["new_run"])
    assert c.doc("review_actions", req.review_id)["card_drawing_review"] == version.review_id
    assert c.doc("videos", v)["current_run"] == new and c.orch(new)["cloud"] is True
    c.drive()
    assert c.orch(new)["state"] == "awaiting_approval", c.orch(new)
    assert c.orch()["state"] == "reprocessed"

    # intake + analysis reused (new manifests listing the same files, no job started); decisions carried;
    # assets, the preflight checks, the render and final QC ran again
    new_calls = c.jobs.calls[calls_before:]
    assert {a.run_id for a in new_calls} == {new}
    assert [a.job for a in new_calls if a.stage is None] == [JobName.ASSETS, JobName.RENDER, JobName.QC]
    assert not [a for a in new_calls if a.job in (JobName.INTAKE, JobName.ANALYZE)]
    for phase in (Phase.INTAKE, Phase.ANALYSIS):
        mine = PhaseManifest.model_validate_json(
            c.storage.read_bytes(manifest_uri(f"{WORK}/{v}/{new}", phase))
        )
        theirs = PhaseManifest.model_validate_json(
            c.storage.read_bytes(manifest_uri(f"{WORK}/{v}/{run}", phase))
        )
        assert (
            mine.outputs == theirs.outputs and mine.attempt.startswith(f"fork:{run}:") and mine.cost_usd == 0
        )
    ndm, new_bytes = committed(c, new)
    carried = EditDecisions.model_validate_json(new_bytes)
    assert ndm.attempt == f"orchestrator:reprocess:{run}+card-drawing:{version.review_id}"
    assert carried.card_drawing_confirmed and carried.card_drawing_review == version.review_id
    assert [(s.start, s.end) for s in carried.card_drawing] == [span]
    assert carried.model_dump(
        exclude={"card_drawing", "card_drawing_status", "card_drawing_review"}
    ) == old.model_dump(
        exclude={"card_drawing", "card_drawing_status", "card_drawing_review"}
    )  # everything else: the old run's

    # the new run's plan: B-roll and info cards placed, never over the confirmed span (the ones that would
    # be are skipped, with why)
    check = plan_check(c, new)
    spans = check["card_drawing"]
    assert check["overlays"] == "on" and check["card_drawing_status"] == "confirmed"
    assert check["broll"] and check["cards"]
    assert not any(overlaps(a, b, spans) for a, b in check["broll"])
    assert not any(overlaps(a, b, spans) for a, b, _ in check["cards"])
    assert [t for *_, t in check["cards"]] == ["CAREER"] and "'OBSTACLES'" in check["skipped_cards"][0]
    assert any("shuffling" in s for s in check["skipped"])

    # the old run: every object as it was (its decisions included), nothing overwritten anywhere
    assert committed(c, run)[1] == old_bytes
    c.check_never_overwritten(before)

    # 3. the new run is approved and delivered; its card drawing can no longer change (delivered outputs stay)
    render = c.render(new)
    r = c.ui_review(
        new, {"action": "approve", "render_sha256": render.sha256, "confirm": "watched", "notes": "good"}
    )
    assert r.status_code == 303
    assert c.sweep()[new] == "delivered"
    video_uri, report_uri = output_uris(OUT, v, new)
    assert c.doc("videos", v)["delivery"]["uri"] == video_uri
    delivered = c.storage.snapshot(f"{OUT}/")
    assert sorted(delivered) == sorted([video_uri, report_uri])
    r = c.ui_post(f"/runs/{new}/card-drawing", c.card_drawing_form([], none=True, new_run=True))
    assert r.status_code == 409 and "delivered" in r.text
    assert len(c.card_reviews.history(v)) == 1 and len(c.db.collection("reviews").store) == 2
    assert c.storage.snapshot(f"{OUT}/") == delivered  # a delivered output is never replaced
    c.check_never_overwritten(before, delivered)


def test_no_card_drawing_confirmed_while_waiting_turns_overlays_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Zero spans: refused without 'There is no card drawing in this recording', accepted with it; the
    decisions are then committed confirmed with no spans, and B-roll and cards are placed."""
    c = Chain(tmp_path, monkeypatch, jobs=PlanJobs)
    c.to_decisions()
    v, run = c.video, c.run
    assert c.ui_post(f"/runs/{run}/card-drawing", c.card_drawing_form([])).status_code == 400
    r = c.ui_post(f"/runs/{run}/card-drawing", c.card_drawing_form([], none=True))
    assert r.status_code == 303 and r.headers["location"] == f"/runs/{run}/card-drawing?done=saved"
    (version,) = c.card_reviews.history(v)
    assert version.spans == [] and version.no_card_drawing_confirmed
    assert not c.db.collection("reviews").store  # before the decisions: a plain save, no reprocess

    c.reviewed.decisions = file_decisions(c)
    c.drive()
    assert c.orch()["state"] == "awaiting_approval", c.orch()
    d = EditDecisions.model_validate_json(committed(c, run)[1])
    assert d.card_drawing == [] and d.card_drawing_confirmed and d.card_drawing_review == version.review_id
    check = plan_check(c, run)
    assert check["overlays"] == "on" and len(check["broll"]) == 2 and len(check["cards"]) == 2
    assert sorted(c.llm.calls) == sorted(["retakes", "chapters", "card-text", "broll"])
    assert any("no card drawing in this recording (explicitly confirmed)" in line for line in c.logs)
