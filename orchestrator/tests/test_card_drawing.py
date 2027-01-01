"""Card-drawing spans from the manual review (owner decision Dec 31, 2026): the newest confirmed
CardDrawingReview supplies the decisions' card_drawing; unverified timing keeps overlays (and the shadow
nodes that propose them) off; suggestions never reach the decisions by themselves."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from shree_contracts import CardDrawingReview, EditDecisions
from shree_jobs.runtime import LocalStorage
from shree_orchestrator.card_drawing import (
    OVERLAYS_OFF_NOTE,
    FirestoreCardDrawingReviews,
    MemoryCardDrawingReviews,
    ReviewedCardDrawing,
    apply_review,
    confirmed_decisions,
    explicitly_confirmed,
    newest,
    read_suggestions,
    suggestions_uri,
)
from shree_orchestrator.decisions import Decided, DecisionContext, DecisionError, commit
from shree_orchestrator.fakes import Client
from shree_orchestrator.nodes.llm import RecordedLlm
from shree_orchestrator.nodes.shadow import ShadowDecisions, shadow_uri

V = "c" * 32
SHA = "d" * 64
T0 = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)


def review(n: int, spans: list[tuple[float, float]], *, sha: str = SHA, video: str = V,
           none: bool | None = None, version: int = 2) -> CardDrawingReview:  # fmt: skip
    return CardDrawingReview(
        review_id=f"run-0001.{n:04d}.card-drawing", video_id=video, run_id="run-0001", source_sha256=sha,
        spans=[{"start": a, "end": b, "reason": f"pull {i}"} for i, (a, b) in enumerate(spans)],
        reading_start=15.0, reading_end=800.0, source="manual", confirmed=True, reviewer="owner@example.com",
        notes="checked against the proxy", at=T0 + timedelta(minutes=n), schemaVersion=version,
        no_card_drawing_confirmed=(not spans and version >= 2) if none is None else none,
    )  # fmt: skip


def decisions(**over: object) -> EditDecisions:
    return EditDecisions.model_validate(
        {"videoId": V, "sourceSha256": SHA, "card_drawing": [{"start": 100.0, "end": 110.0}]} | over
    )


def test_newest_review_for_the_same_recording_wins() -> None:
    reviews = MemoryCardDrawingReviews(
        [review(1, [(50, 60)]), review(3, [(70, 80)], sha="e" * 64), review(2, [(90, 95), (120, 130)])]
    )
    assert [r.review_id[-17:-13] for r in reviews.history(V)] == ["0003", "0002", "0001"]
    current = newest(reviews, V, SHA)
    assert current is not None and current.review_id.endswith("0002.card-drawing")  # 0003: another file
    assert newest(reviews, "f" * 32, SHA) is None


def test_a_review_supplies_confirmed_card_drawing() -> None:
    d, note = confirmed_decisions(decisions(card_drawing_status="unverified"),
                                  MemoryCardDrawingReviews([review(1, [(90, 95), (120, 130)])]))  # fmt: skip
    assert [(c.start, c.end) for c in d.card_drawing] == [(90, 95), (120, 130)]
    assert d.card_drawing_status == "confirmed" and d.card_drawing_review == "run-0001.0001.card-drawing"
    assert note and "2 span(s) confirmed by owner@example.com" in note
    # no review: a reviewed file stays confirmed (as today), an unverified one stays unverified, noted
    same, note = confirmed_decisions(decisions(), MemoryCardDrawingReviews([]))
    assert same == decisions() and note is None
    off, note = confirmed_decisions(decisions(card_drawing_status="unverified"), None)
    assert off.card_drawing_status == "unverified" and note == OVERLAYS_OFF_NOTE
    # removing every span is a valid confirmed version only with "no card drawing here" confirmed
    empty, note = confirmed_decisions(decisions(), MemoryCardDrawingReviews([review(1, [])]))
    assert empty.card_drawing == [] and empty.card_drawing_confirmed
    assert note and "no card drawing in this recording (explicitly confirmed)" in note
    # a version-1 record with no spans (saved before that rule) confirms nothing, and hides older versions
    legacy = MemoryCardDrawingReviews([review(1, [(50, 60)]), review(2, [], version=1)])
    off, note = confirmed_decisions(decisions(), legacy)
    assert off.card_drawing_status == "unverified" and off.card_drawing_review is None
    assert off.card_drawing == decisions().card_drawing and note and "no 'no card drawing'" in note
    with pytest.raises(DecisionError, match="no 'no card drawing' confirmation"):
        apply_review(decisions(), review(2, [], version=1))
    with pytest.raises(DecisionError, match="another recording"):
        apply_review(decisions(), review(1, [(50, 60)], sha="e" * 64))


def test_new_cloud_runs_default_to_unverified() -> None:
    """Owner decision Dec 31, 2026 (19:54): for a cloud run, card drawing is confirmed only by a review or by
    the decisions file stating "card_drawing_status": "confirmed" itself; the contract's default does not."""
    file_bytes = decisions().model_dump_json()  # a reviewed file as committed from the laptop: no key
    plain = EditDecisions.model_validate_json(file_bytes)
    off, note = confirmed_decisions(plain, MemoryCardDrawingReviews([]), cloud=True)
    assert off.card_drawing_status == "unverified" and off.card_drawing == plain.card_drawing
    assert note and OVERLAYS_OFF_NOTE in note and "new cloud run" in note
    assert json.loads(off.model_dump_json())["card_drawing_status"] == "unverified"
    # the file states it: confirmed (and its bytes are what it says)
    marked = EditDecisions.model_validate_json(file_bytes[:-1] + ', "card_drawing_status": "confirmed"}')
    assert explicitly_confirmed(marked) and not explicitly_confirmed(plain)
    kept, note = confirmed_decisions(marked, None, cloud=True)
    assert kept.card_drawing_confirmed and note and "confirmed by the decisions file" in note
    # a confirming review wins either way; an explicit "unverified" stays unverified
    rev, _ = confirmed_decisions(plain, MemoryCardDrawingReviews([review(1, [(300, 310)])]), cloud=True)
    assert rev.card_drawing_review == "run-0001.0001.card-drawing" and rev.card_drawing_confirmed
    still, _ = confirmed_decisions(decisions(card_drawing_status="unverified"), None, cloud=True)
    assert still.card_drawing_status == "unverified"
    # laptop (not cloud) runs: unchanged, byte for byte
    same, note = confirmed_decisions(plain, MemoryCardDrawingReviews([]))
    assert same.model_dump_json() == file_bytes and note is None


def test_the_wrapper_asks_per_run_whether_it_is_a_cloud_run(tmp_path: Path) -> None:
    st = LocalStorage(tmp_path)

    class File:
        def decide(self, ctx: DecisionContext) -> Decided | None:
            return Decided(decisions(), "file:c.json")

    src = ReviewedCardDrawing(File(), MemoryCardDrawingReviews([]), cloud=lambda run: run == "cloud-run-1")
    laptop = src.decide(DecisionContext(V, "dev-run-01", f"gs://w/{V}/dev-run-01", st))
    cloud = src.decide(DecisionContext(V, "cloud-run-1", f"gs://w/{V}/cloud-run-1", st))
    assert laptop is not None and laptop.decisions.card_drawing_confirmed and laptop.source == "file:c.json"
    assert cloud is not None and cloud.decisions.card_drawing_status == "unverified"
    assert cloud.source == "file:c.json+card-drawing:unverified" and "new cloud run" in cloud.notes[0]


def test_wrapped_source_commits_the_reviewed_spans(tmp_path: Path) -> None:
    st = LocalStorage(tmp_path)
    ctx = DecisionContext(V, "run-0001", f"gs://w/{V}/run-0001", st)

    class File:
        def decide(self, ctx: DecisionContext) -> Decided | None:
            return Decided(decisions(), "file:c.json")

    src = ReviewedCardDrawing(File(), MemoryCardDrawingReviews([review(1, [(200, 240)])]))
    d = src.decide(ctx)
    assert d is not None and d.source == "file:c.json+card-drawing:run-0001.0001.card-drawing"
    m = commit(ctx, d, None)
    committed = EditDecisions.model_validate_json(st.read_bytes(m.outputs[0].uri))
    assert [(c.start, c.end) for c in committed.card_drawing] == [(200, 240)]
    assert committed.card_drawing_review == "run-0001.0001.card-drawing"

    class Nothing:
        def decide(self, ctx: DecisionContext) -> Decided | None:
            return None

    assert ReviewedCardDrawing(Nothing(), None).decide(ctx) is None  # the run keeps waiting


def test_firestore_reader_ignores_records_that_are_not_reviews() -> None:
    db = Client()
    good = review(1, [(50, 60)])
    db.collection("card_drawing_reviews").document(good.review_id).create(good.model_dump())
    db.collection("card_drawing_reviews").document("junk").create({"video_id": V, "spans": "x"})
    assert [r.review_id for r in FirestoreCardDrawingReviews(db).history(V)] == [good.review_id]
    assert FirestoreCardDrawingReviews(project="p")._client is None  # no client until first use


def test_suggestions_are_read_from_the_shadow_retakes_output(tmp_path: Path) -> None:
    st, prefix = LocalStorage(tmp_path), f"gs://w/{V}/run-0001"
    assert read_suggestions(st, prefix) is None
    record = {"node": "retakes", "card_drawing": [{"start": 300.0, "end": 310.0, "reason": "card pulled"},
                                                   {"start": 100.0, "end": 104.5, "reason": "clarifier"},
                                                   {"start": "x", "end": 1}]}  # fmt: skip
    st.write_bytes(suggestions_uri(prefix), json.dumps(record).encode(), "application/json")
    s = read_suggestions(st, prefix)
    assert s is not None and [(x["start"], x["end"]) for x in s.spans] == [(100.0, 104.5), (300.0, 310.0)]
    assert len(s.sha256) == 64 and s.error is None


def test_shadow_overlay_nodes_are_skipped_while_card_drawing_is_unverified(tmp_path: Path) -> None:
    st = LocalStorage(tmp_path)
    ctx = DecisionContext(V, "run-0001", f"gs://w/{V}/run-0001", st)

    class Unverified:
        def decide(self, ctx: DecisionContext) -> Decided | None:
            return Decided(decisions(card_drawing_status="unverified"), "file:c.json")

    llm = RecordedLlm(answers={})
    d = ShadowDecisions(Unverified(), llm, nodes=["card-text", "broll"], library=None).decide(ctx)
    assert d is not None
    for node in ("card-text", "broll"):
        rec = json.loads(st.read_bytes(shadow_uri(ctx, node)))
        assert rec["calls"] == 0 and "unverified" in rec["skipped"]
        assert f"shadow {node}: skipped (card-drawing timing unverified)" in d.notes
    assert d.cost_usd == 0


def test_the_contract_bounds_match_the_retakes_node() -> None:
    from shree_contracts import CARD_DRAWING_MAX_S, CARD_DRAWING_MIN_S
    from shree_orchestrator.nodes import retakes

    assert (CARD_DRAWING_MIN_S, CARD_DRAWING_MAX_S) == (retakes.CARD_MIN_S, retakes.CARD_MAX_S)
