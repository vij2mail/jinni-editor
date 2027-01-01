# ruff: noqa: E501
"""DEV only: the END-TO-END test of the whole chain on jinni-editor-dev, run by a person on the laptop.

    uv run python scripts/dev/e2e_dev.py [--source "C:\\SRC\\SEEMA VIJAY\\videos\\Virgo.mov"] [--max-usd 5]
    uv run python scripts/dev/e2e_dev.py --recording SHORT.mov --decisions REVIEWED.json [--max-usd 5]
    uv run python scripts/dev/e2e_dev.py --video V --run R [--decisions FILE]                         continue / keep watching
    uv run python scripts/dev/e2e_dev.py --video V --run R --check-only                               read-only status
    uv run python scripts/dev/e2e_dev.py --video V --run R --after-approval [--signed-url URL]        verify the delivery

Prerequisites (each needs the owner's approval; exact commands in docs/e2e-dev.md): Terraform apply of the
review module (review-ui behind IAP, reviewers) and of the output-bucket IAM for callback-api (#164/#166),
callback-api and review-ui rolled to an image from main that contains #166, reviewer emails, IAP.

What it does (every write create-only; nothing existing is touched; nothing is published or deleted):
  1. preconditions: budget guards (below), callback-api has SHREE_CLOUD_CHECKS=on and its per-run cap, review-ui exists
  2. a NEW, unique recording: by default a short but COMPLETE fixture cut from --source (ingest_smoke.make_fixture:
     opening + --reading-s + the last --tail-s + THANK YOU card, a unique tag = a new SHA-256), checked with the real
     section detection; or --recording as is (it must never have been uploaded before)
  3. upload with the jinni uploader (resumable, create-only, manifest last) -> intake-api accepts it -> one run
  4. waits for intake + analysis; the run then waits for REVIEWED decisions. Default (owner decision Dec 31, 2026):
     the ORIGINAL timeline is the reviewed decision set of this infrastructure test (no retakes, cards, B-roll;
     same as --no-edit-decisions); --decisions FILE (its videoId must be the new video's) overrides it. Committed
     from the laptop like dev_run seed-decisions. With --shadow-nodes the shadow LLM nodes (PAID Gemini) run
     next to them, capped by --llm-max-usd; their proposals never change the reviewed decisions. Default: off.
  5. runs the sweep now and watches: each phase, holds (timing / audio), QC result, cost so far. Past --max-usd the run
     is retired at once (create-only marker; a job already running finishes); callback-api's own cap is the second fence
  6. stops at awaiting_approval and prints the review-ui URL of the run. A PERSON watches the edit and approves there.
  7. --after-approval: delivered state, approved.json and delivered.json, the output copy's SHA-256 (streamed) equals the
     render's, create-only (one generation, metageneration 1, nothing else for the run in completed/), output bucket not
     public, review action recorded; with --signed-url (copy it from review-ui's Download button) it fetches the first
     KiB through that URL and checks it is the OUTPUT copy, served as an attachment, byte-identical.

Writes e2e-dev-<run>.json. Needs `gcloud auth application-default login`.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

PROJECT = "jinni-editor-dev"  # DEV only, by design (the same constant as dev_run)
REGION = "us-central1"
RAW = f"gs://{PROJECT}-shree-raw"
WORK = f"gs://{PROJECT}-shree-work"
OUTPUT = f"gs://{PROJECT}-shree-output"
LIBRARY = f"gs://{PROJECT}-shree-library"
RUN_API = f"https://run.googleapis.com/v2/projects/{PROJECT}/locations/{REGION}/services"
#: callback-api's per-run spend cap in DEV (infra/envs/dev/main.tf local.max_cost_usd): --max-usd may not exceed it
SERVER_CAP_USD = 5.0
#: shadow nodes: at most this much Gemini per run, whatever --llm-max-usd says
LLM_HARD_MAX_USD = 2.0
SHADOW_NODES = ("retakes", "chapters", "card-text", "broll")
DONE_STATES = ("awaiting_approval", "failed", "spend_cap", "retired", "rejected", "delivered", "reprocessed")
Check = tuple[str, bool | None, str]  # (what, passed / None = skipped, detail)


# ---- arguments and budget (pure) ----------------------------------------------------------------------
def run_estimate_usd() -> float:
    """What a full run is expected to cost at most (shree_orchestrator.budget's conservative DEV figures)."""
    from shree_orchestrator.budget import PHASE_ESTIMATE_USD

    return round(sum(PHASE_ESTIMATE_USD.values()), 2)


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", type=Path, help="a full recording to cut the short test fixture from")
    ap.add_argument(
        "--recording", type=Path, help="a short, complete recording to upload as is (never uploaded before)"
    )
    ap.add_argument(
        "--reading-s", type=float, default=20, help="fixture: seconds of reading after the opening"
    )
    ap.add_argument(
        "--tail-s", type=float, default=20, help="fixture: seconds of reading before the end card"
    )
    ap.add_argument("--video", help="an existing e2e run's video id (with --run)")
    ap.add_argument("--run", help="an existing e2e run (with --video)")
    ap.add_argument(
        "--decisions", type=Path, help="the REVIEWED decisions for the new video (videoId must match)"
    )
    ap.add_argument(
        "--no-edit-decisions",
        action="store_true",
        help="reviewed decisions that keep the original timeline (no retakes, cards, B-roll); the default (owner decision Dec 31)",
    )
    ap.add_argument(
        "--max-usd",
        type=float,
        default=SERVER_CAP_USD,
        help=f"budget of the run (compute estimate + paid APIs); refused above ${SERVER_CAP_USD:.2f}; past it the run is retired",
    )
    ap.add_argument(
        "--shadow-nodes", default="", help=f"PAID: comma list of {','.join(SHADOW_NODES)} (default: none)"
    )
    ap.add_argument("--llm-max-usd", type=float, help="required with --shadow-nodes: Gemini budget for them")
    ap.add_argument("--timeout-min", type=float, default=150)
    ap.add_argument(
        "--check-only", action="store_true", help="read-only status of --video/--run; changes nothing"
    )
    ap.add_argument(
        "--after-approval", action="store_true", help="verify the delivery of --video/--run (read-only)"
    )
    ap.add_argument("--signed-url", help="with --after-approval: the URL review-ui's Download gave you")
    a = ap.parse_args(argv)
    problem = guard(a)
    if problem:
        ap.error(problem)
    a.nodes = [n.strip() for n in a.shadow_nodes.split(",") if n.strip()]
    return a


def guard(a: argparse.Namespace) -> str | None:
    """Why these arguments are refused (None: fine). Nothing is called before this passes."""
    nodes = [n.strip() for n in (a.shadow_nodes or "").split(",") if n.strip()]
    existing = bool(a.video or a.run)
    if a.check_only and a.after_approval:
        return "--check-only and --after-approval are separate steps: pick one"
    if (a.check_only or a.after_approval) and not (a.video and a.run):
        return "--check-only / --after-approval need --video and --run"
    if bool(a.video) != bool(a.run):
        return "--video and --run go together"
    if a.video and (len(a.video) != 32 or any(ch not in "0123456789abcdef" for ch in a.video)):
        return "--video must be a 32-character hex video id"
    if a.signed_url and not a.after_approval:
        return "--signed-url belongs to --after-approval"
    if a.signed_url and not a.signed_url.startswith("https://storage.googleapis.com/"):
        return "--signed-url must be a https://storage.googleapis.com/ signed URL from review-ui"
    if a.source and a.recording:
        return "--source (cut a fixture) or --recording (upload as is), not both"
    if existing and (a.source or a.recording):
        return "--source/--recording start a NEW run; leave out --video/--run"
    if a.decisions and a.no_edit_decisions:
        return "--decisions or --no-edit-decisions, not both"
    if (a.check_only or a.after_approval) and (a.decisions or a.no_edit_decisions or nodes):
        return "--check-only / --after-approval change nothing: no decisions, no shadow nodes"
    if not (a.max_usd > 0):
        return "--max-usd must be above 0"
    if a.max_usd > SERVER_CAP_USD:
        return f"--max-usd ${a.max_usd:.2f} is above the DEV per-run cap ${SERVER_CAP_USD:.2f}: refused"
    unknown = [n for n in nodes if n not in SHADOW_NODES]
    if unknown:
        return f"unknown shadow node(s) {unknown}; known: {', '.join(SHADOW_NODES)}"
    if nodes and a.llm_max_usd is None:
        return "--shadow-nodes are PAID: give their own budget with --llm-max-usd"
    if a.llm_max_usd is not None and not nodes:
        return "--llm-max-usd without --shadow-nodes: nothing would use it"
    llm = a.llm_max_usd or 0.0
    if nodes and not (0 < llm <= LLM_HARD_MAX_USD):
        return f"--llm-max-usd must be above 0 and at most ${LLM_HARD_MAX_USD:.2f}"
    if not (a.check_only or a.after_approval or existing):
        est = run_estimate_usd() + llm
        if est > a.max_usd:
            return (
                f"a full run is estimated at up to ${est:.2f} (phases ${run_estimate_usd():.2f} + shadow nodes ${llm:.2f}), "
                f"over --max-usd ${a.max_usd:.2f}: refused"
            )
    return None


@dataclass
class BudgetLlm:
    """Wraps the model: refuses a call whose WORST case (prompt + the model's max output, at the configured price)
    would take the spend past ``max_usd``; refuses every call when no price is configured (unknown cost)."""

    inner: Any
    max_usd: float
    price: Callable[[str], tuple[float, float] | None]
    max_output_tokens: int = 16384
    spent_usd: float = 0.0
    calls: int = 0

    def worst_case(self, tier: str, system: str, prompt: str) -> float:
        p = self.price(tier)
        if p is None:
            raise RuntimeError(
                f"no price configured for tier {tier} (SHREE_LLM_PRICE_{tier.upper()}): cost unknown, refused"
            )
        tokens_in = (
            len(system) + len(prompt)
        ) // 2 + 1  # generous: Devanagari is ~2 chars per token or fewer
        return (tokens_in * p[0] + self.max_output_tokens * p[1]) / 1e6

    def generate_json(self, *, tier: str, system: str, prompt: str, schema: dict[str, Any]) -> Any:
        worst = self.worst_case(tier, system, prompt)
        if self.spent_usd + worst > self.max_usd:
            raise RuntimeError(
                f"LLM budget: ${self.spent_usd:.4f} spent + up to ${worst:.4f} > ${self.max_usd:.2f}; call refused"
            )
        answer = self.inner.generate_json(tier=tier, system=system, prompt=prompt, schema=schema)
        self.calls += 1
        cost = answer.usage.cost_usd
        self.spent_usd = round(self.spent_usd + (worst if cost is None else cost), 6)
        return answer


def no_edit_decisions(video: str, sha256: str) -> Any:
    """Reviewed decisions that keep the original timeline: no retakes, card spans, cards, B-roll or panel."""
    from shree_contracts import EditDecisions

    return EditDecisions(
        videoId=video, sourceSha256=sha256, reading="e2e DEV fixture (no edits; owner-approved)"
    )


def reviewed_decisions(path: Path, video: str) -> Any:
    from shree_contracts import EditDecisions

    d = EditDecisions.model_validate_json(path.read_text(encoding="utf-8"))
    if d.videoId != video:
        raise SystemExit(f"{path.name} is for video {d.videoId}, not {video}")
    return d


def summary(results: list[Check]) -> tuple[list[str], bool]:
    """The printed lines and the verdict: passed only if nothing FAILed (a skipped check is not a pass of it)."""
    lines = [f"   {'SKIP' if ok is None else 'PASS' if ok else 'FAIL'}  {name}" + (f" ({info})" if info else "")
             for name, ok, info in results]  # fmt: skip
    passed = bool(results) and all(ok is not False for _, ok, _ in results)
    skipped = sum(ok is None for _, ok, _ in results)
    lines.append(f"VERDICT {'PASS' if passed else 'FAIL'}: {sum(ok is True for _, ok, _ in results)} passed, "
                 f"{sum(ok is False for _, ok, _ in results)} failed, {skipped} skipped")  # fmt: skip
    return lines, passed


# ---- status of a run (read-only; works on any Storage + Firestore client) --------------------------------
def run_status(storage: Any, db: Any, video: str, run: str) -> dict[str, Any]:
    from shree_orchestrator.approval import final_qc, unresolved_holds

    prefix = f"{WORK}/{video}/{run}"
    doc = db.collection("orchestrations").document(run).get().to_dict() or {}
    phases = {}
    for ph in ("1-intake", "2-analysis", "4-decisions", "5-assets", "6-render", "7-qc"):
        phases[ph] = "done" if storage.stat(f"{prefix}/{ph}/manifest.json") is not None else (
            "started" if storage.list(f"{prefix}/{ph}/") else "not started")  # fmt: skip
    shadow = sorted(u.rsplit("/", 1)[-1][:-5] for u in storage.list(f"{prefix}/4-decisions/shadow/"))
    return {"state": doc.get("state"), "step": doc.get("step"), "active": doc.get("active"), "detail": doc.get("detail"),
            "cost_usd": doc.get("cost_usd"), "phases": phases, "holds": unresolved_holds(storage, prefix),
            "qc": final_qc(storage, prefix), "shadow": shadow}  # fmt: skip


def status_lines(st: dict[str, Any]) -> list[str]:
    out = [
        f"   state {st['state']} at {st['step']} (active={st['active']}) {st.get('detail') or ''}".rstrip()
    ]
    out.append("   phases: " + ", ".join(f"{k} {v}" for k, v in st["phases"].items()))
    out.append(f"   holds: {'; '.join(st['holds']) if st['holds'] else 'none'}")
    out.append(f"   final QC: {st['qc'] or 'not yet'}; shadow proposals: {', '.join(st['shadow']) or 'none'}")
    if st.get("cost_usd") is not None:
        out.append(f"   cost so far (orchestrator): ${float(st['cost_usd']):.3f}")
    return out


# ---- delivery checks (read-only) -------------------------------------------------------------------------
def delivery_checks(storage: Any, db: Any, video: str, run: str, *, output_bucket: str = OUTPUT,
                    sha256: Callable[[str], str] | None = None, objects: Callable[[str], list[dict[str, Any]]] | None = None,
                    public: Callable[[], str | None] | None = None) -> list[Check]:  # fmt: skip
    """After a person approved in review-ui: is the approved render in the output bucket, exactly, create-only?

    ``sha256(uri)`` streams an object's SHA-256; ``objects(prefix)`` lists every object generation under a prefix
    ({"name", "generation", "metageneration"}); ``public()`` says why the output bucket is reachable publicly (None:
    it is not). Without them those checks are skipped."""
    from shree_contracts import DeliveryRecord
    from shree_orchestrator.approval import APPROVED, final_render
    from shree_orchestrator.delivery import DELIVERED, completed_prefix, output_uris

    prefix = f"{WORK}/{video}/{run}"
    doc = db.collection("orchestrations").document(run).get().to_dict() or {}
    vdoc = db.collection("videos").document(video).get().to_dict() or {}
    render = final_render(storage, prefix)
    video_uri, report_uri = output_uris(output_bucket, video, run)

    def read(uri: str) -> dict[str, Any] | None:
        return json.loads(storage.read_bytes(uri)) if storage.stat(uri) is not None else None

    approved, delivered = read(f"{prefix}/{APPROVED}"), read(f"{prefix}/{DELIVERED}")
    rec = DeliveryRecord.model_validate(delivered) if delivered else None
    action = (
        db.collection("review_actions").document(str((approved or {}).get("review_id"))).get().to_dict() or {}
    )
    out: list[Check] = [
        ("run delivered (orchestrations)", doc.get("state") == "delivered" and doc.get("active") is False,
         f"{doc.get('state')} (active={doc.get('active')}) {doc.get('detail') or ''}".strip()),
        ("approved by a person in review-ui, for THIS render",
         bool(approved and render and approved.get("render_sha256") == render.sha256 and approved.get("reviewer")),
         f"{(approved or {}).get('reviewer')} approved {str((approved or {}).get('render_sha256'))[:12]}"),
        ("the approval's one recorded outcome is 'approved'", action.get("outcome") == "approved", str(action.get("outcome"))),
        ("delivery record: the output copy of the approved render",
         bool(rec and render and rec.uri == video_uri and rec.sha256 == render.sha256 and rec.report_uri == report_uri),
         rec.uri if rec else "no delivery/delivered.json"),
        ("videos/{id} delivered, with where it went",
         vdoc.get("status") == "delivered" and (vdoc.get("delivery") or {}).get("uri") == video_uri, str(vdoc.get("status"))),
    ]  # fmt: skip
    st = storage.stat(video_uri)
    out.append(("render in the output bucket, same size", bool(st and render and st.bytes == render.bytes),
                f"{video_uri} {getattr(st, 'bytes', None)} bytes"))  # fmt: skip
    if sha256 is None or render is None or st is None:
        out.append(("output copy SHA-256 == the render's (streamed)", None, "not computed"))
    else:
        got = sha256(video_uri)
        out.append(("output copy SHA-256 == the render's (streamed)", got == render.sha256, got[:16]))
    if objects is None:
        out.append(
            (
                "create-only: one generation each, never rewritten; nothing else for this run",
                None,
                "not listed",
            )
        )
    else:
        rows = objects(completed_prefix(output_bucket, video) + "/")
        mine = [r for r in rows if f"_{run}_" in str(r["name"])]
        names = sorted({str(r["name"]) for r in mine})
        once = len(mine) == len(names) and all(int(r.get("metageneration") or 1) == 1 for r in mine)
        want = sorted(u.split("/", 3)[3] for u in (video_uri, report_uri))
        out.append(("create-only: one generation each, never rewritten; nothing else for this run",
                    once and names == want, f"{len(mine)} object generation(s): {', '.join(names)}"))  # fmt: skip
    if public is None:
        out.append(("output bucket is not public", None, "not checked"))
    else:
        why = public()
        out.append(
            (
                "output bucket is not public",
                why is None,
                why or "public access prevention enforced, no allUsers",
            )
        )
    return out


def signed_url_checks(url: str | None, video_uri: str, head: bytes | None,
                      fetch: Callable[[str], tuple[int, dict[str, str], bytes]] | None) -> list[Check]:  # fmt: skip
    """review-ui's download URL: the OUTPUT copy (never the work bucket), an attachment, and it works."""
    name = "review-ui download: a working signed URL of the output copy"
    if not url:
        return [(name, None, "pass --signed-url (copy it from the run page's Download button) to check it")]
    parts = urlsplit(url)
    path = unquote(parts.path).lstrip("/")
    want = video_uri[len("gs://") :]
    signed = "X-Goog-Signature=" in parts.query
    if parts.scheme != "https" or parts.netloc != "storage.googleapis.com" or path != want or not signed:
        return [(name, False, f"not a signed URL of {video_uri}: {parts.netloc}/{path}")]
    if fetch is None:
        return [(name, None, "not fetched")]
    code, headers, body = fetch(url)
    lower = {k.lower(): v for k, v in headers.items()}
    attach = "attachment" in lower.get("content-disposition", "")
    same = head is not None and body[: len(head)] == head
    return [(name, code in (200, 206) and attach and same, f"HTTP {code}, {lower.get('content-disposition', 'no disposition')}, "
             f"first {len(body)} bytes {'match' if same else 'DIFFER'}")]  # fmt: skip


# ---- the cloud steps (laptop, ADC) -----------------------------------------------------------------------
@dataclass
class Cloud:
    storage: Any
    db: Any
    session: Any
    flow: Any = None
    log: list[str] = field(default_factory=list)

    @classmethod
    def connect(cls) -> Cloud:
        import google.auth
        import orchestrate
        from google.auth.transport.requests import AuthorizedSession
        from google.cloud import firestore
        from shree_jobs.runtime import GcsStorage

        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        storage = GcsStorage()
        flow = orchestrate.build(storage, original=None, name="", out_dir=Path(), tasks=8, max_cost=None)
        return cls(storage, firestore.Client(project=PROJECT), AuthorizedSession(creds), flow)

    def service(self, name: str) -> dict[str, Any] | None:
        r = self.session.get(f"{RUN_API}/{name}", timeout=60)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return dict(r.json())


def service_env(service: dict[str, Any], key: str) -> str | None:
    env = ((service.get("template") or {}).get("containers") or [{}])[0].get("env") or []
    return next((str(e.get("value")) for e in env if e.get("name") == key), None)


def preconditions(c: Cloud, max_usd: float) -> str:
    """callback-api runs the cloud checks with a per-run cap no higher than ours' ceiling; review-ui exists. Its URL."""
    cb = c.service("callback-api")
    if cb is None:
        raise SystemExit("callback-api does not exist in jinni-editor-dev")
    if service_env(cb, "SHREE_CLOUD_CHECKS") != "on":
        raise SystemExit("callback-api does not run with SHREE_CLOUD_CHECKS=on: see docs/e2e-dev.md")
    cap = service_env(cb, "SHREE_MAX_COST_USD")
    if cap is None or float(cap) > SERVER_CAP_USD:
        raise SystemExit(
            f"callback-api's per-run cap is {cap}; expected at most ${SERVER_CAP_USD:.2f}: see docs/e2e-dev.md"
        )
    print(
        f"   callback-api: cloud checks on, per-run cap ${float(cap):.2f}; this run's budget ${max_usd:.2f}"
    )
    ui = c.service("review-ui")
    if ui is None or not ui.get("uri"):
        raise SystemExit(
            "review-ui does not exist yet: Terraform review_image + reviewers first (docs/e2e-dev.md)"
        )
    print(f"   review-ui: {ui['uri']}")
    return str(ui["uri"])


def new_recording(a: argparse.Namespace) -> Path:
    import tempfile
    import uuid

    if a.recording:
        return Path(a.recording)
    import ingest_smoke

    source = a.source or Path(r"C:\SRC\SEEMA VIJAY\videos\Virgo.mov")
    tag = uuid.uuid4().hex
    clip = Path(tempfile.mkdtemp(prefix="e2e-dev-")) / f"e2e-dev-{datetime.now():%Y%m%d-%H%M}-{tag[:8]}.mp4"
    plan = ingest_smoke.make_fixture(source, clip, tag, reading_s=a.reading_s, tail_s=a.tail_s)
    found = ingest_smoke.check_fixture(clip, plan)  # the real section detection, before anything is uploaded
    print(f"   fixture {clip.name}: {found.total_frames} frames; "
          + ", ".join(f"{x.kind.value} {x.start_frame}-{x.end_frame}" for x in found.sections))  # fmt: skip
    return clip


def upload(c: Cloud, path: Path) -> tuple[str, str]:
    """The jinni uploader (create-only, manifest last); refuses a file that was accepted before."""
    from jinni_uploader.__main__ import STATE_DIR, print_progress
    from jinni_uploader.transport import GcsTransport
    from jinni_uploader.upload import Uploader, hashes

    sha, _, _ = hashes(path)
    if c.db.collection("uploads").document(sha).get().exists:
        raise SystemExit(
            f"{path.name} (SHA-256 {sha[:16]}) was uploaded before; the e2e test needs a NEW file"
        )
    r = Uploader(GcsTransport(), RAW, STATE_DIR, progress=print_progress).upload(path)
    if r.status != "uploaded" or not r.video_id:
        raise SystemExit(f"upload: {r.status} {r.detail}")
    return r.video_id, sha


def wait_for_run(c: Cloud, video: str, timeout_s: float = 600) -> str:
    from google.cloud.firestore_v1.base_query import FieldFilter

    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        for d in c.db.collection("upload_events").where(filter=FieldFilter("video_id", "==", video)).stream():
            e = d.to_dict() or {}
            if e.get("state") == "accepted" and e.get("run_id"):
                return str(e["run_id"])
            if e.get("state") in ("rejected", "duplicate", "conflict"):
                raise SystemExit(f"intake-api: {e.get('state')}: {e.get('detail')}")
        time.sleep(10)
    raise SystemExit("intake-api did not accept the upload in time (check the raw-uploads subscription)")


def commit_decisions(c: Cloud, a: argparse.Namespace, video: str, run: str) -> None:
    """The reviewed decisions (+ optional PAID shadow nodes) committed from the laptop, create-only."""
    from shree_orchestrator.decisions import Decided, DecisionContext, commit

    prefix = f"{WORK}/{video}/{run}"
    sha = str((c.db.collection("videos").document(video).get().to_dict() or {}).get("source_sha256"))
    decisions = reviewed_decisions(a.decisions, video) if a.decisions else no_edit_decisions(video, sha)
    source = "file:" + a.decisions.name if a.decisions else "e2e:no-edit (owner-approved)"

    class File:
        def decide(self, ctx: Any) -> Any:
            return Decided(decisions, source)

    from shree_orchestrator.card_drawing import FirestoreCardDrawingReviews, ReviewedCardDrawing

    # the newest confirmed card-drawing review (review-ui) supplies card_drawing (owner decision Dec 31);
    # a new cloud run: without one (or an explicit "card_drawing_status": "confirmed" in the file) it is
    # unverified, so the plan has no B-roll and no info cards
    reviewed = ReviewedCardDrawing(File(), FirestoreCardDrawingReviews(c.db), cloud=True)

    ctx = DecisionContext(video, run, prefix, c.storage)
    budget = None
    if a.nodes:
        from shree_orchestrator.nodes.llm import VertexGemini, price_for
        from shree_orchestrator.nodes.shadow import ShadowDecisions

        budget = BudgetLlm(VertexGemini(project=PROJECT), a.llm_max_usd, price_for)
        decided = ShadowDecisions(reviewed, budget, nodes=a.nodes, library=LIBRARY).decide(ctx)
    else:
        decided = reviewed.decide(ctx)
    m = commit(ctx, decided, LIBRARY)
    print(
        f"   4-decisions committed ({source}): {len(decided.decisions.retakes)} retakes, {len(decided.decisions.broll)} B-roll"
    )
    for note in decided.notes:
        print(f"   {note}")
    if budget is not None:
        print(
            f"   shadow nodes: {budget.calls} call(s), ${budget.spent_usd:.4f} of ${a.llm_max_usd:.2f} (in the run's cost: ${m.cost_usd:.4f})"
        )


def watch(
    c: Cloud, video: str, run: str, max_usd: float, timeout_s: float, *, until: tuple[str, ...]
) -> dict[str, Any]:
    """Print every change; retire the run at once when its spend passes ``max_usd``."""
    seen, end = None, time.monotonic() + timeout_s
    while True:
        st = run_status(c.storage, c.db, video, run)
        now = (st["state"], st["step"], tuple(st["holds"]), st["qc"])
        if now != seen:
            print(
                f"   {datetime.now():%H:%M:%S}  {st['state']} at {st['step']}  {st.get('detail') or ''}".rstrip()
            )
            for line in status_lines(st)[1:]:
                print("   " + line)
            seen = now
        if st["state"] in until or time.monotonic() > end:
            return st
        spent = c.flow.spent(video, run)
        if spent > max_usd:
            c.flow.retire(video, run, f"e2e budget ${max_usd:.2f} exceeded (${spent:.2f})")
            print(f"   BUDGET: ${spent:.2f} > ${max_usd:.2f}: run retired, nothing new starts")
            return run_status(c.storage, c.db, video, run) | {"retired_for_budget": True}
        time.sleep(30)


def gcs_objects(prefix: str) -> list[dict[str, Any]]:
    from google.cloud import storage

    bucket, _, name = prefix[5:].partition("/")
    return [{"name": b.name, "generation": b.generation, "metageneration": b.metageneration}
            for b in storage.Client(project=PROJECT).list_blobs(bucket, prefix=name, versions=True)]  # fmt: skip


def output_public() -> str | None:
    from google.cloud import storage

    b = storage.Client(project=PROJECT).get_bucket(OUTPUT[5:])
    pap = b.iam_configuration.public_access_prevention
    members = {
        m for binding in b.get_iam_policy(requested_policy_version=3).bindings for m in binding["members"]
    }
    open_ = members & {"allUsers", "allAuthenticatedUsers"}
    if pap != "enforced" or open_:
        return f"public access prevention {pap}; open to {sorted(open_)}"
    return None


def fetch_head(url: str) -> tuple[int, dict[str, str], bytes]:
    import requests

    r = requests.get(
        url, headers={"Range": "bytes=0-1023"}, timeout=60
    )  # no credentials: the signature is the access
    return r.status_code, dict(r.headers), r.content[:1024]


def report(run: str, results: list[Check], extra: dict[str, Any]) -> bool:
    lines, passed = summary(results)
    for line in lines:
        print(line)
    out = Path(f"e2e-dev-{run}.json")
    out.write_text(json.dumps({**extra, "run": run, "passed": passed,
                               "checks": [{"check": n, "passed": ok, "info": i} for n, ok, i in results]}, indent=2, default=str),
                   encoding="utf-8")  # fmt: skip
    print(f"   ({out.resolve()})")
    return passed


def main(argv: list[str] | None = None) -> int:
    import cloud_smoke
    import cloud_validate
    import dev_run

    dev_run._utf8_output()
    a = parse(argv)
    c = Cloud.connect()
    video, run = a.video, a.run

    if a.check_only:
        print(f"status of {run} (read-only)")
        st = run_status(c.storage, c.db, video, run)
        for line in status_lines(st):
            print(line)
        for r in cloud_validate.step_report(c.flow, video, run):
            print(
                f"   {r['step']:16} {'done' if r['done'] else 'NOT DONE':8} attempts {r['attempts']}  ${r['total_usd']:.3f}"
            )
        print(f"   spend so far (compute estimate + paid APIs): ${c.flow.spent(video, run):.3f}")
        return 0

    if a.after_approval:
        from shree_orchestrator.delivery import output_uris

        print(f"delivery of {run} (read-only)")
        video_uri = output_uris(OUTPUT, video, run)[0]
        results = delivery_checks(c.storage, c.db, video, run, sha256=_sha256_stream,
                                  objects=gcs_objects, public=output_public)  # fmt: skip
        head = _first_kib(video_uri) if a.signed_url else None
        results += signed_url_checks(a.signed_url, video_uri, head, fetch_head)
        return 0 if report(run, results, {"video": video, "step": "after-approval"}) else 1

    print("0. preconditions")
    ui = preconditions(c, a.max_usd)
    if not video:
        print("1. a NEW recording")
        path = new_recording(a)
        print("2. upload (jinni uploader, manifest last)")
        video, _sha = upload(c, path)
        print(f"   video {video}; waiting for intake-api")
        run = wait_for_run(c, video)
        print(f"   accepted: run {run} (one run per file, handed to the cloud flow)")
    started = time.monotonic()
    print("3. intake + analysis, then the run waits for reviewed decisions")
    st = watch(c, video, run, a.max_usd, a.timeout_min * 60, until=(*DONE_STATES, "waiting"))
    if st["state"] == "waiting" and st["step"] == "decisions":
        print(
            "4. reviewed decisions"
            + (f" + shadow nodes {', '.join(a.nodes)} (PAID, <= ${a.llm_max_usd:.2f})" if a.nodes else "")
        )
        commit_decisions(c, a, video, run)
        cloud_smoke.run_sweep(c.session)
        print("5. assets -> preflight -> render -> final QC (callback-api drives it)")
        st = watch(
            c, video, run, a.max_usd, a.timeout_min * 60 - (time.monotonic() - started), until=DONE_STATES
        )
    from shree_orchestrator.state import FirestoreLedger

    rows = cloud_validate.step_report(c.flow, video, run)
    print("6. cost and time per step (compute is an estimate)")
    for r in rows:
        wall = f"{r['wall_seconds']:7.0f} s wall" if r["wall_seconds"] is not None else "          -"
        print(
            f"   {r['step']:16} {'done' if r['done'] else 'NOT DONE':8} {r['task_seconds']:8.0f} task-s  {wall}  ${r['total_usd']:.3f}"
        )
    spent = c.flow.spent(video, run)
    results: list[Check] = [
        ("run stopped at awaiting approval", st["state"] == "awaiting_approval", f"{st['state']} at {st['step']}"),
        ("no unresolved hold", not st["holds"], "; ".join(st["holds"])),
        ("final QC PASS or WARN (by qc-job)", st["qc"] in ("PASS", "WARN"), str(st["qc"])),
        ("within budget", spent <= a.max_usd and not st.get("retired_for_budget"), f"${spent:.3f} of ${a.max_usd:.2f}"),
        *cloud_validate.ledger_checks(FirestoreLedger(c.db).for_run(run)),
    ]  # fmt: skip
    if a.nodes:
        results.append(
            ("shadow proposals written", sorted(st["shadow"]) == sorted(a.nodes), ", ".join(st["shadow"]))
        )
    passed = report(run, results, {"video": video, "step": "to-approval", "steps": rows, "spent_usd": spent})
    if st["state"] == "awaiting_approval":
        print(
            f"\nNEXT (a person): open {ui}/runs/{run} , watch the edit, tick 'I watched the edit', Approve."
        )
        print(
            f'Then: scripts\\dev\\e2e_dev.cmd --video {video} --run {run} --after-approval --signed-url "<Download URL>"'
        )
    return 0 if passed else 1


def _sha256_stream(uri: str) -> str:
    from shree_orchestrator.gcs import GcsStore

    return GcsStore().sha256(uri)


def _first_kib(uri: str) -> bytes:
    from google.cloud import storage

    bucket, _, name = uri[5:].partition("/")
    return bytes(
        storage.Client(project=PROJECT).bucket(bucket).blob(name).download_as_bytes(start=0, end=1023)
    )


if __name__ == "__main__":
    sys.exit(main())
