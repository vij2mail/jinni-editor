# ruff: noqa: E501
"""e2e_dev.py without the cloud: argument guards, budget refusals, the LLM budget, the summary, the status and
the delivery checks (on LocalStorage + the Firestore fake, after a simulated approved + delivered run)."""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from shree_contracts import ReviewAction, ReviewDoc
from shree_jobs.runtime import LocalStorage
from shree_orchestrator.approval import ApprovalNode, FirestoreReviews
from shree_orchestrator.delivery import output_uris
from shree_orchestrator.fakes import Client
from shree_orchestrator.local import DEMO_VIDEO, LocalJobs, StaticDecisions, demo_decisions
from shree_orchestrator.nodes.llm import LlmAnswer, Usage
from shree_orchestrator.state import FirestoreMirror, doc_for
from shree_orchestrator.workflow import Outcome, Workflow

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dev"))
import e2e_dev

V, RUN = DEMO_VIDEO, "auto-01234567-89abcdef"
NEW = ["--source", "Virgo.mov", "--no-edit-decisions"]


def refused(argv: list[str], capsys: pytest.CaptureFixture[str]) -> str:
    with pytest.raises(SystemExit) as e:
        e2e_dev.parse(argv)
    assert e.value.code == 2
    return capsys.readouterr().err


# ---- argument guards -------------------------------------------------------------------------------------
def test_defaults_are_a_new_run_within_the_dev_cap_and_no_paid_llm() -> None:
    a = e2e_dev.parse(NEW)
    assert a.max_usd == e2e_dev.SERVER_CAP_USD == 5.0 and a.nodes == [] and a.llm_max_usd is None
    assert e2e_dev.run_estimate_usd() <= a.max_usd  # the default budget fits the conservative estimate
    ok = e2e_dev.parse(["--video", V, "--run", RUN, "--check-only"])
    assert ok.check_only and not ok.after_approval
    ok = e2e_dev.parse(
        [
            "--video",
            V,
            "--run",
            RUN,
            "--after-approval",
            "--signed-url",
            "https://storage.googleapis.com/b/o?X-Goog-Signature=1",
        ]
    )
    assert ok.after_approval
    shadow = e2e_dev.parse([*NEW, "--shadow-nodes", "retakes, chapters", "--llm-max-usd", "0.5"])
    assert shadow.nodes == ["retakes", "chapters"]


@pytest.mark.parametrize(
    ("argv", "words"),
    [
        (["--check-only"], "need --video and --run"),
        (["--after-approval", "--video", V], "need --video and --run"),
        (["--video", V, "--run", RUN, "--check-only", "--after-approval"], "pick one"),
        (["--video", "nope", "--run", RUN], "32-character"),
        (["--video", V], "go together"),
        (["--signed-url", "https://storage.googleapis.com/x"], "belongs to --after-approval"),
        (
            ["--video", V, "--run", RUN, "--after-approval", "--signed-url", "https://evil.example/x"],
            "storage.googleapis.com",
        ),
        (["--source", "a.mov", "--recording", "b.mov"], "not both"),
        (["--video", V, "--run", RUN, "--source", "a.mov"], "NEW run"),
        ([*NEW, "--decisions", "d.json"], "not both"),
        (["--video", V, "--run", RUN, "--check-only", "--no-edit-decisions"], "change nothing"),
        ([*NEW, "--max-usd", "0"], "above 0"),
        ([*NEW, "--max-usd", "5.01"], "above the DEV per-run cap"),
        ([*NEW, "--max-usd", "50"], "refused"),
        ([*NEW, "--shadow-nodes", "retakes"], "--llm-max-usd"),
        ([*NEW, "--llm-max-usd", "1"], "nothing would use it"),
        ([*NEW, "--shadow-nodes", "qc-stills", "--llm-max-usd", "1"], "unknown shadow node"),
        ([*NEW, "--shadow-nodes", "retakes", "--llm-max-usd", "3"], "at most $2.00"),
        ([*NEW, "--shadow-nodes", "retakes", "--llm-max-usd", "0"], "above 0"),
    ],
)
def test_guards(argv: list[str], words: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert words in refused(argv, capsys)


def test_budget_refusal_counts_the_shadow_nodes_into_the_run(capsys: pytest.CaptureFixture[str]) -> None:
    est = e2e_dev.run_estimate_usd()
    err = refused([*NEW, "--max-usd", f"{est - 0.01:.2f}"], capsys)
    assert "estimated at up to" in err and "over --max-usd" in err
    # the run alone fits, but not with the nodes' budget on top
    err = refused(
        [*NEW, "--max-usd", f"{est + 0.10:.2f}", "--shadow-nodes", "retakes", "--llm-max-usd", "0.5"], capsys
    )
    assert "shadow nodes $0.50" in err
    # an existing run is only watched: no estimate of a new run
    assert e2e_dev.parse(["--video", V, "--run", RUN, "--max-usd", "1"]).max_usd == 1


# ---- the LLM budget ----------------------------------------------------------------------------------------
class Model:
    def __init__(self, cost: float | None = 0.01) -> None:
        self.calls, self.cost = 0, cost

    def generate_json(self, **kw: Any) -> LlmAnswer:
        self.calls += 1
        return LlmAnswer({"ok": True}, "m", Usage(10, 10, self.cost))


def test_llm_budget_refuses_a_call_whose_worst_case_does_not_fit() -> None:
    price = {"pro": (1.25, 10.0)}
    b = e2e_dev.BudgetLlm(Model(), 0.40, price.get)
    worst = b.worst_case("pro", "s" * 100, "p" * 1000)
    assert worst == pytest.approx((551 * 1.25 + 16384 * 10.0) / 1e6)
    for _ in range(2):
        b.generate_json(tier="pro", system="s", prompt="p", schema={})
    assert b.calls == 2 and b.spent_usd == pytest.approx(0.02)
    b.spent_usd = 0.40 - worst / 2  # the next worst case no longer fits: refused before any call
    with pytest.raises(RuntimeError, match="call refused"):
        b.generate_json(tier="pro", system="s", prompt="p", schema={})
    assert b.inner.calls == 2


def test_llm_budget_refuses_an_unpriced_model_and_counts_unknown_cost_as_worst_case() -> None:
    with pytest.raises(RuntimeError, match="cost unknown"):
        e2e_dev.BudgetLlm(Model(), 1.0, {}.get).generate_json(tier="flash", system="s", prompt="p", schema={})
    b = e2e_dev.BudgetLlm(Model(cost=None), 1.0, {"flash": (0.3, 2.5)}.get)
    b.generate_json(tier="flash", system="s", prompt="p", schema={})
    assert b.spent_usd == pytest.approx(b.worst_case("flash", "s", "p"), abs=1e-6)


# ---- decisions and summary ---------------------------------------------------------------------------------
def test_no_edit_decisions_keep_the_whole_timeline(tmp_path: Path) -> None:
    d = e2e_dev.no_edit_decisions(V, "b" * 64)
    assert d.videoId == V and not (d.retakes or d.card_drawing or d.cards or d.broll) and d.sign_panel is None
    f = tmp_path / "d.json"
    f.write_text(d.model_dump_json())
    assert e2e_dev.reviewed_decisions(f, V) == d
    with pytest.raises(SystemExit, match="is for video"):
        e2e_dev.reviewed_decisions(f, "f" * 32)


def test_summary_passes_only_without_failures() -> None:
    lines, ok = e2e_dev.summary([("a", True, ""), ("b", None, "not checked")])
    assert (
        ok
        and lines[0] == "   PASS  a"
        and lines[1] == "   SKIP  b (not checked)"
        and "1 skipped" in lines[-1]
    )
    lines, ok = e2e_dev.summary([("a", True, ""), ("b", False, "why")])
    assert not ok and lines[-1].startswith("VERDICT FAIL: 1 passed, 1 failed")
    assert e2e_dev.summary([])[1] is False


# ---- status + delivery checks on a simulated run ------------------------------------------------------------
class World:
    def __init__(self, tmp: Path, **jobs_kw: Any) -> None:
        self.storage = LocalStorage(tmp)
        self.db = Client()
        self.mirror = FirestoreMirror(self.db)
        self.node = ApprovalNode(
            FirestoreReviews(self.db, mirror=self.mirror), e2e_dev.OUTPUT, log=lambda m: None
        )
        self.flow = Workflow(self.storage, LocalJobs(self.storage, **jobs_kw), StaticDecisions(demo_decisions()),
                             e2e_dev.WORK, e2e_dev.RAW, cloud_checks=True, render_tasks=2, approval=self.node,
                             log=lambda m: None)  # fmt: skip
        now = datetime(2026, 12, 31, tzinfo=UTC)
        self.db.collection("videos").document(V).set({"video_id": V, "current_run": RUN, "status": "running",
                                                      "source_uri": f"{e2e_dev.RAW}/{V}/x.mov", "source_sha256": "b" * 64,
                                                      "created_at": now, "updated_at": now})  # fmt: skip

    def advance(self) -> Any:
        self.flow.run(V, RUN, sleep=lambda s: None)
        a = self.flow.advance(V, RUN)
        self.mirror.put(doc_for(V, RUN, a))
        return a

    def approve(self) -> None:
        render = next(
            u for u in self.storage.list(f"{e2e_dev.WORK}/{V}/{RUN}/6-render/") if u.endswith(".mp4")
        )
        sha = hashlib.sha256(self.storage.read_bytes(render)).hexdigest()
        doc = ReviewDoc(review_id=f"{RUN}.20261231T100000.approve", video_id=V, run_id=RUN, action=ReviewAction.APPROVE,
                        reviewer="owner@example.com", render_uri=render, render_sha256=sha, qc_result="PASS",
                        at=datetime(2026, 12, 31, 10, tzinfo=UTC))  # fmt: skip
        self.db.collection("reviews").document(doc.review_id).create(doc.model_dump(mode="python"))

    def objects(self, prefix: str) -> list[dict[str, Any]]:
        return [
            {"name": u.split("/", 3)[3], "generation": 1, "metageneration": 1}
            for u in self.storage.list(prefix)
        ]

    def sha(self, uri: str) -> str:
        return hashlib.sha256(self.storage.read_bytes(uri)).hexdigest()


def test_status_of_a_run_waiting_for_approval(tmp_path: Path) -> None:
    w = World(tmp_path)
    assert w.advance().outcome is Outcome.AWAITING_APPROVAL
    st = e2e_dev.run_status(w.storage, w.db, V, RUN)
    assert st["state"] == "awaiting_approval" and st["qc"] == "PASS" and st["holds"] == []
    assert set(st["phases"].values()) == {"done"}
    text = "\n".join(e2e_dev.status_lines(st))
    assert "holds: none" in text and "final QC: PASS" in text


def test_delivery_checks_pass_after_approval_and_delivery(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.advance()
    before = e2e_dev.delivery_checks(w.storage, w.db, V, RUN)
    assert not e2e_dev.summary(before)[1]  # nothing delivered yet
    w.approve()
    assert w.advance().outcome is Outcome.DELIVERED
    results = e2e_dev.delivery_checks(
        w.storage, w.db, V, RUN, sha256=w.sha, objects=w.objects, public=lambda: None
    )
    lines, ok = e2e_dev.summary(results)
    assert ok and all(r[1] is True for r in results), lines
    # an extra object, a rewritten generation, other bytes or a public bucket fail it
    bad = e2e_dev.delivery_checks(w.storage, w.db, V, RUN, sha256=lambda u: "0" * 64,
                                  objects=lambda p: [*w.objects(p), {"name": w.objects(p)[0]["name"], "generation": 2, "metageneration": 1}],
                                  public=lambda: "open to ['allUsers']")  # fmt: skip
    failed = {n for n, ok_, _ in bad if ok_ is False}
    assert failed == {"output copy SHA-256 == the render's (streamed)",
                      "create-only: one generation each, never rewritten; nothing else for this run",
                      "output bucket is not public"}  # fmt: skip


def test_signed_url_checks() -> None:
    video_uri = output_uris(e2e_dev.OUTPUT, V, RUN)[0]
    good = f"https://storage.googleapis.com/{video_uri[5:]}?X-Goog-Algorithm=GOOG4-RSA-SHA256&X-Goog-Signature=abc"
    head = b"\x00\x00\x00 ftypisom"
    ok = lambda url: (206, {"Content-Disposition": 'attachment; filename="x.mp4"'}, head + b"more")  # noqa: E731
    assert e2e_dev.signed_url_checks(good, video_uri, head, ok)[0][1] is True
    assert e2e_dev.signed_url_checks(None, video_uri, None, ok)[0][1] is None
    work = good.replace("shree-output", "shree-work")
    assert (
        e2e_dev.signed_url_checks(work, video_uri, head, ok)[0][1] is False
    )  # never the work bucket's render
    assert e2e_dev.signed_url_checks(good.split("?")[0], video_uri, head, ok)[0][1] is False  # unsigned
    inline = lambda url: (200, {"Content-Disposition": "inline"}, head)  # noqa: E731
    assert e2e_dev.signed_url_checks(good, video_uri, head, inline)[0][1] is False
    other = lambda url: (206, {"content-disposition": "attachment"}, b"other bytes")  # noqa: E731
    assert e2e_dev.signed_url_checks(good, video_uri, head, other)[0][1] is False
    expired = lambda url: (400, {}, b"ExpiredToken")  # noqa: E731
    assert e2e_dev.signed_url_checks(good, video_uri, head, expired)[0][1] is False


def test_service_env_reads_the_cloud_run_service() -> None:
    svc = {"template": {"containers": [{"env": [{"name": "SHREE_CLOUD_CHECKS", "value": "on"},
                                                {"name": "SHREE_MAX_COST_USD", "value": "5"}]}]}}  # fmt: skip
    assert e2e_dev.service_env(svc, "SHREE_MAX_COST_USD") == "5" and e2e_dev.service_env(svc, "X") is None
    assert json.dumps(svc)  # plain JSON, as the Admin API returns it
