# ruff: noqa: E501
"""review-ui: IAP on every request, listing, the run page (holds, QC, preview), create-only review records,
no publish / delete path, read-only on Cloud Storage."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
import review_ui
from fastapi.testclient import TestClient
from google.auth import crypt, jwt
from review_ui.app import create_app
from review_ui.iap import IapError, IapVerifier
from review_ui.settings import Settings, SettingsError
from shree_contracts import CardDrawingReview, ReviewAction, ReviewDoc
from shree_orchestrator.fakes import Client

PROJECT = "t"
WORK = f"{PROJECT}-shree-work"
V = "a" * 32
RUN = "auto-aaaaaaaa-11111111"
P = f"gs://{WORK}/{V}/{RUN}"
AUD = "/projects/123/locations/us-central1/services/review-ui"
ORIGIN = {"origin": "http://testserver"}
NOW = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)


# ---- fakes -------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Stat:
    uri: str
    bytes: int


class MemStore:
    """In-memory work bucket. review-ui must never write: any write fails the test."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.writes: list[str] = []

    def put(self, uri: str, data: bytes | dict[str, Any]) -> str:
        self.objects[uri] = data if isinstance(data, bytes) else json.dumps(data).encode()
        return uri

    def stat(self, uri: str) -> Stat | None:
        return Stat(uri, len(self.objects[uri])) if uri in self.objects else None

    def read_bytes(self, uri: str) -> bytes:
        return self.objects[uri]

    def list(self, prefix: str) -> list[str]:
        return sorted(u for u in self.objects if u.startswith(prefix))

    def write_bytes(self, uri: str, data: bytes, content_type: str | None = None) -> Stat:
        self.writes.append(uri)
        raise AssertionError(f"review-ui wrote to Cloud Storage: {uri}")


class FakeSigner:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int, str | None]] = []

    def sign(
        self, uri: str, ttl_s: int, *, filename: str | None = None, content_type: str | None = None
    ) -> str:
        self.calls.append((uri, ttl_s, filename))
        return f"https://storage.googleapis.com/signed/{uri[5:]}?ttl={ttl_s}" + (
            f"&dl={filename}" if filename else ""
        )


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def manifest(phase: str, outputs: list[tuple[str, bytes]], store: MemStore, stage: str | None = None) -> None:
    folder = f"{P}/{phase}" + (f"/{stage}" if stage else "")
    outs = []
    for rel, data in outputs:
        uri = store.put(f"{folder}/attempt-1.0/{rel}", data)
        outs.append({"uri": uri, "sha256": sha(data), "bytes": len(data)})
    store.put(f"{folder}/attempt-1.orchestrator.json", {"attempt": 1})
    store.put(
        f"{folder}/manifest.json",
        {
            "video_id": V,
            "run_id": RUN,
            "phase": phase,
            "job": "render" if phase == "6-render" else "qc",
            "stage": stage,
            "attempt": "1.0",
            "outputs": outs,
            "seconds": 1.0,
            "finished_at": NOW.isoformat(),
        },
    )


RENDER = b"fake mp4 bytes"


def qc_report(result: str = "PASS") -> bytes:
    return json.dumps(
        {
            "video": V,
            "run": RUN,
            "render": f"{P}/6-render/attempt-1.0/{V}_edited.mp4",
            "result": result,
            "checks": [{"name": "integrity", "status": result, "detail": "frames 25590 = plan"}],
            "stills_sheet": "qc_stills.jpg",
            "contact_sheet": "qc_contact_sheet.jpg",
            "crops": [
                {
                    "file": "crops/000510_reading-wide_face.jpg",
                    "moment": "reading-wide",
                    "region": "face",
                    "edit_frame": 510,
                    "source_frame": 985,
                    "box": [0, 0, 10, 10],
                }
            ],
        }
    ).encode()


class World:
    def __init__(
        self, *, render: bool = True, qc: str | None = "PASS", reviewers: frozenset[str] = frozenset()
    ) -> None:
        self.db = Client()
        self.store = MemStore()
        self.signer = FakeSigner()
        self.key = make_key()
        now = NOW
        self.db.collection("videos").document(V).set(
            {
                "video_id": V,
                "source_uri": f"gs://t-shree-raw/{V}/Leo Jan 2027.mov",
                "source_sha256": "b" * 64,
                "status": "awaiting_approval",
                "current_run": RUN,
                "step": None,
                "created_at": now,
                "updated_at": now,
            }
        )
        self.db.collection("runs").document(RUN).set({"run_id": RUN, "video_id": V, "created_at": now})
        self.db.collection("orchestrations").document(RUN).set(
            {
                "run_id": RUN,
                "video_id": V,
                "state": "awaiting_approval",
                "active": False,
                "cloud": True,
                "cost_usd": 4.2,
                "updated_at": now,
            }
        )
        for phase in ("1-intake", "2-analysis", "4-decisions", "5-assets"):
            self.store.put(f"{P}/{phase}/manifest.json", {"phase": phase})
        if render:
            manifest("6-render", [(f"{V}_edited.mp4", RENDER), ("render_report.json", b"{}")], self.store)
        if qc:
            manifest(
                "7-qc",
                [
                    ("qc_report.json", qc_report(qc)),
                    ("qc_stills.jpg", b"\xff\xd8stills"),
                    ("qc_contact_sheet.jpg", b"\xff\xd8contact"),
                    ("crops/000510_reading-wide_face.jpg", b"\xff\xd8crop"),
                ],
                self.store,
            )
        settings = Settings(project=PROJECT, iap_audience=AUD, reviewers=reviewers)
        verifier = IapVerifier(AUD, certs=lambda: {"k1": self.key[1]})
        self.app = create_app(
            settings, db=self.db, storage=self.store, signer=self.signer, verifier=verifier, now=lambda: NOW
        )
        self.client = TestClient(self.app)

    def token(self, email: str = "Owner@Example.com", **over: Any) -> str:
        return make_token(self.key[0], email=email, **over)

    def get(self, path: str, email: str = "owner@example.com", **kw: Any) -> Any:
        return self.client.get(
            path, headers={"x-goog-iap-jwt-assertion": self.token(email)}, follow_redirects=False, **kw
        )

    def post(
        self,
        path: str,
        data: dict[str, str],
        email: str = "owner@example.com",
        headers: dict[str, str] | None = None,
    ) -> Any:
        h = {"x-goog-iap-jwt-assertion": self.token(email), **(ORIGIN if headers is None else headers)}
        return self.client.post(path, data=data, headers=h, follow_redirects=False)

    def reviews(self) -> dict[str, dict[str, Any]]:
        return self.db.collection("reviews").store


def make_key() -> tuple[crypt.Signer, str]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from google.auth.crypt import es

    private = ec.generate_private_key(ec.SECP256R1())
    pem = private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    public = private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return es.EsSigner.from_string(pem, key_id="k1"), public.decode()


def make_token(
    signer: crypt.Signer,
    *,
    email: str = "owner@example.com",
    aud: str = AUD,
    iss: str = "https://cloud.google.com/iap",
    exp_in: int = 600,
) -> str:
    now = int(time.time())
    payload = {
        "iss": iss,
        "aud": aud,
        "email": email,
        "sub": "accounts.google.com:1",
        "iat": now,
        "exp": now + exp_in,
    }
    return jwt.encode(signer, payload).decode()


# ---- IAP -----------------------------------------------------------------------------------------------
def test_version() -> None:
    assert review_ui.__version__ == "0.1.0"


def test_every_page_needs_a_valid_iap_assertion() -> None:
    w = World()
    other = make_key()
    bad = {
        "none": None,
        "garbage": "not-a-jwt",
        "wrong audience": make_token(w.key[0], aud="/projects/999/locations/us-central1/services/other"),
        "wrong issuer": make_token(w.key[0], iss="https://accounts.google.com"),
        "expired": make_token(w.key[0], exp_in=-3600),
        "other key": make_token(other[0]),
    }
    for path in (
        "/",
        f"/runs/{RUN}",
        f"/runs/{RUN}/download",
        f"/runs/{RUN}/qc/qc_stills.jpg",
        "/static/style.css",
    ):
        for why, tok in bad.items():
            headers = {} if tok is None else {"x-goog-iap-jwt-assertion": tok}
            r = w.client.get(path, headers=headers, follow_redirects=False)
            assert r.status_code == 401, (path, why)
            assert "Sign in" in r.text
    # identity headers other than the signed assertion are never trusted
    r = w.client.get(
        "/", headers={"x-goog-authenticated-user-email": "accounts.google.com:owner@example.com"}
    )
    assert r.status_code == 401
    r = w.client.post(
        f"/runs/{RUN}/review",
        data={"action": "reprocess", "notes": "x", "reprocess_from": "4-decisions", "confirm_new_run": "yes"},
        headers=ORIGIN,
    )
    assert r.status_code == 401 and not w.reviews()
    assert w.client.get("/healthz").json() == {"status": "ok"}  # the startup probe only


def test_an_rs256_or_unsigned_token_is_refused() -> None:
    v = IapVerifier(AUD, certs=lambda: {})
    import base64

    def part(d: dict[str, str]) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")

    unsigned = f"{part({'alg': 'none', 'typ': 'JWT'})}.{part({'email': 'a@b.c'})}."
    with pytest.raises(IapError, match="ES256"):
        v(unsigned)
    with pytest.raises(IapError):
        v("")


def test_keys_are_refetched_once_for_an_unknown_key_id() -> None:
    signer, public = make_key()
    fetched: list[int] = []

    def certs() -> dict[str, str]:
        fetched.append(1)
        return {} if len(fetched) == 1 else {"k1": public}

    v = IapVerifier(AUD, certs=certs)
    assert v(make_token(signer, email="A@B.example")).email == "a@b.example"
    assert len(fetched) == 2


def test_reviewers_allowlist_on_top_of_iap() -> None:
    w = World(reviewers=frozenset({"owner@example.com"}))
    assert w.get("/").status_code == 200
    assert w.get("/", email="someone@example.com").status_code == 403


def test_dev_bypass_is_explicit_and_refused_on_cloud_run() -> None:
    with pytest.raises(SettingsError):
        Settings(project="t")  # neither IAP audience nor dev user: fail closed
    s = Settings.from_env({"SHREE_PROJECT": "t", "SHREE_REVIEW_DEV_USER": "Dev@Example.com"})
    assert s.dev_user == "dev@example.com"
    with pytest.raises(SettingsError, match="Cloud Run"):
        Settings.from_env(
            {"SHREE_PROJECT": "t", "SHREE_REVIEW_DEV_USER": "dev@example.com", "K_SERVICE": "review-ui"}
        )
    s = Settings.from_env(
        {"SHREE_PROJECT": "t", "SHREE_IAP_AUDIENCE": AUD, "SHREE_REVIEWERS": "A@x.com, b@y.com"}
    )
    assert s.reviewers == {"a@x.com", "b@y.com"} and s.work_bucket == "t-shree-work"


def test_security_headers() -> None:
    w = World()
    r = w.get(f"/runs/{RUN}")
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["cache-control"] == "no-store"


# ---- pages -----------------------------------------------------------------------------------------------
def test_listing_shows_videos_with_status() -> None:
    w = World()
    w.db.collection("videos").document("c" * 32).set(
        {
            "video_id": "c" * 32,
            "source_uri": "x/Cancer.mov",
            "status": "failed",
            "status_detail": "permanent failure: not a Jinni recording",
            "current_run": "auto-cccccccc-22222222",
            "updated_at": datetime(2026, 12, 1, tzinfo=UTC),
        }
    )
    r = w.get("/")
    assert r.status_code == 200
    assert "Leo Jan 2027.mov" in r.text and "Ready to review" in r.text and f"/runs/{RUN}" in r.text
    assert "Cancer.mov" in r.text and "not a Jinni recording" in r.text
    assert r.text.index("Leo Jan 2027.mov") < r.text.index("Cancer.mov")  # newest first
    assert "owner@example.com" in r.text  # who is signed in (from the assertion, lower-cased)


def test_video_redirects_to_its_current_run() -> None:
    w = World()
    r = w.get(f"/videos/{V}")
    assert r.status_code == 303 and r.headers["location"] == f"/runs/{RUN}"
    assert w.get("/videos/nothex").status_code == 404


def test_run_page_shows_preview_qc_stills_and_actions() -> None:
    w = World()
    r = w.get(f"/runs/{RUN}")
    assert r.status_code == 200
    render_uri = f"{P}/6-render/attempt-1.0/{V}_edited.mp4"
    assert w.signer.calls == [(render_uri, 3600, None)]  # preview: short-lived, inline
    assert f"https://storage.googleapis.com/signed/{render_uri[5:]}?ttl=3600" in r.text
    assert "integrity" in r.text and "PASS" in r.text
    for name in ("qc_stills.jpg", "qc_contact_sheet.jpg", "crops/000510_reading-wide_face.jpg"):
        assert f"/runs/{RUN}/qc/{name}" in r.text
    assert 'value="approve"' in r.text and 'value="reject"' in r.text and 'value="reprocess"' in r.text
    assert sha(RENDER) in r.text
    assert "Download" not in r.text  # not approved yet


def test_qc_images_are_streamed_only_when_the_manifest_lists_them() -> None:
    w = World()
    r = w.get(f"/runs/{RUN}/qc/qc_stills.jpg")
    assert (
        r.status_code == 200 and r.content == b"\xff\xd8stills" and r.headers["content-type"] == "image/jpeg"
    )
    assert w.get(f"/runs/{RUN}/qc/crops/000510_reading-wide_face.jpg").content == b"\xff\xd8crop"
    w.store.put(f"{P}/7-qc/attempt-1.0/secret.jpg", b"not listed")
    for name in ("secret.jpg", "qc_report.json", "../6-render/attempt-1.0/x.jpg", "%2e%2e/x.jpg"):
        assert w.get(f"/runs/{RUN}/qc/{name}").status_code == 404, name
    assert w.get("/runs/no-such-run/qc/qc_stills.jpg").status_code == 404


def test_run_page_shows_timing_and_audio_holds_with_moments_and_actions() -> None:
    w = World(render=False, qc=None)
    w.store.put(f"{P}/5-assets/manifest.json", b"")  # replaced below: assets is held, so no manifest
    del w.store.objects[f"{P}/5-assets/manifest.json"]
    w.store.put(f"{P}/5-assets/attempt-1.orchestrator.json", {"attempt": 1})
    w.store.put(
        f"{P}/5-assets/attempt-1.timing-held-task-000.json",
        {
            "passed": False,
            "held": [
                {
                    "kind": "squeezed_words",
                    "start": 61.2,
                    "end": 61.4,
                    "reason": "6 words in 0.20 s",
                    "words": "aapke liye bahut accha samay",
                    "action": "Listen to the original at 1:01.2-1:01.4 ...",
                }
            ],
        },
    )
    w.db.collection("orchestrations").document(RUN).set(
        {
            "run_id": RUN,
            "video_id": V,
            "state": "failed",
            "step": "assets",
            "detail": "permanent failure, not retried: word-timing check held the run",
            "active": False,
            "updated_at": NOW,
        }
    )
    r = w.get(f"/runs/{RUN}")
    assert r.status_code == 200
    assert "Held: a person must act" in r.text and "Word timing" in r.text
    assert (
        "1:01.2-1:01.4" in r.text
        and "6 words in 0.20 s" in r.text
        and "aapke liye bahut accha samay" in r.text
    )
    assert "Listen to the original at 1:01.2" in r.text and "timing_accepts" in r.text
    assert "word-timing check held the run" in r.text
    assert 'value="approve"' not in r.text and 'value="reject"' not in r.text  # nothing rendered to judge
    assert 'value="reprocess"' in r.text
    assert not w.signer.calls

    # the same run later: assets passed on attempt 2, render held on audio
    w.store.put(f"{P}/5-assets/attempt-2.orchestrator.json", {"attempt": 2})
    w.store.put(f"{P}/5-assets/manifest.json", {"phase": "5-assets"})
    w.store.put(f"{P}/6-render/attempt-1.orchestrator.json", {"attempt": 1})
    w.store.put(
        f"{P}/6-render/attempt-1.audio-held-task-000.json",
        {
            "qc": {
                "passed": False,
                "problems": ["distortion at 340.0 s: residual -22.1 dB (max -25.0)"],
                "suggested_rides": [
                    {
                        "start": 352.115,
                        "end": 352.405,
                        "seconds": 0.19,
                        "over_ceiling_db": 2.4,
                        "local_residual_db": -12.0,
                        "gain_db": -3.4,
                        "why": "limiting reshapes this moment: listen, then add an audio_ride (gain_db) or an audio_accept to the decisions",
                    }
                ],
            }
        },
    )
    r = w.get(f"/runs/{RUN}")
    assert "Audio QC" in r.text and "residual -22.1 dB" in r.text and "5:52.1-5:52.4" in r.text
    assert "gain_db -3.4" in r.text and "audio_ride" in r.text
    assert "Earlier holds (1)" in r.text  # the timing hold, resolved by attempt 2
    assert r.text.index("Audio QC") < r.text.index("Earlier holds")


def test_permanent_failure_is_shown() -> None:
    w = World(render=False, qc=None)
    w.store.put(f"{P}/6-render/shimmer/attempt-1.orchestrator.json", {"attempt": 1})
    w.store.put(
        f"{P}/6-render/shimmer/attempt-1.failed-task-003.json",
        {"error": "IntegrityError: chunk 3 sha256 mismatch"},
    )
    r = w.get(f"/runs/{RUN}")
    assert (
        "permanent failure" in r.text and "chunk 3 sha256 mismatch" in r.text and "6-render/shimmer" in r.text
    )


def test_unknown_run_is_404() -> None:
    w = World()
    assert w.get("/runs/no-such-run").status_code == 404
    assert w.get("/runs/bad id!").status_code in (404, 405)


# ---- actions -------------------------------------------------------------------------------------------
def test_approve_records_one_create_only_document_and_publishes_nothing() -> None:
    w = World()
    r = w.post(
        f"/runs/{RUN}/review",
        {"action": "approve", "render_sha256": sha(RENDER), "confirm": "watched", "notes": "lovely"},
    )
    assert r.status_code == 303 and r.headers["location"] == f"/runs/{RUN}?done=approve"
    ((rid, doc),) = w.reviews().items()
    rec = ReviewDoc.model_validate(doc)
    assert rid == rec.review_id == f"{RUN}.20261230T120000000000Z.approve"
    assert (
        rec.action is ReviewAction.APPROVE and rec.reviewer == "owner@example.com" and rec.notes == "lovely"
    )
    assert (
        rec.render_sha256 == sha(RENDER)
        and rec.render_uri.endswith(f"{V}_edited.mp4")
        and rec.qc_result == "PASS"
    )
    assert rec.video_id == V and rec.run_id == RUN and rec.at == NOW
    assert not w.store.writes  # nothing written, copied or published in Cloud Storage
    assert (
        w.db.collection("videos").document(V).get().to_dict()["status"] == "awaiting_approval"
    )  # #42 decides

    # the same moment again: create-only, never overwritten
    again = w.post(
        f"/runs/{RUN}/review", {"action": "approve", "render_sha256": sha(RENDER), "confirm": "watched"}
    )
    assert again.status_code == 409 and len(w.reviews()) == 1

    # recorded but not yet judged by the approval node: no download, no second decision
    pending = w.get(f"/runs/{RUN}").text
    assert "approval node is checking it" in pending and "Download the approved edit" not in pending
    assert 'value="approve"' not in pending and 'value="reprocess"' not in pending
    assert w.get(f"/runs/{RUN}/download").status_code == 409

    # the approval node accepted it: download is offered (short-lived, attachment), no more decisions
    node_outcome(w, rid, "approved")
    page = w.get(f"/runs/{RUN}")
    assert (
        "Download the approved edit" in page.text
        and 'value="approve"' not in page.text
        and 'value="reject"' not in page.text
    )
    d = w.get(f"/runs/{RUN}/download")
    assert d.status_code == 303 and "dl=" in d.headers["location"]
    assert w.signer.calls[-1] == (rec.render_uri, 600, f"{V}_{sha(RENDER)[:8]}_approved.mp4")


def test_create_only_review_never_replaces_a_record() -> None:
    w = World()
    w.db.collection("reviews").document(f"{RUN}.20261230T120000000000Z.reprocess").set({"keep": "me"})
    r = w.post(
        f"/runs/{RUN}/review",
        {
            "action": "reprocess",
            "notes": "redo the B-roll",
            "reprocess_from": "4-decisions",
            "confirm_new_run": "yes",
        },
    )
    assert r.status_code == 409
    assert w.reviews()[f"{RUN}.20261230T120000000000Z.reprocess"] == {"keep": "me"}


def test_approve_needs_qc_pass_confirmation_and_the_render_shown() -> None:
    w = World()
    assert (
        w.post(f"/runs/{RUN}/review", {"action": "approve", "render_sha256": sha(RENDER)}).status_code == 400
    )  # not ticked
    assert (
        w.post(
            f"/runs/{RUN}/review", {"action": "approve", "render_sha256": "0" * 64, "confirm": "watched"}
        ).status_code
        == 409
    )
    assert not w.reviews()
    failed = World(qc="FAIL")
    r = failed.post(
        f"/runs/{RUN}/review", {"action": "approve", "render_sha256": sha(RENDER), "confirm": "watched"}
    )
    assert r.status_code == 409 and "did not pass" in r.text and not failed.reviews()
    assert 'value="approve"' not in failed.get(f"/runs/{RUN}").text
    none = World(qc=None)
    assert (
        none.post(
            f"/runs/{RUN}/review", {"action": "approve", "render_sha256": sha(RENDER), "confirm": "watched"}
        ).status_code
        == 409
    )
    norender = World(render=False, qc=None)
    assert (
        norender.post(
            f"/runs/{RUN}/review", {"action": "reject", "render_sha256": "", "notes": "x"}
        ).status_code
        == 409
    )


def test_reject_and_reprocess_need_notes_and_are_recorded() -> None:
    w = World(qc="FAIL")
    assert (
        w.post(
            f"/runs/{RUN}/review", {"action": "reject", "render_sha256": sha(RENDER), "notes": "  "}
        ).status_code
        == 400
    )
    assert w.post(f"/runs/{RUN}/review", {"action": "reprocess"}).status_code == 400
    assert not w.reviews()
    r = w.post(
        f"/runs/{RUN}/review",
        {"action": "reject", "render_sha256": sha(RENDER), "notes": "B-roll over the card reveal at 4:10"},
    )
    assert r.status_code == 303
    w2 = World(render=False, qc=None)
    assert w2.post(f"/runs/{RUN}/review", {"action": "reprocess", "notes": "timing fixed"}).status_code == 400
    assert w2.post(f"/runs/{RUN}/review", {"action": "reprocess", "notes": "timing fixed",
                                           "reprocess_from": "1-intake"}).status_code == 400  # fmt: skip
    assert w2.post(f"/runs/{RUN}/review", {"action": "reprocess", "notes": "timing fixed",
                                           "reprocess_from": "7-qc"}).status_code == 400  # fmt: skip
    assert not w2.reviews()
    r = w2.post(f"/runs/{RUN}/review", {"action": "reprocess", "notes": "timing fixed in words.json",
                                        "reprocess_from": "5-assets", "confirm_new_run": "yes"})  # fmt: skip
    assert r.status_code == 303
    rej = ReviewDoc.model_validate(next(iter(w.reviews().values())))
    rep = ReviewDoc.model_validate(next(iter(w2.reviews().values())))
    assert rej.action is ReviewAction.REJECT and rej.render_sha256 == sha(RENDER) and rej.qc_result == "FAIL"
    assert (
        rep.action is ReviewAction.REPROCESS
        and rep.render_sha256 is None
        and rep.notes == "timing fixed in words.json"
        and rep.reprocess_from == "5-assets"
        and rep.reprocess_confirmed is True
        and rep.reprocess_estimate_usd is not None
        and rep.reprocess_estimate_usd > 0
    )
    assert not w.store.writes and not w2.store.writes
    page = w.get(f"/runs/{RUN}?done=reject")
    assert (
        "Recorded: <strong>reject</strong>" in page.text
        and "B-roll over the card reveal at 4:10" in page.text
    )


def test_forms_from_another_site_are_refused() -> None:
    w = World()
    data = {"action": "reprocess", "notes": "x", "reprocess_from": "6-render", "confirm_new_run": "yes"}
    assert w.post(f"/runs/{RUN}/review", data, headers={"origin": "https://evil.example"}).status_code == 403
    assert (
        w.post(
            f"/runs/{RUN}/review",
            data,
            headers={"sec-fetch-site": "cross-site", "origin": "http://testserver"},
        ).status_code
        == 403
    )
    assert w.post(f"/runs/{RUN}/review", data, headers={}).status_code == 403  # no Origin, no Sec-Fetch-Site
    assert not w.reviews()
    assert w.post(f"/runs/{RUN}/review", data, headers={"sec-fetch-site": "same-origin"}).status_code == 303


def test_unknown_action_and_oversized_form() -> None:
    w = World()
    assert w.post(f"/runs/{RUN}/review", {"action": "publish"}).status_code == 400
    assert w.post(f"/runs/{RUN}/review", {"action": "delete"}).status_code == 400
    assert w.post(f"/runs/{RUN}/review", {"action": "reprocess", "notes": "x" * 20000}).status_code == 413
    assert not w.reviews()


def test_download_only_for_an_approved_render() -> None:
    w = World()
    assert w.get(f"/runs/{RUN}/download").status_code == 409
    # an approval of an EARLIER render does not unlock the current one
    w.db.collection("reviews").document("old").set(
        ReviewDoc(
            review_id=f"{RUN}.old.approve",
            video_id=V,
            run_id=RUN,
            action="approve",
            reviewer="owner@example.com",
            render_uri=f"{P}/6-render/attempt-0.0/old.mp4",
            render_sha256="c" * 64,
            qc_result="PASS",
            at=NOW,
        ).model_dump(mode="python")
    )
    assert w.get(f"/runs/{RUN}/download").status_code == 409
    assert all(c[2] is None for c in w.signer.calls)  # only inline previews were signed


def test_no_publish_or_delete_routes_exist() -> None:
    w = World()
    methods = {(m, r.path) for r in w.app.routes for m in getattr(r, "methods", set()) or set()}
    assert {m for m, _ in methods} <= {"GET", "HEAD", "POST"}
    # the two create-only Firestore records: a review, and a confirmed card-drawing version (Dec 31)
    assert {p for m, p in methods if m == "POST"} == {"/runs/{run_id}/review", "/runs/{run_id}/card-drawing"}
    assert not any(word in p for _, p in methods for word in ("publish", "delete", "upload", "deliver"))
    assert w.client.delete(f"/runs/{RUN}", headers={"x-goog-iap-jwt-assertion": w.token()}).status_code == 405
    from pathlib import Path

    import review_ui.app as app_module

    source = Path(app_module.__file__).read_text(encoding="utf-8")
    # read-only on every bucket: it signs GET URLs (work bucket, and the delivered copy in the output
    # bucket, M5-05) but never writes, copies or rewrites an object
    assert not any(word in source for word in ("write_bytes", ".copy(", "rewrite", "upload", "delete_blob"))


# ---- delivery (M5-05) ----------------------------------------------------------------------------------
OUTPUT = f"gs://{PROJECT}-shree-output"
DELIVERED = f"{OUTPUT}/{V}/completed/{V}_{RUN}_edited.mp4"


def node_outcome(w: World, review_id: str, outcome: str) -> None:
    """What the approval node records (review_actions/{review_id}, create-only)."""
    w.db.collection("review_actions").document(review_id).create({"review_id": review_id, "outcome": outcome})


def approve(w: World, outcome: str | None = "approved") -> str:
    r = w.post(
        f"/runs/{RUN}/review", {"action": "approve", "render_sha256": sha(RENDER), "confirm": "watched"}
    )
    assert r.status_code == 303
    (rid,) = [k for k, v in w.reviews().items() if v["action"] == "approve"]
    if outcome:
        node_outcome(w, rid, outcome)
    return rid


def test_a_refused_approve_unlocks_nothing_and_reprocess_stays_open() -> None:
    """GAP found by the e2e test (#168): only the approval node's 'approved' outcome counts."""
    w = World()
    approve(w, outcome="refused")
    page = w.get(f"/runs/{RUN}").text
    assert "Download the approved edit" not in page and "Approved by" not in page
    assert w.get(f"/runs/{RUN}/download").status_code == 409


def test_download_comes_from_the_output_bucket_once_delivered() -> None:
    """Owner decision Dec 30: once delivery exists, downloads are signed for the OUTPUT bucket copy."""
    w = World()
    approve(w)
    w.get(f"/runs/{RUN}/download")
    assert w.signer.calls[-1][0] == f"{P}/6-render/attempt-1.0/{V}_edited.mp4"  # approved, not delivered yet
    w.store.put(DELIVERED, RENDER)  # what delivery writes (create-only, SHA-256 verified)
    w.db.collection("videos").document(V).update(
        {
            "status": "delivered",
            "delivery": {"run_id": RUN, "uri": DELIVERED, "at": NOW, "sha256": sha(RENDER)},
        }
    )
    d = w.get(f"/runs/{RUN}/download")
    assert d.status_code == 303 and d.headers["location"].startswith(
        f"https://storage.googleapis.com/signed/{DELIVERED[5:]}"
    )
    assert w.signer.calls[-1] == (DELIVERED, 600, f"{V}_{sha(RENDER)[:8]}_approved.mp4")
    page = w.get(f"/runs/{RUN}")
    assert "Delivered on 2026-12-30 12:00 UTC" in page.text and "approved and delivered" in page.text
    assert "Delivered" in w.get("/").text
    assert not w.store.writes


def test_a_copy_of_another_size_is_not_offered_as_the_delivery() -> None:
    w = World()
    approve(w)
    w.store.put(DELIVERED, b"something else entirely")
    w.get(f"/runs/{RUN}/download")
    assert w.signer.calls[-1][0] != DELIVERED


def test_reprocess_offers_the_start_phases() -> None:
    page = World().get(f"/runs/{RUN}").text
    for value in ("2-analysis", "4-decisions", "5-assets", "6-render"):
        assert f'value="{value}"' in page
    assert 'value="1-intake"' not in page and 'value="7-qc"' not in page


# ---- owner decisions Dec 30 (16:13): reprocess of stopped runs, rejected runs closed --------------------
def set_state(w: World, state: str) -> None:
    w.db.collection("orchestrations").document(RUN).update({"state": state})


def test_a_rejected_run_is_closed_no_approve_offered_or_accepted() -> None:
    w = World()
    r = w.post(
        f"/runs/{RUN}/review", {"action": "reject", "render_sha256": sha(RENDER), "notes": "wrong card"}
    )
    assert r.status_code == 303
    page = w.get(f"/runs/{RUN}").text
    assert 'value="approve"' not in page and 'value="reject"' not in page and "closed" in page
    assert 'value="reprocess"' in page  # only a NEW run moves on
    late = w.post(
        f"/runs/{RUN}/review", {"action": "approve", "render_sha256": sha(RENDER), "confirm": "watched"}
    )
    assert late.status_code == 409 and "rejected" in late.text
    assert len(w.reviews()) == 1


@pytest.mark.parametrize("state", ["failed", "rejected", "awaiting_approval"])
def test_stopped_runs_can_be_reprocessed_with_confirmation_and_an_estimate(state: str) -> None:
    w = World(render=False, qc=None)
    set_state(w, state)
    page = w.get(f"/runs/{RUN}").text
    assert 'value="reprocess"' in page and "about $" in page and 'name="confirm_new_run"' in page
    data = {"action": "reprocess", "notes": "retimed the words", "reprocess_from": "4-decisions"}
    assert w.post(f"/runs/{RUN}/review", data).status_code == 400  # not confirmed
    assert w.post(f"/runs/{RUN}/review", {**data, "notes": " ", "confirm_new_run": "yes"}).status_code == 400
    assert not w.reviews()
    assert w.post(f"/runs/{RUN}/review", {**data, "confirm_new_run": "yes"}).status_code == 303
    (doc,) = w.reviews().values()
    assert doc["reprocess_confirmed"] is True and doc["reprocess_estimate_usd"] > 0


def test_a_running_run_offers_no_reprocess() -> None:
    w = World(render=False, qc=None)
    set_state(w, "running")
    assert 'value="reprocess"' not in w.get(f"/runs/{RUN}").text
    data = {"action": "reprocess", "notes": "x", "reprocess_from": "6-render", "confirm_new_run": "yes"}
    assert w.post(f"/runs/{RUN}/review", data).status_code == 409


def test_a_reprocess_over_the_cap_is_refused_before_it_is_recorded() -> None:
    w = World()
    w.app = create_app(Settings(project=PROJECT, iap_audience=AUD, max_cost_usd=1.0), db=w.db, storage=w.store,
                       signer=w.signer, verifier=IapVerifier(AUD, certs=lambda: {"k1": w.key[1]}), now=lambda: NOW)  # fmt: skip
    w.client = TestClient(w.app)
    assert "Per-run cap: $1.00" in w.get(f"/runs/{RUN}").text
    data = {"action": "reprocess", "notes": "x", "reprocess_from": "6-render", "confirm_new_run": "yes"}
    r = w.post(f"/runs/{RUN}/review", data)
    assert r.status_code == 409 and "over budget" in r.text and "per-run cap of $1.00" in r.text
    assert not w.reviews()


def test_settings_read_the_cap() -> None:
    s = Settings.from_env({"SHREE_PROJECT": "p", "SHREE_IAP_AUDIENCE": AUD, "SHREE_MAX_COST_USD": "5"})
    assert s.max_cost_usd == 5.0
    assert Settings.from_env({"SHREE_PROJECT": "p", "SHREE_IAP_AUDIENCE": AUD}).max_cost_usd is None


def test_run_path_only_builds_same_site_paths_from_well_formed_ids() -> None:
    from review_ui.runs import run_path

    assert run_path("abc123-rp-01.x") == "/runs/abc123-rp-01.x"
    for bad in (
        "abcdef\n",
        "//evil.example",
        "/\\evil.example",
        "https://evil.example/x",
        "ab",
        "a b c d e f",
    ):
        with pytest.raises(ValueError):
            run_path(bad)


# ---- card drawing (manual review; owner decision Dec 31, 2026) ------------------------------------------
READING = (15.833, 853.033)
SUGGESTED = {"node": "retakes", "run": RUN, "card_drawing": [
    {"start": 100.0, "end": 104.5, "reason": "card pulled"},
    {"start": 200.0, "end": 230.0, "reason": "spread laid out"},
    {"start": 400.0, "end": 401.5, "reason": "clarifier"}]}  # fmt: skip


def card_world(*, state: str = "waiting", decisions: bytes | None = None, suggestions: bool = True,
               reviewers: frozenset[str] = frozenset(), max_cost_usd: float | None = None) -> World:  # fmt: skip
    from shree_contracts import Sections
    from shree_contracts.analysis import FrameSection, SectionKind

    w = World(render=False, qc=None, reviewers=reviewers)
    edges = [0, 264, 340, 475, 25591, 25652]
    secs = Sections(videoId=V, sourceSha256="b" * 64, fps=30, total_frames=edges[-1], sections=[
        FrameSection(kind=k, start_frame=a, end_frame=b) for k, a, b in zip(SectionKind, edges[:-1], edges[1:], strict=True)])  # fmt: skip
    manifest(
        "1-intake", [("sections.json", secs.model_dump_json().encode()), ("proxy.mp4", b"proxy")], w.store
    )
    del w.store.objects[f"{P}/4-decisions/manifest.json"]
    if decisions is not None:
        manifest("4-decisions", [("decisions.json", decisions)], w.store)
    if suggestions:
        w.store.put(f"{P}/4-decisions/shadow/retakes.json", SUGGESTED)
    w.db.collection("orchestrations").document(RUN).set({"state": state}, merge=True)
    ticks = iter(NOW.replace(minute=m) for m in range(1, 60))
    w.app = create_app(Settings(project=PROJECT, iap_audience=AUD, reviewers=reviewers, max_cost_usd=max_cost_usd),
                       db=w.db, storage=w.store,
                       signer=w.signer, verifier=IapVerifier(AUD, certs=lambda: {"k1": w.key[1]}),
                       now=lambda: next(ticks))  # fmt: skip
    w.client = TestClient(w.app)
    return w


def card_form(rows: list[tuple[str, str, str]], *, base: str, latest: str = "", notes: str = "checked on the proxy",
              confirm: bool = True, remove: tuple[int, ...] = (), none: bool = False,
              new_run: bool = False) -> dict[str, str]:  # fmt: skip
    data = {"base": base, "latest": latest, "notes": notes}
    if confirm:
        data["confirm"] = "checked"
    if none:
        data["no_card_drawing"] = "confirmed"
    if new_run:
        data["confirm_new_run"] = "yes"
    for i, (a, b, why) in enumerate(rows):
        data |= {f"start_{i}": a, f"end_{i}": b, f"reason_{i}": why}
        if i in remove:
            data[f"remove_{i}"] = "yes"
    return data


def card_records(w: World) -> list[dict[str, Any]]:
    return sorted(w.db.collection("card_drawing_reviews").store.values(), key=lambda r: r["at"])


def suggestions_sha(w: World) -> str:
    return sha(w.store.objects[f"{P}/4-decisions/shadow/retakes.json"])


def test_card_drawing_page_starts_from_the_suggestions() -> None:
    w = card_world()
    r = w.get(f"/runs/{RUN}/card-drawing")
    assert r.status_code == 200
    for t in ("100.000", "104.500", "spread laid out", "the model's suggestions", "15.83\u2013853.03 s",
              "I checked these spans against the video", f'value="suggestions:{suggestions_sha(w)}"'):  # fmt: skip
        assert t in r.text, t
    assert "no B-roll and no info cards" in r.text
    # a signed, short-lived proxy preview with per-span links; nothing written to Cloud Storage
    assert w.signer.calls and w.signer.calls[-1][0] == f"{P}/1-intake/attempt-1.0/proxy.mp4"
    assert "proxy.mp4?ttl=3600#t=100.000,104.500" in r.text
    assert not w.store.writes
    assert f'href="/runs/{RUN}/card-drawing"' in w.get(f"/runs/{RUN}").text  # linked from the run page


def test_add_remove_and_correct_save_new_versions_with_history() -> None:
    w = card_world()
    base = f"suggestions:{suggestions_sha(w)}"
    rows = [("100", "105.2", "card pulled (end corrected)"), ("200", "230", "spread"), ("400", "401.5", "clarifier"),
            ("5:00", "5:06.5", "added: obstacle card")]  # fmt: skip
    r = w.post(f"/runs/{RUN}/card-drawing", card_form(rows, base=base, remove=(2,)))
    assert r.status_code == 303 and r.headers["location"] == f"/runs/{RUN}/card-drawing?done=saved"
    (first,) = card_records(w)
    doc = CardDrawingReview.model_validate(first)
    assert [(s.start, s.end) for s in doc.spans] == [(100.0, 105.2), (200.0, 230.0), (300.0, 306.5)]
    assert doc.source.value == "suggestions" and doc.suggestions_sha256 == suggestions_sha(w)
    assert doc.reviewer == "owner@example.com" and doc.confirmed and doc.video_id == V
    assert (doc.reading_start, doc.reading_end) == READING and doc.source_sha256 == "b" * 64
    # the page now starts from that version; a second save (one span removed) is a NEW record
    page = w.get(f"/runs/{RUN}/card-drawing?done=saved").text
    assert "Saved a new confirmed version" in page and "105.200" in page and "current" in page
    rows2 = [("100", "105.2", "card pulled"), ("200", "230", "spread"), ("300", "306.5", "obstacle")]
    r = w.post(f"/runs/{RUN}/card-drawing",
               card_form(rows2, base=f"review:{doc.review_id}", latest=doc.review_id, remove=(1,)))  # fmt: skip
    assert r.status_code == 303
    first_again, second = card_records(w)
    assert first_again == first  # never changed
    v2 = CardDrawingReview.model_validate(second)
    assert [(s.start, s.end) for s in v2.spans] == [(100.0, 105.2), (300.0, 306.5)]
    assert v2.based_on_review == doc.review_id and v2.source.value == "manual"
    history = w.get(f"/runs/{RUN}/card-drawing").text
    assert history.count("span(s)</strong> by owner@example.com") == 2
    # a form loaded before the second save is refused (a newer version exists)
    r = w.post(
        f"/runs/{RUN}/card-drawing", card_form(rows2, base=f"review:{doc.review_id}", latest=doc.review_id)
    )
    assert r.status_code == 409 and "newer card-drawing version" in r.text
    assert len(card_records(w)) == 2 and not w.store.writes


@pytest.mark.parametrize(
    ("rows", "extra", "why"),
    [
        ([("5", "9", "before the reading")], {}, "outside the reading"),
        ([("850", "858", "end card")], {}, "outside the reading"),
        ([("100", "100.4", "too short")], {}, "allowed 1-240"),
        ([("100", "400", "too long")], {}, "allowed 1-240"),
        ([("100", "90", "backwards")], {}, "end must be after the start"),
        ([("100", "110", "a"), ("105", "120", "b")], {}, "overlap"),
        ([("abc", "110", "a")], {}, "times in seconds"),
        ([("100", "", "a")], {}, "times in seconds"),
        ([("100", "110", "a")], {"notes": " "}, "Write a note"),
        ([("100", "110", "a")], {"confirm": False}, "I checked these spans"),
    ],
)
def test_card_drawing_validation_refuses_and_records_nothing(rows: list[tuple[str, str, str]],
                                                             extra: dict[str, Any], why: str) -> None:  # fmt: skip
    w = card_world()
    r = w.post(
        f"/runs/{RUN}/card-drawing", card_form(rows, base=f"suggestions:{suggestions_sha(w)}", **extra)
    )
    assert r.status_code == 400 and "Not saved" in r.text and why in r.text.replace("&#39;", "'")
    assert not card_records(w)


def test_card_drawing_is_for_reviewers_only_and_same_site() -> None:
    w = card_world(reviewers=frozenset({"owner@example.com"}))
    form = card_form([("100", "110", "a")], base=f"suggestions:{suggestions_sha(w)}")
    assert w.get(f"/runs/{RUN}/card-drawing", email="someone@example.com").status_code == 403
    assert w.post(f"/runs/{RUN}/card-drawing", form, email="someone@example.com").status_code == 403
    r = w.client.post(f"/runs/{RUN}/card-drawing", data=form, headers=ORIGIN)  # no IAP assertion
    assert r.status_code == 401
    for headers in ({"origin": "https://evil.example"}, {"sec-fetch-site": "cross-site"}, {}):
        assert w.post(f"/runs/{RUN}/card-drawing", form, headers=headers).status_code == 403
    assert w.get("/runs/nope/card-drawing").status_code == 404
    assert not card_records(w)
    assert w.post(f"/runs/{RUN}/card-drawing", form).status_code == 303 and len(card_records(w)) == 1
    # there is no delete path of any kind
    for method in ("delete", "put", "patch"):
        r = getattr(w.client, method)(f"/runs/{RUN}/card-drawing",
                                      headers={"x-goog-iap-jwt-assertion": w.token(), **ORIGIN})  # fmt: skip
        assert r.status_code == 405


def test_zero_spans_need_the_no_card_drawing_confirmation() -> None:
    """Owner decision Dec 31, 2026 (19:54): an empty version needs 'There is no card drawing in this
    recording' (a separate tick) on top of 'I checked'; the record says so; never together with spans."""
    w = card_world(suggestions=False)
    assert "There is no card drawing in this recording" in w.get(f"/runs/{RUN}/card-drawing").text
    r = w.post(f"/runs/{RUN}/card-drawing", card_form([], base="empty"))
    assert r.status_code == 400 and "There is no card drawing in this recording" in r.text.replace(
        "&#39;", "'"
    )
    # every row removed is zero spans too
    r = w.post(f"/runs/{RUN}/card-drawing", card_form([("100", "110", "a")], base="empty", remove=(0,)))
    assert r.status_code == 400 and not card_records(w)
    r = w.post(f"/runs/{RUN}/card-drawing", card_form([("100", "110", "a")], base="empty", none=True))
    assert r.status_code == 400 and "spans are listed" in r.text and not card_records(w)
    assert w.post(f"/runs/{RUN}/card-drawing", card_form([], base="empty", none=True)).status_code == 303
    (rec,) = card_records(w)
    doc = CardDrawingReview.model_validate(rec)
    assert (
        doc.spans == [] and doc.no_card_drawing_confirmed and doc.schemaVersion == 2 and doc.confirms_timing
    )


def committed_decisions(status: str | None = None) -> bytes:
    from shree_contracts import EditDecisions

    extra = {"card_drawing_status": status} if status else {}
    return EditDecisions.model_validate({"videoId": V, "sourceSha256": "b" * 64,
                                         "card_drawing": [{"start": 120.0, "end": 130.0}], **extra}
                                        ).model_dump_json().encode()  # fmt: skip


def test_after_the_decisions_are_committed_only_save_and_reprocess() -> None:
    """Owner decision Dec 31, 2026 (19:54): once the run's decisions are committed (rendered, awaiting
    approval), a new card-drawing version never changes them: it is saved together with a reprocess from
    "Editing decisions" (confirmation, estimate, budget), in one form."""
    from shree_contracts import Phase

    committed = committed_decisions()
    form = card_form([("100", "110", "a")], base="decisions")
    # still running: no form at all
    w = card_world(state="running", decisions=committed, suggestions=False)
    page = w.get(f"/runs/{RUN}/card-drawing").text
    assert "still going" in page and "<form" not in page.split("Spans to confirm")[1].split("</section>")[0]
    assert w.post(f"/runs/{RUN}/card-drawing", form).status_code == 409 and not card_records(w)
    # awaiting approval: "Save and reprocess from decisions", with the estimate
    w = card_world(state="awaiting_approval", decisions=committed, suggestions=False, max_cost_usd=5.0)
    page = w.get(f"/runs/{RUN}/card-drawing").text
    assert "120.000" in page and "Save and reprocess from decisions" in page and "Estimated cost" in page
    assert "Save a new confirmed version" not in page
    r = w.post(f"/runs/{RUN}/card-drawing", form)  # the new run not confirmed: nothing recorded
    assert r.status_code == 400 and "Start a NEW run" in r.text and not card_records(w)
    same = card_form([("120", "130", "a")], base="decisions", new_run=True)
    r = w.post(f"/runs/{RUN}/card-drawing", same)
    assert r.status_code == 400 and "nothing to reprocess" in r.text and not card_records(w)
    before = dict(w.store.objects)
    r = w.post(f"/runs/{RUN}/card-drawing", card_form([("100", "110", "a")], base="decisions", new_run=True))
    assert r.status_code == 303 and r.headers["location"] == f"/runs/{RUN}?done=reprocess"
    (rec,) = card_records(w)
    (req,) = [ReviewDoc.model_validate(d) for d in w.db.collection("reviews").store.values()]
    assert req.action is ReviewAction.REPROCESS and req.reprocess_from is Phase.DECISIONS
    assert req.card_drawing_review == rec["review_id"] and req.reprocess_confirmed is True
    assert req.reprocess_estimate_usd is not None and req.reviewer == "owner@example.com"
    assert "card drawing changed (1 span(s)" in (req.notes or "")
    assert w.store.objects == before and not w.store.writes  # the committed decisions: untouched
    # unverified committed spans may be confirmed as they are (that changes the edit: overlays on)
    w = card_world(state="awaiting_approval", decisions=committed_decisions("unverified"), suggestions=False)
    assert w.post(f"/runs/{RUN}/card-drawing", card_form([("120", "130", "a")], base="decisions",
                                                          new_run=True)).status_code == 303  # fmt: skip
    # over the per-run cap: refused, nothing recorded
    w = card_world(state="awaiting_approval", decisions=committed, suggestions=False, max_cost_usd=0.01)
    r = w.post(f"/runs/{RUN}/card-drawing", card_form([("100", "110", "a")], base="decisions", new_run=True))
    assert r.status_code == 400 and "Over budget" in r.text and not card_records(w)
    # a rejected run may move on the same way; closed runs may not
    w = card_world(state="rejected", decisions=committed, suggestions=False)
    assert w.post(f"/runs/{RUN}/card-drawing", card_form([("100", "110", "a")], base="decisions",
                                                          new_run=True)).status_code == 303  # fmt: skip
    for state in ("retired", "delivered", "reprocessed"):
        w = card_world(state=state, decisions=committed)
        assert w.post(f"/runs/{RUN}/card-drawing",
                      card_form([("100", "110", "a")], base="empty", new_run=True)).status_code == 409  # fmt: skip
        assert not card_records(w)
