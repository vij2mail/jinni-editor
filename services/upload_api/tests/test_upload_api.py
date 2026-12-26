# ruff: noqa: E501
"""upload-api: create-only resumable sessions, verify + probe before the manifest, status that shows
permanent failures, IAP + allow-list + same-origin on every call."""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from jinni_uploader.transport import DONE, Obj, ObjectExistsError, SessionGoneError
from shree_contracts import Manifest
from shree_contracts.manifest import StreamInfo
from shree_orchestrator.fakes import Client
from upload_api.app import create_app
from upload_api.auth import IAP_ISSUER, AuthError, IapAuth
from upload_api.core import STUCK_AFTER, UploadError, Uploads

RAW = "gs://jinni-editor-dev-shree-raw"
ORIGIN = "https://upload-api-xyz-uc.a.run.app"
INFO = StreamInfo(duration=900.0, width=1920, height=1080, audio=True, videoIndex=0, audioIndex=1, transfer="bt709",
                  primaries="bt709", space="bt709", range="tv", pixelFormat="yuv420p")  # fmt: skip
DATA = bytes(range(256)) * 400
SHA = hashlib.sha256(DATA).hexdigest()
VID = SHA[:32]
T0 = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)


class FakeGcs:
    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, datetime]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.writes: list[str] = []
        self.clock = T0

    def stat(self, uri: str) -> Obj | None:
        o = self.objects.get(uri)
        return (
            None
            if o is None
            else Obj(len(o[0]), base64.b64encode(hashlib.md5(o[0]).digest()).decode(), "17", o[1])
        )

    def read(self, uri: str) -> bytes:
        return self.objects[uri][0]

    def start(self, uri: str, size: int, content_type: str, origin: str | None = None) -> str:
        self.made = getattr(self, "made", 0) + 1
        url = f"https://storage.googleapis.com/upload/{self.made}"
        self.sessions[url] = {"uri": uri, "size": size, "held": 0, "origin": origin, "type": content_type}
        return url

    def offset(self, session: str, size: int) -> int:
        if session not in self.sessions:
            raise SessionGoneError(session)
        s = self.sessions[session]
        return DONE if s["uri"] in self.objects else s["held"]

    def create(self, uri: str, data: bytes, content_type: str) -> None:
        if uri in self.objects:
            raise ObjectExistsError(uri)
        self.objects[uri] = (data, self.clock)
        self.writes.append(uri)

    # what the phone does with the session URL
    def browser_sends(self, session: str, data: bytes, upto: int | None = None) -> None:
        s = self.sessions[session]
        s["held"] = len(data) if upto is None else upto
        if s["held"] == s["size"]:
            self.create(s["uri"], data, s["type"])


def make(gcs: FakeGcs | None = None, probe: Any = None, **kw: Any) -> tuple[Uploads, FakeGcs, Client]:
    gcs = gcs or FakeGcs()
    db = Client()
    u = Uploads(
        transport=gcs, db=db, raw_bucket=RAW, probe=probe or (lambda uri: INFO), now=lambda: gcs.clock, **kw
    )
    return u, gcs, db


def test_upload_from_begin_to_manifest() -> None:
    u, gcs, db = make()
    s = u.begin("seema@example.com", "VID_2026 12 26.mp4", len(DATA), SHA, ORIGIN)
    assert s["status"] == "upload" and s["offset"] == 0 and s["video_id"] == VID
    sess = gcs.sessions[s["session_url"]]
    assert sess["uri"] == f"{RAW}/{VID}/VID_2026_12_26.mp4" and sess["origin"] == ORIGIN  # bound to this page
    gcs.browser_sends(s["session_url"], DATA)
    assert u.offset(SHA) == {"offset": len(DATA), "done": True}
    assert u.complete("seema@example.com", SHA) == {"status": "uploaded", "video_id": VID}
    assert gcs.writes == [sess["uri"], f"{RAW}/{VID}/manifest.json"]  # manifest LAST
    m = Manifest.model_validate_json(gcs.read(f"{RAW}/{VID}/manifest.json"))
    assert (m.videoId, m.sourceFile, m.sourceBytes, m.sourceSha256, m.source) == (
        VID,
        "VID_2026_12_26.mp4",
        len(DATA),
        SHA,
        INFO,
    )
    assert db.collection("upload_sessions").document(SHA).get().to_dict()["state"] == "uploaded"


def test_an_interrupted_upload_continues_in_the_same_session() -> None:
    u, gcs, _ = make()
    s = u.begin("seema@example.com", "a.mp4", len(DATA), SHA, ORIGIN)
    gcs.browser_sends(s["session_url"], DATA, upto=262144)  # network dropped after 256 KiB
    again = u.begin("seema@example.com", "a.mp4", len(DATA), SHA, ORIGIN)  # page reopened, same file chosen
    assert again["session_url"] == s["session_url"] and again["offset"] == 262144
    assert u.offset(SHA) == {"offset": 262144, "done": False}
    assert len(gcs.sessions) == 1


def test_an_expired_session_is_replaced() -> None:
    u, gcs, _ = make()
    s = u.begin("seema@example.com", "a.mp4", len(DATA), SHA, ORIGIN)
    gcs.sessions.clear()  # a week later
    assert u.offset(SHA) == {"offset": 0, "gone": True}
    again = u.begin("seema@example.com", "a.mp4", len(DATA), SHA, ORIGIN)
    assert again["status"] == "upload" and again["session_url"] != s["session_url"] and again["offset"] == 0


def test_the_same_file_again_is_never_uploaded_or_processed_twice() -> None:
    u, gcs, _ = make()
    s = u.begin("seema@example.com", "a.mp4", len(DATA), SHA, ORIGIN)
    gcs.browser_sends(s["session_url"], DATA)
    u.complete("seema@example.com", SHA)
    writes = list(gcs.writes)
    assert u.begin("seema@example.com", "renamed.mov", len(DATA), SHA, ORIGIN) == {
        "status": "already_uploaded",
        "video_id": VID,
    }
    assert u.complete("seema@example.com", SHA)["status"] == "already_uploaded"
    assert gcs.writes == writes and len(gcs.sessions) == 1


def test_never_overwrites_an_object() -> None:
    u, gcs, _ = make()
    gcs.objects[f"{RAW}/{VID}/a.mp4"] = (b"short", T0)
    with pytest.raises(UploadError, match="never replaced"):
        u.begin("seema@example.com", "a.mp4", len(DATA), SHA, ORIGIN)
    assert gcs.read(f"{RAW}/{VID}/a.mp4") == b"short" and not gcs.sessions


def test_an_object_stored_before_is_completed_without_sending_again() -> None:
    u, gcs, _ = make()
    gcs.objects[f"{RAW}/{VID}/a.mp4"] = (DATA, T0)  # uploaded, then the phone died before complete
    assert u.begin("seema@example.com", "a.mp4", len(DATA), SHA, ORIGIN) == {
        "status": "stored",
        "video_id": VID,
        "offset": len(DATA),
    }
    assert u.offset(SHA) == {"offset": len(DATA), "done": True}
    assert u.complete("seema@example.com", SHA)["status"] == "uploaded" and not gcs.sessions


@pytest.mark.parametrize(
    ("sha", "size", "msg"), [("xyz", 10, "64 hex"), (SHA, 0, "size"), (SHA, 10**12, "size")]
)
def test_bad_requests(sha: str, size: int, msg: str) -> None:
    u, _, _ = make()
    with pytest.raises(UploadError, match=msg) as e:
        u.begin("seema@example.com", "a.mp4", size, sha, ORIGIN)
    assert e.value.code == 400


def test_complete_checks_before_the_manifest() -> None:
    u, gcs, _ = make()
    s = u.begin("seema@example.com", "a.mp4", len(DATA), SHA, ORIGIN)
    with pytest.raises(UploadError, match="not fully uploaded"):
        u.complete("seema@example.com", SHA)
    gcs.objects[gcs.sessions[s["session_url"]]["uri"]] = (DATA[:-1], T0)  # wrong size somehow
    with pytest.raises(UploadError, match="nothing was started") as e:
        u.complete("seema@example.com", SHA)
    assert e.value.code == 422 and f"{RAW}/{VID}/manifest.json" not in gcs.objects
    with pytest.raises(UploadError, match="begin it first"):
        u.complete("seema@example.com", "0" * 64)


def test_hdr_is_refused_before_anything_starts() -> None:
    def probe(uri: str) -> StreamInfo:
        raise ValueError("a.mov is HDR (arib-std-b67); record or export it as SDR (HDR video off)")

    u, gcs, db = make(probe=probe)
    s = u.begin("seema@example.com", "a.mov", len(DATA), SHA, ORIGIN)
    gcs.browser_sends(s["session_url"], DATA)
    with pytest.raises(UploadError, match="HDR") as e:
        u.complete("seema@example.com", SHA)
    assert e.value.code == 422 and f"{RAW}/{VID}/manifest.json" not in gcs.objects
    assert db.collection("upload_sessions").document(SHA).get().to_dict()["state"] == "refused"


def uploaded(u: Uploads, gcs: FakeGcs) -> None:
    s = u.begin("seema@example.com", "a.mp4", len(DATA), SHA, ORIGIN)
    gcs.browser_sends(s["session_url"], DATA)
    u.complete("seema@example.com", SHA)


def test_status_shows_what_happened_next() -> None:
    kicked: list[tuple[str, str]] = []
    u, gcs, db = make(kick=lambda b, n: kicked.append((b, n)))
    assert u.status([VID, "nope"]) == [
        {"video_id": VID, "state": "not_uploaded"},
        {"video_id": "nope", "state": "unknown"},
    ]
    uploaded(u, gcs)
    assert u.status([VID])[0]["state"] == "waiting_for_intake"
    gcs.clock = T0 + STUCK_AFTER + timedelta(minutes=1)  # the event is late or lost
    assert u.status([VID])[0]["state"] == "delayed"
    u.start(VID)  # handed to intake-api directly
    u.start(VID)  # twice is harmless: intake-api's uploads/{sha256} claim lets one run start
    assert kicked == [("jinni-editor-dev-shree-raw", f"{VID}/manifest.json")] * 2

    db.collection("upload_events").document(f"{VID}-17").set(
        {"state": "rejected", "detail": "SHA-256 differs", "run_id": None}
    )
    assert u.status([VID])[0] | {} == {
        "video_id": VID,
        "state": "intake_rejected",
        "detail": "SHA-256 differs",
        "run_id": None,
    }

    # a permanent media failure recorded on videos/{id} by the orchestrator (visible without job events, #122)
    db.collection("videos").document(VID).set({"status": "failed", "step": "intake", "current_run": "auto-x",
                                                "status_detail": "THANK YOU end card not found"})  # fmt: skip
    assert u.status([VID])[0] == {"video_id": VID, "state": "failed", "step": "intake",
                                  "detail": "THANK YOU end card not found", "run_id": "auto-x"}  # fmt: skip


def test_start_needs_a_manifest_and_a_configured_intake() -> None:
    u, gcs, _ = make()
    with pytest.raises(UploadError, match="no manifest"):
        u.start(VID)
    uploaded(u, gcs)
    with pytest.raises(UploadError, match="not configured") as e:
        u.start(VID)
    assert e.value.code == 503
    with pytest.raises(UploadError, match="not a video id"):
        u.start("../x")


# --- auth ----------------------------------------------------------------------------------------
AUD = "/projects/123/locations/us-central1/services/upload-api"


def fake_verify(token: str, audience: str) -> dict[str, Any]:
    if audience != AUD or not token.startswith("ok:"):
        raise ValueError("bad token")
    _, email, iss = token.split(":", 2)
    return {"email": email, "iss": iss}


def auth() -> IapAuth:
    return IapAuth(AUD, frozenset({"seema@example.com"}), verify=fake_verify)


def test_iap_assertion_and_allow_list() -> None:
    a = auth()
    assert a.user(f"ok:Seema@Example.com:{IAP_ISSUER}") == "seema@example.com"
    for token, code in [
        (None, 401),
        ("forged", 401),
        ("ok:seema@example.com:https://evil", 401),
        (f"ok:other@example.com:{IAP_ISSUER}", 403),
    ]:
        with pytest.raises(AuthError) as e:
            a.user(token)
        assert e.value.code == code
    assert IapAuth.from_env(AUD, " Seema@example.com , vijay@example.com ").allowed == {
        "seema@example.com",
        "vijay@example.com",
    }
    with pytest.raises(RuntimeError):
        IapAuth.from_env(None, "x@example.com")


def client() -> tuple[TestClient, FakeGcs]:
    u, gcs, _ = make()
    return TestClient(create_app(uploads=u, auth=auth(), origin=ORIGIN)), gcs


GOOD = {"x-goog-iap-jwt-assertion": f"ok:seema@example.com:{IAP_ISSUER}", "origin": ORIGIN}


def test_api_flow_through_http() -> None:
    c, gcs = client()
    assert c.get("/healthz").json() == {"status": "ok"}
    assert c.get("/api/me", headers=GOOD).json() == {"email": "seema@example.com"}
    r = c.post("/api/uploads", json={"name": "a.mp4", "size": len(DATA), "sha256": SHA}, headers=GOOD).json()
    gcs.browser_sends(r["session_url"], DATA)
    assert c.get(f"/api/uploads/{SHA}/offset", headers=GOOD).json()["done"] is True
    assert c.post(f"/api/uploads/{SHA}/complete", headers=GOOD).json() == {
        "status": "uploaded",
        "video_id": VID,
    }
    assert c.get(f"/api/status?ids={VID}", headers=GOOD).json()[0]["state"] == "waiting_for_intake"
    assert c.post(f"/api/videos/{VID}/start", headers=GOOD).status_code == 503  # no intake configured here
    page = c.get("/", headers=GOOD)
    assert page.status_code == 200 and "Upload recordings" in page.text
    assert c.get("/static/sha256.js", headers=GOOD).status_code == 200
    assert c.get("/static/../app.py", headers=GOOD).status_code == 404


def test_same_origin_from_the_host_when_no_origin_is_configured() -> None:
    u, _, _ = make()
    c = TestClient(
        create_app(uploads=u, auth=auth(), origin=""),
        base_url="https://upload-api-440028121651.us-central1.run.app",
    )
    body = {"name": "a.mp4", "size": len(DATA), "sha256": SHA}
    ok = GOOD | {"origin": "https://upload-api-440028121651.us-central1.run.app"}
    assert c.post("/api/uploads", json=body, headers=ok).json()["status"] == "upload"
    assert (
        c.post("/api/uploads", json=body, headers=GOOD | {"origin": "https://evil.example"}).status_code
        == 403
    )


def test_api_refuses_strangers_and_other_sites() -> None:
    c, gcs = client()
    body = {"name": "a.mp4", "size": len(DATA), "sha256": SHA}
    assert c.get("/").status_code == 401  # no IAP assertion
    assert c.get("/static/app.js").status_code == 401
    assert (
        c.get("/api/me", headers={"x-goog-iap-jwt-assertion": f"ok:x@example.com:{IAP_ISSUER}"}).status_code
        == 403
    )
    assert (
        c.post(
            "/api/uploads", json=body, headers={"x-goog-iap-jwt-assertion": GOOD["x-goog-iap-jwt-assertion"]}
        ).status_code
        == 403
    )
    assert (
        c.post("/api/uploads", json=body, headers=GOOD | {"origin": "https://evil.example"}).status_code
        == 403
    )
    assert not gcs.sessions
    r = c.post("/api/uploads", json=body | {"sha256": "z" * 64}, headers=GOOD)
    assert r.status_code == 400 and "64 hex" in r.json()["detail"]


# --- the page's SHA-256 -----------------------------------------------------------------------------
@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_browser_sha256_matches_hashlib(tmp_path: Path) -> None:
    js = Path(__file__).parents[1] / "upload_api" / "static" / "sha256.js"
    sizes = [0, 1, 55, 56, 63, 64, 65, 119, 120, 1000, 300_007]
    script = tmp_path / "t.js"
    script.write_text(f"""
const {{Sha256}} = require({json.dumps(str(js))});
const out = {{}};
for (const n of {json.dumps(sizes)}) {{
  const d = new Uint8Array(n); for (let i = 0; i < n; i++) d[i] = (i * 31 + 7) & 255;
  const s = new Sha256(); const steps = [1, 63, 64, 65, 7, 1000]; let o = 0, k = 0;
  while (o < n) {{ const t = Math.min(steps[k++ % steps.length], n - o); s.update(d.subarray(o, o + t)); o += t; }}
  out[n] = s.digest();
}}
console.log(JSON.stringify(out));
""")
    got = json.loads(subprocess.run(["node", str(script)], capture_output=True, text=True, check=True).stdout)
    for n in sizes:
        assert got[str(n)] == hashlib.sha256(bytes((i * 31 + 7) & 255 for i in range(n))).hexdigest(), n


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_page_script_parses() -> None:
    js = Path(__file__).parents[1] / "upload_api" / "static" / "app.js"
    subprocess.run(["node", "--check", str(js)], check=True)
