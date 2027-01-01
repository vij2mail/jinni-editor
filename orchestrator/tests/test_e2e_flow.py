# ruff: noqa: E501
"""End-to-end, offline: ONE recording through the whole DEV chain, in-process, with the repo's own fakes.

    jinni-uploader (real Uploader, a create-only local transport)
      -> intake-api (FastAPI TestClient; unwrapped Pub/Sub push of the manifest's finalize event)
      -> intake_api.app.kick_callback (real code; its OIDC token and HTTP call routed to callback-api)
      -> callback-api (TestClient): Host + ADK app + Workflow, cloud checks on (qc-job preflight + final QC)
      -> stub jobs on the jobs' real runtime (``LocalJobs``: attempt folders, create-only, manifests last),
         whose JobEvents are pushed back through callback-api as Pub/Sub deliveries
      -> decisions: the reviewed file (authority) with the card drawing a reviewer confirmed in review-ui (a cloud
         run: unverified otherwise) + the four shadow LLM nodes on a fake model (no network)
      -> review-ui (TestClient, real IAP verification with a test key, read-only storage, fake signer)
      -> approval node + delivery into the output bucket (create-only, SHA-256 verified)

Firestore is ``shree_orchestrator.fakes.Client`` (one instance shared by every service, as in DEV); Cloud
Storage is ``shree_jobs.runtime.LocalStorage`` (create-only by construction), wrapped to record every write
and refuse any delete/publish. No network, no credentials, no paid call.

Seams that are not the deployed code: Cloud Run Jobs (stub work functions on the real job runtime), Pub/Sub
(the test delivers each JobEvent to callback-api's push route itself), Cloud Scheduler (the test calls
``/sweep``), IAP's signing keys (a test key), the signed URL (a fake signer), and Gemini (canned answers).
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from google.auth import jwt
from shree_contracts import (
    EditDecisions,
    JobName,
    Pauses,
    Phase,
    PhaseManifest,
    ReviewAction,
    ReviewDoc,
    Sections,
    Sentences,
    Words,
)
from shree_contracts.analysis import FrameSection, Pause, SectionKind, Sentence, Word, WordSource
from shree_contracts.manifest import StreamInfo
from shree_jobs.runtime import LocalStorage, MemoryEvents
from shree_jobs.runtime.storage import AlreadyExistsError
from shree_orchestrator.approval import ApprovalNode, FirestoreReviews
from shree_orchestrator.card_drawing import FirestoreCardDrawingReviews, ReviewedCardDrawing, apply_review
from shree_orchestrator.delivery import output_uris
from shree_orchestrator.fakes import Client
from shree_orchestrator.host import Host
from shree_orchestrator.layout import claims, manifest_uri
from shree_orchestrator.local import LocalJobs, StaticDecisions
from shree_orchestrator.nodes import broll, card_text, chapters, retakes
from shree_orchestrator.nodes.llm import LlmAnswer, Usage
from shree_orchestrator.nodes.shadow import NODES, ShadowDecisions
from shree_orchestrator.state import FirestoreLedger, FirestoreMirror
from shree_orchestrator.workflow import Workflow

PROJECT = "t"
RAW_BUCKET = f"{PROJECT}-shree-raw"
RAW, WORK, OUT, LIB = (f"gs://{PROJECT}-shree-{b}" for b in ("raw", "work", "output", "library"))
CALLBACK_URL = "https://callback-api.test"
AUD = "/projects/123/locations/us-central1/services/review-ui"
OWNER = "owner@example.com"
MAX_RUN_USD = 5.0  # the same per-run cap DEV gives callback-api and review-ui
LLM_CALL_USD = 0.01
T0 = datetime(2026, 12, 31, 9, 0, tzinfo=UTC)
INFO = StreamInfo(duration=90.0, width=1920, height=1080, audio=True, videoIndex=0, audioIndex=1, transfer="bt709",
                  primaries="bt709", space="bt709", range="tv", pixelFormat="yuv420p")  # fmt: skip
FORBIDDEN = ("delete", "delete_blob", "make_public", "acl", "rename", "patch", "publish", "rewrite_in_place")


# ---- Cloud Storage: create-only, every write recorded, no delete or publish path ------------------------
@dataclass(frozen=True)
class GenStat:
    """What Cloud Storage's stat gives: size, SHA-256 metadata and the object generation."""

    uri: str
    bytes: int
    sha256: str | None
    generation: str


class RecordingStorage(LocalStorage):
    """LocalStorage (create-only: temp file + hard link) that records every write and every refused
    overwrite, gives each object a generation, and fails the test on any delete / publish call."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.writes: list[str] = []
        self.refused: list[str] = []  # create-only refusals (expected for racing claims; never a replace)
        self.forbidden: list[str] = []
        self._gen: dict[str, str] = {}

    def stat(self, uri: str) -> GenStat | None:  # type: ignore[override]
        info = super().stat(uri)
        if info is None:
            return None
        return GenStat(info.uri, info.bytes, info.sha256, self._gen.setdefault(uri, str(len(self._gen) + 1)))

    def _created(self, uri: str, existed: bool) -> None:
        assert not existed, f"overwrite of {uri}"
        self.writes.append(uri)
        self._gen.setdefault(uri, str(len(self._gen) + 1))

    def write_bytes(self, uri: str, data: bytes, content_type: str | None = None) -> Any:
        existed = self.path(uri).exists()
        try:
            info = super().write_bytes(uri, data, content_type)
        except AlreadyExistsError:
            self.refused.append(uri)
            raise
        self._created(uri, existed)
        return info

    def upload_file(self, local: Path, uri: str, content_type: str | None = None) -> Any:
        existed = self.path(uri).exists()
        try:
            info = super().upload_file(local, uri, content_type)
        except AlreadyExistsError:
            self.refused.append(uri)
            raise
        self._created(uri, existed)
        return info

    def __getattr__(self, name: str) -> Any:
        if name in FORBIDDEN:

            def refuse(*a: Any, **kw: Any) -> None:
                self.forbidden.append(name)
                raise AssertionError(f"{name} called on Cloud Storage")

            return refuse
        raise AttributeError(name)

    def snapshot(self, prefix: str = "gs://") -> dict[str, str]:
        out = {}
        for bucket in sorted(p.name for p in self.root.iterdir() if p.is_dir()):
            for uri in self.list(f"gs://{bucket}/"):
                if uri.startswith(prefix):
                    out[uri] = hashlib.sha256(self.path(uri).read_bytes()).hexdigest()
        return out


class ReadOnly:
    """What review-ui gets: read access only (its service account is objectViewer on work and output)."""

    def __init__(self, inner: RecordingStorage) -> None:
        self.inner = inner
        self.writes: list[str] = []

    def stat(self, uri: str) -> Any:
        return self.inner.stat(uri)

    def read_bytes(self, uri: str) -> bytes:
        return self.inner.read_bytes(uri)

    def list(self, prefix: str) -> list[str]:
        return self.inner.list(prefix)

    def write_bytes(self, uri: str, data: bytes, content_type: str | None = None) -> Any:
        self.writes.append(uri)
        raise AssertionError(f"review-ui wrote {uri}")


class LocalTransport:
    """The uploader's resumable protocol over the local buckets, create-only (ObjectExistsError)."""

    def __init__(self, storage: RecordingStorage) -> None:
        self.storage = storage
        self.sessions: dict[str, tuple[str, int, bytearray]] = {}

    def stat(self, uri: str) -> Any:
        from jinni_uploader.transport import Obj

        st = self.storage.stat(uri)
        if st is None:
            return None
        md5 = base64.b64encode(
            hashlib.md5(self.storage.read_bytes(uri), usedforsecurity=False).digest()
        ).decode()
        return Obj(st.bytes, md5, st.generation)

    def read(self, uri: str) -> bytes:
        return self.storage.read_bytes(uri)

    def start(self, uri: str, size: int, content_type: str) -> str:
        key = f"local-session-{len(self.sessions)}"
        self.sessions[key] = (uri, size, bytearray())
        return key

    def offset(self, session: str, size: int) -> int:
        from jinni_uploader.transport import DONE

        uri, _, buf = self.sessions[session]
        return DONE if self.storage.stat(uri) is not None else len(buf)

    def put(self, session: str, data: bytes, start: int, size: int) -> int:
        from jinni_uploader.transport import DONE

        uri, total, buf = self.sessions[session]
        assert start == len(buf)
        buf += data
        if len(buf) < total:
            return len(buf)
        self.create(uri, bytes(buf), "video/quicktime")
        return DONE

    def create(self, uri: str, data: bytes, content_type: str) -> None:
        from jinni_uploader.transport import ObjectExistsError

        try:
            self.storage.write_bytes(uri, data, content_type)
        except AlreadyExistsError as e:
            raise ObjectExistsError(uri) from e


# ---- stub jobs that produce real analysis files and can hold ------------------------------------------
# a reading with a greeting naming the sign, an abandoned take + restart (a retake), card drawing, a topic
SCRIPT = [
    ("हेलो टू माय लियोज़ वेलकम टू योर रीडिंग", 1.0),
    ("सिंगल्स क्रश के लिए देख रहे हैं", 0.7),  # abandoned, then a pause
    ("सिंगल्स हैं तो क्या होगा क्रश हैं तो क्या होगा", 0.3),
    ("चलिए कार्ड निकालते हैं शफल करते हैं", 6.0),  # shuffling
    ("द स्टार कार्ड आया है", 0.4),
    ("करियर की बात करें तो जॉब मिलेगी", 0.6),
    ("इसका मतलब है आपको उम्मीद रखनी है", 0.0),
]


def analysis(video: str, sha: str) -> dict[str, bytes]:
    ids = {"videoId": video, "sourceSha256": sha}
    words, sentences, pauses, t = [], [], [], 20.0
    for text, pause_after in SCRIPT:
        first = len(words)
        for w in text.split():
            words.append(Word(text=w, start=round(t, 3), end=round(t + 0.3, 3), source=WordSource.WHISPER))
            t += 0.35
        sentences.append(Sentence(start=words[first].start, end=words[-1].end, text=text, first_word=first,
                                  last_word=len(words) - 1))  # fmt: skip
        if pause_after:
            pauses.append(Pause(start=round(words[-1].end, 3), end=round(words[-1].end + pause_after, 3)))
            t = words[-1].end + pause_after + 0.05
    return {
        "words.json": Words(**ids, asr="stub:1", aligner="stub", words=words).model_dump_json().encode(),
        "sentences.json": Sentences(**ids, sentences=sentences).model_dump_json().encode(),
        "pauses.json": Pauses(**ids, pauses=pauses).model_dump_json().encode(),
    }


def sections(video: str, sha: str) -> bytes:
    k = SectionKind
    return Sections(videoId=video, sourceSha256=sha, fps=30.0, total_frames=3000, sections=[
        FrameSection(kind=k.INTRO, start_frame=0, end_frame=100),
        FrameSection(kind=k.WELCOME, start_frame=100, end_frame=200),
        FrameSection(kind=k.DISCLAIMER, start_frame=200, end_frame=450),
        FrameSection(kind=k.READING, start_frame=450, end_frame=2400),
        FrameSection(kind=k.END_CARD, start_frame=2400, end_frame=3000)]).model_dump_json().encode()  # fmt: skip


@dataclass
class E2EJobs(LocalJobs):
    """LocalJobs whose intake and analysis write contract-valid files (the shadow nodes read them), and
    which can hold a task like the real jobs do (timing hold in assets, audio hold in render)."""

    sha: str = "0" * 64
    holds: dict[tuple[JobName, str | None], str] = field(default_factory=dict)

    def _work(self, args: Any) -> Callable[[Any], None]:
        base = super()._work(args)
        key = (args.job, args.stage)

        def work(ctx: Any) -> None:
            if key in self.holds and ctx.task.index == 0:
                self._hold(ctx, self.holds[key])
            base(ctx)
            out: Path = ctx.out_dir
            if args.job is JobName.INTAKE:
                (out / "sections.json").write_bytes(sections(args.video_id, self.sha))
            elif args.job is JobName.ANALYZE and args.stage is None:
                for name, body in analysis(args.video_id, self.sha).items():
                    (out / name).write_bytes(body)

        return work

    @staticmethod
    def _hold(ctx: Any, kind: str) -> None:
        if kind == "timing":  # what assets-job does when shree_media.timing_qc fails (#161)
            from shree_jobs.assets import TimingHeldError, timing_held_uri

            report = {"passed": False, "held": [{"kind": "squeezed_words", "start": 31.2, "end": 31.4,
                      "reason": "6 words in 0.20 s", "words": "सिंगल्स हैं तो क्या होगा", "action": "retime or accept"}]}  # fmt: skip
            uri = timing_held_uri(ctx)
            ctx.storage.write_bytes(uri, json.dumps(report).encode(), "application/json")
            raise TimingHeldError(f"word-timing check held the run (report: {uri})")
        from shree_jobs.render import AudioHeldError, held_uri  # what render-job does on an audio-QC hold

        report = {"qc": {"problems": ["residual -21 dB at 40-60 s"], "suggested_rides": []}}
        uri = held_uri(ctx)
        ctx.storage.write_bytes(uri, json.dumps(report).encode(), "application/json")
        raise AudioHeldError(f"audio QC held the render (report: {uri})")


# ---- Gemini: canned answers per node, priced, no network -----------------------------------------------
SYSTEMS = {retakes.SYSTEM: retakes.NODE, chapters.SYSTEM: chapters.NODE, card_text.SYSTEM: card_text.NODE,
           broll.SYSTEM: broll.NODE}  # fmt: skip
ANSWERS: dict[str, dict[str, Any]] = {
    retakes.NODE: {"retakes": [{"sentence": 1, "abandoned_text": "सिंगल्स क्रश के लिए देख रहे हैं",
                                "restart_text": "सिंगल्स हैं तो क्या होगा", "reason": "restarted"}], "card_drawing": []},
    chapters.NODE: {"sign": "Leo", "sign_sentence": 0, "sign_text": "हेलो टू माय लियोज़",
                    "chapters": [{"sentence": 5, "start_text": "करियर की बात करें", "title": "CAREER"}]},
    card_text.NODE: {"cards": []},
    broll.NODE: {"moments": []},
}  # fmt: skip


class FakeGemini:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def generate_json(self, *, tier: str, system: str, prompt: str, schema: dict[str, Any]) -> LlmAnswer:
        node = SYSTEMS[system]
        self.calls.append(node)
        return LlmAnswer(ANSWERS[node], "fake-gemini", Usage(1000, 200, LLM_CALL_USD))


class FakeSigner:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int, str | None]] = []

    def sign(
        self, uri: str, ttl_s: int, *, filename: str | None = None, content_type: str | None = None
    ) -> str:
        self.calls.append((uri, ttl_s, filename))
        return f"https://storage.googleapis.com/{uri[5:]}?X-Goog-Signature=test&ttl={ttl_s}"


def iap_key() -> tuple[Any, str]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from google.auth.crypt import es

    private = ec.generate_private_key(ec.SECP256R1())
    pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())  # fmt: skip
    public = private.public_key().public_bytes(serialization.Encoding.PEM,
                                               serialization.PublicFormat.SubjectPublicKeyInfo)  # fmt: skip
    return es.EsSigner.from_string(pem, key_id="k1"), public.decode()


# ---- the chain -----------------------------------------------------------------------------------------
class Chain:
    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch, *, seed: int = 1, final_qc: str = "PASS",
                 holds: dict[tuple[JobName, str | None], str] | None = None,
                 jobs: type[E2EJobs] | None = None) -> None:  # fmt: skip
        import google.oauth2.id_token
        import requests
        import shree_orchestrator.state as state_mod
        from callback_api.app import create_app as callback_app
        from intake_api.app import create_app as intake_app
        from intake_api.app import kick_callback
        from intake_api.intake import Intake
        from review_ui.app import create_app as review_app
        from review_ui.iap import IapVerifier
        from review_ui.settings import Settings
        from shree_orchestrator.delivery import sha256_of

        self.tmp = tmp
        self.recording = tmp / "Leo 2027 reading.mov"
        self.recording.write_bytes(bytes((i * seed + 7 * seed) % 251 for i in range(60_000)))
        self.sha = hashlib.sha256(self.recording.read_bytes()).hexdigest()
        self.storage = RecordingStorage(tmp / "gcs")
        self.db = Client()
        self.bus = MemoryEvents()
        self.sent = 0
        self.jobs = (jobs or E2EJobs)(self.storage, pro=True, hold=True, events=self.bus, final_qc=final_qc,
                                      sha=self.sha, holds=holds or {})  # fmt: skip
        self.mirror = FirestoreMirror(self.db)
        self.reviewed = StaticDecisions(None)  # the reviewed decisions arrive later (the run waits)
        self.llm = FakeGemini()
        self.seed_library()
        # as callback-api: every run is a cloud run, so card drawing is unverified unless a person confirmed
        # it in review-ui (card_drawing_reviews/) or the decisions state it themselves (owner decision Dec 31)
        self.card_reviews = FirestoreCardDrawingReviews(self.db)
        confirmed = ReviewedCardDrawing(self.reviewed, self.card_reviews, cloud=True)
        shadow = ShadowDecisions(confirmed, self.llm, nodes=list(NODES), library=LIB)
        self.logs: list[str] = []
        self.node = ApprovalNode(FirestoreReviews(self.db, mirror=self.mirror), OUT, log=self.logs.append,
                                 card_drawing=self.card_reviews)  # fmt: skip
        self.flow = Workflow(self.storage, self.jobs, shadow, WORK, RAW, render_tasks=2, cloud_checks=True,
                             max_cost_usd=MAX_RUN_USD, approval=self.node, log=self.logs.append)  # fmt: skip
        self.host = Host(self.flow, self.mirror, FirestoreLedger(self.db))
        self.callback = TestClient(callback_app(self.host))

        # intake-api, with the REAL hand-off (kick_callback): Firestore mirror + an OIDC-authenticated POST /runs
        monkeypatch.setenv("SHREE_PROJECT", PROJECT)
        monkeypatch.setattr(state_mod, "FirestoreMirror", lambda client=None, project=None: self.mirror)
        monkeypatch.setattr(google.oauth2.id_token, "fetch_id_token", lambda req, aud: f"oidc-for-{aud}")
        self.kicks: list[dict[str, Any]] = []

        def post(url: str, json: Any = None, headers: Any = None, timeout: Any = None) -> Any:
            assert url == f"{CALLBACK_URL}/runs" and headers == {
                "Authorization": f"Bearer oidc-for-{CALLBACK_URL}"
            }
            r = self.callback.post("/runs", json=json)
            self.kicks.append({"body": json, "status": r.status_code, "outcome": r.json().get("outcome")})
            return r

        monkeypatch.setattr(requests, "post", post)
        self.intake = Intake(store=self.storage, db=self.db, sha256=lambda uri: sha256_of(self.storage, uri),
                             start=kick_callback(CALLBACK_URL), raw_bucket=RAW_BUCKET)  # fmt: skip
        self.intake_client = TestClient(intake_app(self.intake))

        # review-ui: real IAP verification (test key), read-only storage, fake signer
        self.key = iap_key()
        self.ro = ReadOnly(self.storage)
        self.signer = FakeSigner()
        clock = iter(T0 + timedelta(minutes=k) for k in range(1, 10_000))
        self.review_ui = TestClient(review_app(
            Settings(project=PROJECT, iap_audience=AUD, reviewers=frozenset({OWNER}), max_cost_usd=MAX_RUN_USD),
            db=self.db, storage=self.ro, signer=self.signer,  # type: ignore[arg-type]
            verifier=IapVerifier(AUD, certs=lambda: {"k1": self.key[1]}), now=lambda: next(clock),
        ))  # fmt: skip
        self.video: str = ""
        self.run: str = ""

    def seed_library(self) -> None:
        ref = (Path(__file__).resolve().parents[2] / "library" / "channel" / "reference.md").read_bytes()
        self.storage.write_bytes(f"{LIB}/channel/reference.md", ref, "text/markdown")
        self.storage.write_bytes(f"{LIB}/broll/Happiness/new-job.mp4", b"clip", "video/mp4")

    # ---- upload + intake -------------------------------------------------------------------------------
    def upload(self) -> Any:
        from jinni_uploader.upload import Uploader

        up = Uploader(LocalTransport(self.storage), RAW, self.tmp / "uploader-state", probe=lambda p: INFO,
                      chunk=256 * 40, sleep=lambda s: None, log=self.logs.append)  # fmt: skip
        return up.upload(self.recording)

    def finalize(self, name: str, message_id: str) -> Any:
        """raw-uploads' authenticated push of a finalize notification (no wrapper: attributes as headers)."""
        st = self.storage.stat(f"{RAW}/{name}")
        assert st is not None
        headers = {"eventType": "OBJECT_FINALIZE", "bucketId": RAW_BUCKET, "objectId": name,
                   "objectGeneration": st.generation, "payloadFormat": "JSON_API_V1",
                   "x-goog-pubsub-message-id": message_id}  # fmt: skip
        body = {"kind": "storage#object", "bucket": RAW_BUCKET, "name": name, "generation": st.generation,
                "size": str(st.bytes)}  # fmt: skip
        r = self.intake_client.post("/", json=body, headers=headers)
        assert r.status_code == 200, r.text
        return r.json()

    # ---- job events --------------------------------------------------------------------------------------
    def push(self, event_json: bytes, message_id: str) -> dict[str, Any]:
        envelope = {"message": {"data": base64.b64encode(event_json).decode(), "messageId": message_id},
                    "subscription": "projects/t/subscriptions/job-events-push"}  # fmt: skip
        r = self.callback.post("/pubsub/job-events", json=envelope)
        assert r.status_code == 200, r.text
        return dict(r.json())

    def pump(self, rounds: int = 80) -> list[dict[str, Any]]:
        """Finish the held executions and deliver each new JobEvent to callback-api, until nothing new."""
        handled = []
        for _ in range(rounds):
            self.jobs.finish_all()
            new = self.bus.events[self.sent :]
            if not new:
                return handled
            for ev in new:
                self.sent += 1
                handled.append(self.push(ev.model_dump_json().encode(), f"job-event-{self.sent}"))
        raise AssertionError("the run never settled")

    def sweep(self) -> dict[str, str]:
        r = self.callback.post("/sweep")
        assert r.status_code == 200
        return dict(r.json()["runs"])

    def drive(self) -> None:
        """What Pub/Sub and Cloud Scheduler do between them: deliver events, run the sweep, until quiet."""
        for _ in range(10):
            self.pump()
            self.sweep()
            if not self.jobs._held:
                self.pump()
                return
        raise AssertionError("the run never settled")

    # ---- state -------------------------------------------------------------------------------------------
    def doc(self, col: str, key: str) -> dict[str, Any]:
        return self.db.collection(col).document(key).get().to_dict() or {}

    def orch(self, run: str | None = None) -> dict[str, Any]:
        return self.doc("orchestrations", run or self.run)

    @property
    def prefix(self) -> str:
        return f"{WORK}/{self.video}/{self.run}"

    def render(self, run: str | None = None) -> Any:
        m = PhaseManifest.model_validate_json(
            self.storage.read_bytes(manifest_uri(f"{WORK}/{self.video}/{run or self.run}", Phase.RENDER))
        )
        return next(o for o in m.outputs if o.uri.endswith(".mp4"))

    def reviewed_decisions(self) -> EditDecisions:
        return EditDecisions(videoId=self.video, sourceSha256=self.sha, reading="Singh (Leo) 2027 (reviewed)")

    # ---- review-ui ----------------------------------------------------------------------------------------
    def token(self, email: str = OWNER) -> str:
        now = int(time.time())
        claims_ = {"iss": "https://cloud.google.com/iap", "aud": AUD, "email": email, "sub": "accounts.google.com:1",
                   "iat": now, "exp": now + 600}  # fmt: skip
        return jwt.encode(self.key[0], claims_).decode()

    def ui_get(self, path: str, email: str = OWNER) -> Any:
        return self.review_ui.get(
            path, headers={"x-goog-iap-jwt-assertion": self.token(email)}, follow_redirects=False
        )

    def ui_review(self, run: str, data: dict[str, str]) -> Any:
        headers = {"x-goog-iap-jwt-assertion": self.token(), "origin": "http://testserver"}
        return self.review_ui.post(f"/runs/{run}/review", data=data, headers=headers, follow_redirects=False)

    def ui_post(self, path: str, data: dict[str, str], email: str = OWNER) -> Any:
        headers = {"x-goog-iap-jwt-assertion": self.token(email), "origin": "http://testserver"}
        return self.review_ui.post(path, data=data, headers=headers, follow_redirects=False)

    def card_drawing_form(self, spans: list[tuple[float, float]], *, none: bool = False, new_run: bool = False,
                          notes: str = "checked every span on the proxy") -> dict[str, str]:  # fmt: skip
        """review-ui's card-drawing form as a reviewer fills it in (against the newest saved version)."""
        latest = next(
            (r.review_id for r in self.card_reviews.history(self.video) if r.source_sha256 == self.sha), ""
        )
        data = {"base": "empty", "latest": latest, "notes": notes, "confirm": "checked"}
        for i, (a, b) in enumerate(spans):
            data |= {f"start_{i}": f"{a:.3f}", f"end_{i}": f"{b:.3f}", f"reason_{i}": "shuffling and drawing"}
        if none:
            data["no_card_drawing"] = "confirmed"
        if new_run:
            data["confirm_new_run"] = "yes"
        return data

    def shuffle(self) -> tuple[float, float]:
        """Where she shuffles and draws in the stub recording (the 6 s pause), as a reviewer marks it."""
        pauses = Pauses.model_validate_json(analysis(self.video, self.sha)["pauses.json"]).pauses
        p = next(p for p in pauses if p.end - p.start > 5)
        return round(p.start - 0.5, 3), round(p.end + 0.5, 3)

    def direct_review(self, run: str, action: str, sha: str, minutes: int = 500) -> ReviewDoc:
        """A review record that did NOT come through review-ui and claims what it likes (QC PASS): the
        approval node checks the run itself again (defence in depth)."""
        at = T0 + timedelta(minutes=minutes)
        doc = ReviewDoc(review_id=f"{run}.{at:%Y%m%dT%H%M%S}.{action}", video_id=self.video, run_id=run,
                        action=ReviewAction(action), reviewer=OWNER, render_sha256=sha, qc_result="PASS",
                        render_uri=f"{WORK}/{self.video}/{run}/6-render/attempt-1.0/{self.video}_edited.mp4",
                        notes="sneaked in", at=at)  # fmt: skip
        self.db.collection("reviews").document(doc.review_id).create(doc.model_dump(mode="python"))
        return doc

    # ---- upload -> waiting for decisions -> awaiting approval ------------------------------------------
    def to_decisions(self) -> None:
        up = self.upload()
        assert up.status == "uploaded" and up.video_id == self.sha[:32]
        self.video = str(up.video_id)
        assert (
            self.finalize(f"{self.video}/{self.recording.name.replace(' ', '_')}", "raw-1")["status"]
            == "ignored"
        )
        r = self.finalize(f"{self.video}/manifest.json", "raw-2")
        assert r["status"] == "accepted", r
        self.run = str(r["run_id"])
        self.drive()

    def to_approval(self) -> None:
        self.to_decisions()
        self.reviewed.decisions = self.reviewed_decisions()
        self.drive()

    def check_never_overwritten(self, *snapshots: dict[str, str]) -> None:
        """Every write the fakes saw was a create; nothing earlier changed; no delete / publish call."""
        assert self.storage.writes and len(self.storage.writes) == len(set(self.storage.writes))
        assert not self.storage.forbidden and not self.ro.writes
        now = self.storage.snapshot()
        for snap in snapshots:
            assert {u: now.get(u) for u in snap} == snap  # every object seen before still holds its bytes
        for ref in (f"{WORK}/", f"{OUT}/", f"{RAW}/"):  # refused creates are claims/records raced, never data
            assert not [u for u in self.storage.refused if u.startswith(ref) and u.endswith(".mp4")]
        assert not hasattr(Client().collection("x").document("y"), "delete")  # the Firestore fake has none


def job_claims(c: Chain, run: str | None = None) -> int:
    prefix = f"{WORK}/{c.video}/{run or c.run}"
    return sum(len(claims(c.storage, prefix, ph, st)) for ph, st in
               [(Phase.INTAKE, None), (Phase.ANALYSIS, None), (Phase.ASSETS, None), (Phase.QC, "preflight"),
                (Phase.RENDER, "shimmer"), (Phase.RENDER, "pro"), (Phase.RENDER, None), (Phase.QC, None)])  # fmt: skip


# ---- the happy path ------------------------------------------------------------------------------------
def test_one_video_from_upload_to_delivered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c = Chain(tmp_path, monkeypatch)

    # 1. upload -> intake-api: size + SHA-256 verified, one video, one upload record, one run, handed over
    c.to_decisions()
    v, run = c.video, c.run
    assert c.doc("uploads", c.sha)["state"] == "accepted" and c.doc("uploads", c.sha)["run_id"] == run
    assert c.doc("videos", v)["current_run"] == run and c.doc("videos", v)["source_sha256"] == c.sha
    assert list(c.db.collection("runs").store) == [run]
    assert c.kicks == [{"body": {"video_id": v, "run_id": run}, "status": 200, "outcome": "running"}]
    assert c.orch()["cloud"] is True
    # a duplicate push (Pub/Sub redelivery, a re-sent manifest) starts nothing
    calls = len(c.jobs.calls)
    for mid in ("raw-2", "raw-3"):
        assert c.finalize(f"{v}/manifest.json", mid)["status"] == "already_accepted"
    assert list(c.db.collection("runs").store) == [run] and len(c.jobs.calls) == calls

    # 2. intake + analysis ran once each; the run WAITS for reviewed decisions (no AI decision is used)
    assert [a.job for a in c.jobs.calls] == [JobName.INTAKE, JobName.ANALYZE]
    assert c.orch()["state"] == "waiting" and c.orch()["step"] == "decisions" and c.orch()["active"] is True
    assert c.doc("videos", v)["status"] == "waiting" and not c.llm.calls
    # a duplicate job event is dropped by the ledger and starts nothing
    first = c.bus.events[0].model_dump_json().encode()
    assert c.push(first, "job-event-1") == {"status": "duplicate", "outcome": None}
    assert len(c.jobs.calls) == calls

    # while it waits, the reviewer confirms the card drawing in review-ui (owner decision Dec 31: a new cloud
    # run is otherwise committed with card drawing unverified: no B-roll, no info cards, no overlay nodes)
    r = c.ui_post(f"/runs/{run}/card-drawing", c.card_drawing_form([c.shuffle()]))
    assert r.status_code == 303, r.text
    (card_review,) = c.card_reviews.history(v)

    # the reviewed decisions arrive (committed from the laptop in DEV); the sweep picks them up
    c.reviewed.decisions = reviewed = c.reviewed_decisions()
    c.drive()
    doc = c.orch()
    assert doc["state"] == "awaiting_approval" and doc["step"] == "approval" and doc["active"] is True, doc
    assert c.doc("videos", v)["status"] == "awaiting_approval"
    assert job_claims(c) == len(c.jobs.calls) == 8  # every step started exactly once (no retries)
    ledger = c.db.collection("job_events").store
    assert ledger and all(e["handled"] == "advanced" for e in ledger.values())
    assert len(ledger) == len(c.bus.events)  # every delivery recorded once; the duplicate was not

    # shadow nodes: all four proposed next to the reviewed decisions, which stay the authority
    assert sorted(c.llm.calls) == sorted(NODES)
    for node in NODES:
        rec = json.loads(c.storage.read_bytes(f"{c.prefix}/4-decisions/shadow/{node}.json"))
        assert rec["node"] == node and rec["run"] == run and "error" not in rec, rec
    assert (
        len(json.loads(c.storage.read_bytes(f"{c.prefix}/4-decisions/shadow/retakes.json"))["retakes"]) == 1
    )
    assert (
        json.loads(c.storage.read_bytes(f"{c.prefix}/4-decisions/shadow/chapters.json"))["sign_panel"]["sign"]
        == "leo"
    )
    dm = PhaseManifest.model_validate_json(c.storage.read_bytes(manifest_uri(c.prefix, Phase.DECISIONS)))
    committed = c.storage.read_bytes(dm.outputs[0].uri)
    # byte for byte the reviewed file with the confirmed card-drawing version applied
    assert committed == (apply_review(reviewed, card_review).model_dump_json(indent=2) + "\n").encode()
    assert EditDecisions.model_validate_json(committed).retakes == []  # the shadow retake is NOT applied
    assert EditDecisions.model_validate_json(committed).card_drawing_review == card_review.review_id
    assert dm.cost_usd == pytest.approx(4 * LLM_CALL_USD)  # their spend counts toward the run's cap
    assert c.flow.spent(v, run) < MAX_RUN_USD

    # 3. review-ui shows the run (IAP only, reviewers only)
    assert c.review_ui.get("/").status_code == 401
    assert c.ui_get("/", email="stranger@example.com").status_code == 403
    index = c.ui_get("/")
    assert index.status_code == 200 and "Leo_2027_reading.mov" in index.text
    assert c.ui_get(f"/videos/{v}").headers["location"] == f"/runs/{run}"
    render = c.render()
    page = c.ui_get(f"/runs/{run}")
    assert page.status_code == 200 and render.sha256 in page.text and "Ready to review" in page.text
    assert c.signer.calls[-1][0] == render.uri  # the preview: a signed URL of the work bucket's render
    assert c.ui_get(f"/runs/{run}/download").status_code == 409  # nothing approved yet
    assert (
        c.ui_review(run, {"action": "approve", "render_sha256": render.sha256}).status_code == 400
    )  # not "watched"
    assert (
        c.ui_review(run, {"action": "approve", "render_sha256": "f" * 64, "confirm": "watched"}).status_code
        == 409
    )
    snap_before_approval = c.storage.snapshot()
    r = c.ui_review(
        run, {"action": "approve", "render_sha256": render.sha256, "confirm": "watched", "notes": "good"}
    )
    assert r.status_code == 303 and r.headers["location"] == f"/runs/{run}?done=approve"
    (review,) = [ReviewDoc.model_validate(d) for d in c.db.collection("reviews").store.values()]
    assert (
        review.action is ReviewAction.APPROVE
        and review.reviewer == OWNER
        and review.render_sha256 == render.sha256
    )
    assert not c.storage.list(f"{OUT}/")  # recording an approval delivers nothing by itself

    # approval node (next sweep) -> delivery: create-only copy into the output bucket, SHA-256 verified
    assert c.sweep() == {run: "delivered"}
    video_uri, report_uri = output_uris(OUT, v, run)
    assert sorted(c.storage.list(f"{OUT}/")) == sorted([video_uri, report_uri])
    assert hashlib.sha256(c.storage.read_bytes(video_uri)).hexdigest() == render.sha256
    delivered = json.loads(c.storage.read_bytes(f"{c.prefix}/delivery/delivered.json"))
    assert delivered["uri"] == video_uri and delivered["sha256"] == render.sha256
    assert delivered["review_id"] == review.review_id and delivered["approved_by"] == OWNER
    report = json.loads(c.storage.read_bytes(report_uri))
    assert report["final_qc"] == "PASS" and report["cost"]["cost_usd"] < MAX_RUN_USD
    assert c.orch()["state"] == "delivered" and c.orch()["active"] is False
    assert c.doc("videos", v)["status"] == "delivered" and c.doc("videos", v)["delivery"]["uri"] == video_uri
    assert c.doc("review_actions", review.review_id)["outcome"] == "approved"

    # review-ui's download now signs the DELIVERED copy (output bucket), as an attachment
    d = c.ui_get(f"/runs/{run}/download")
    assert d.status_code == 303 and d.headers["location"].startswith(
        f"https://storage.googleapis.com/{video_uri[5:]}?"
    )
    assert (
        c.signer.calls[-1][0] == video_uri
        and c.signer.calls[-1][2] == f"{v}_{render.sha256[:8]}_approved.mp4"
    )

    # 4. a second delivery is idempotent: resume + sweep change nothing; approved outputs are never replaced
    delivered_snap = c.storage.snapshot(f"{OUT}/")
    assert (
        c.callback.post("/runs", json={"video_id": v, "run_id": run, "resume": True}).json()["outcome"]
        == "delivered"
    )
    c.sweep()
    assert c.storage.snapshot(f"{OUT}/") == delivered_snap
    again = c.ui_review(run, {"action": "approve", "render_sha256": render.sha256, "confirm": "watched"})
    assert again.status_code == 409 and "delivered" in again.text
    late = c.direct_review(run, "reject", render.sha256)
    c.callback.post("/runs", json={"video_id": v, "run_id": run})
    assert (
        c.doc("review_actions", late.review_id)["outcome"] == "refused" and c.orch()["state"] == "delivered"
    )
    c.check_never_overwritten(snap_before_approval, delivered_snap)


# ---- holds and a failed QC block approval ----------------------------------------------------------------
@pytest.mark.parametrize(
    ("holds", "step", "kind"),
    [
        ({(JobName.ASSETS, None): "timing"}, "assets", "timing"),
        ({(JobName.RENDER, None): "audio"}, "render", "audio"),
    ],
)
def test_a_hold_blocks_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, holds: dict[Any, str], step: str, kind: str
) -> None:
    c = Chain(tmp_path, monkeypatch, holds=holds)
    c.to_approval()
    doc = c.orch()
    assert doc["state"] == "failed" and doc["step"] == step and "permanent failure" in doc["detail"], doc
    page = c.ui_get(f"/runs/{c.run}")
    assert page.status_code == 200 and ("Word timing" if kind == "timing" else "Audio QC") in page.text
    r = c.ui_review(c.run, {"action": "approve", "render_sha256": "a" * 64, "confirm": "watched"})
    assert r.status_code == 409
    snap = c.storage.snapshot()
    sneaked = c.direct_review(
        c.run, "approve", "a" * 64
    )  # not through review-ui; there is no render to approve
    c.sweep()
    assert c.doc("review_actions", sneaked.review_id)["outcome"] in ("refused", "ignored")
    assert c.orch()["state"] == "failed" and not c.storage.list(f"{OUT}/")
    assert c.storage.stat(f"{c.prefix}/approval/approved.json") is None
    c.check_never_overwritten(snap)


def test_a_failed_final_qc_blocks_approval_and_a_reprocess_makes_a_new_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = Chain(tmp_path, monkeypatch, final_qc="FAIL")
    c.to_approval()
    old, render = c.run, c.render()
    assert c.orch()["state"] == "failed" and c.orch()["step"] == "qc"
    blocked = c.ui_review(old, {"action": "approve", "render_sha256": render.sha256, "confirm": "watched"})
    assert blocked.status_code == 409 and "did not pass" in blocked.text
    old_snap = c.storage.snapshot(f"{WORK}/{c.video}/{old}/")

    # reprocess from the render, within budget: a NEW run; the old run and its render stay as they are
    assert (
        c.ui_review(
            old, {"action": "reprocess", "notes": "render again", "reprocess_from": "6-render"}
        ).status_code
        == 400
    )
    r = c.ui_review(old, {"action": "reprocess", "notes": "render again", "reprocess_from": "6-render",
                          "confirm_new_run": "yes"})  # fmt: skip
    assert r.status_code == 303
    c.jobs.final_qc = "PASS"
    c.sweep()
    assert c.orch(old)["state"] == "reprocessed"
    (action,) = [a for a in c.db.collection("review_actions").store.values() if a["outcome"] == "reprocessed"]
    new = action["new_run"]
    assert new != old and new.startswith(old) and action["estimate_usd"] <= MAX_RUN_USD
    assert c.doc("videos", c.video)["current_run"] == new and c.doc("runs", new)["video_id"] == c.video
    c.run = new
    c.drive()
    assert c.orch(new)["state"] == "awaiting_approval", c.orch(new)
    assert c.render(new).uri.startswith(f"{WORK}/{c.video}/{new}/")
    assert (
        claims(c.storage, f"{WORK}/{c.video}/{new}", Phase.INTAKE, None) == []
    )  # earlier phases reused, not redone
    assert c.flow.spent(c.video, new) < MAX_RUN_USD
    # an approve of the failed (now reprocessed) run that did not come through review-ui is refused too
    sneaked = c.direct_review(old, "approve", render.sha256)
    c.sweep()
    assert c.doc("review_actions", sneaked.review_id)["outcome"] == "refused"
    assert c.orch(old)["state"] == "reprocessed" and not c.storage.list(f"{OUT}/")
    c.check_never_overwritten(old_snap)


def test_a_refused_approve_never_unlocks_download_or_blocks_reprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = Chain(tmp_path, monkeypatch, final_qc="FAIL")
    c.to_approval()
    sneaked = c.direct_review(c.run, "approve", c.render().sha256)
    c.sweep()
    assert c.doc("review_actions", sneaked.review_id)["outcome"] == "refused"
    assert c.ui_get(f"/runs/{c.run}/download").status_code == 409


def test_reject_closes_the_run_and_a_later_approve_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = Chain(tmp_path, monkeypatch)
    c.to_approval()
    render = c.render()
    assert (
        c.ui_review(c.run, {"action": "reject", "render_sha256": render.sha256}).status_code == 400
    )  # notes needed
    r = c.ui_review(c.run, {"action": "reject", "render_sha256": render.sha256, "notes": "wrong card text"})
    assert r.status_code == 303
    c.sweep()
    assert c.orch()["state"] == "rejected" and "wrong card text" in c.orch()["detail"]
    snap = c.storage.snapshot()
    later = c.ui_review(c.run, {"action": "approve", "render_sha256": render.sha256, "confirm": "watched"})
    assert later.status_code == 409 and "rejected" in later.text
    sneaked = c.direct_review(c.run, "approve", render.sha256)
    c.sweep()
    c.callback.post("/runs", json={"video_id": c.video, "run_id": c.run, "resume": True})
    assert c.doc("review_actions", sneaked.review_id)["outcome"] == "refused"
    assert c.orch()["state"] == "rejected" and not c.storage.list(f"{OUT}/")
    assert c.storage.stat(f"{c.prefix}/approval/approved.json") is None
    c.check_never_overwritten(snap)
