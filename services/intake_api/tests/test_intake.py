# ruff: noqa: E501
"""intake-api: one cloud run per recording; duplicates, conflicts and bad uploads never start anything."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import intake_api
import pytest
from fastapi.testclient import TestClient
from intake_api.app import create_app
from intake_api.intake import Intake, run_id_for
from shree_jobs.runtime import LocalStorage
from shree_orchestrator.fakes import Client

RAW = "jinni-editor-dev-shree-raw"
V1, V2 = "a" * 32, "b" * 32
STREAM = {"duration": 900.0, "width": 1920, "height": 1080, "audio": True, "videoIndex": 0, "audioIndex": 1,
          "transfer": "bt709", "primaries": "bt709", "space": "bt709", "range": "tv", "pixelFormat": "yuv420p"}  # fmt: skip


class GenStore(LocalStorage):
    """LocalStorage + the object generation Cloud Storage reports (changes whenever an object is rewritten)."""

    def stat(self, uri: str) -> Any:
        from types import SimpleNamespace

        info = super().stat(uri)
        return (
            None
            if info is None
            else SimpleNamespace(
                uri=info.uri, bytes=info.bytes, generation=str(self.path(uri).stat().st_mtime_ns)
            )
        )


class World:
    def __init__(self, tmp: Path) -> None:
        self.root = tmp
        self.store = GenStore(tmp)
        self.db = Client()
        self.started: list[tuple[str, str]] = []
        self.hashed: list[str] = []
        self.intake = Intake(self.store, self.db, self.sha256, lambda v, r: self.started.append((v, r)), RAW)

    def sha256(self, uri: str) -> str:
        self.hashed.append(uri)
        return hashlib.sha256((self.root / uri[len("gs://") :]).read_bytes()).hexdigest()

    def upload(self, video: str, data: bytes, *, sha: str | None = None, size: int | None = None,
               name: str = "Leo.mov", manifest: dict[str, Any] | None = None) -> str:  # fmt: skip
        self.store.write_bytes(f"gs://{RAW}/{video}/{name}", data)
        m = manifest or {"videoId": video, "sourceFile": name, "sourceBytes": size or len(data),
                         "sourceSha256": sha or hashlib.sha256(data).hexdigest(), "source": STREAM}  # fmt: skip
        uri = f"gs://{RAW}/{video}/manifest.json"
        if self.store.stat(uri) is None:
            self.store.write_bytes(uri, json.dumps(m).encode())
        return f"{video}/manifest.json"

    def col(self, name: str) -> dict[str, dict[str, Any]]:
        return self.db.collection(name).store


def test_version() -> None:
    assert intake_api.__version__ == "0.1.0"


def test_only_manifests_in_the_raw_bucket(tmp_path: Path) -> None:
    w = World(tmp_path)
    for bucket, name in [(RAW, f"{V1}/Leo.mov"), ("other-bucket", f"{V1}/manifest.json"),
                         (RAW, f"x/{V1}/manifest.json"), (RAW, "manifest.json")]:  # fmt: skip
        assert w.intake.handle(bucket, name).status == "ignored"
    assert not w.started and not w.col("upload_events")


def test_an_upload_starts_exactly_one_run_and_redeliveries_start_nothing_new(tmp_path: Path) -> None:
    w = World(tmp_path)
    name = w.upload(V1, b"original recording")
    sha = hashlib.sha256(b"original recording").hexdigest()
    r = w.intake.handle(RAW, name, "11")
    assert r.status == "accepted" and r.run_id == run_id_for(V1, sha) == f"auto-{V1[:8]}-{sha[:8]}"
    assert w.started == [(V1, r.run_id)]
    assert w.col("uploads")[sha]["state"] == "accepted" and w.col("uploads")[sha]["run_id"] == r.run_id
    assert w.col("videos")[V1]["current_run"] == r.run_id and w.col("videos")[V1]["source_sha256"] == sha
    assert list(w.col("runs")) == [r.run_id]
    for _ in range(3):  # Eventarc redelivers; the manifest is re-sent
        again = w.intake.handle(RAW, name, "11")
        assert again.status == "already_accepted" and again.run_id == r.run_id
    assert len(w.hashed) == 1  # the 2 GB file is hashed once
    assert list(w.col("runs")) == [r.run_id] and set(w.started) == {
        (V1, r.run_id)
    }  # same run, idempotent hand-off
    assert w.col("upload_events")[f"{V1}-11"]["state"] == "accepted"


def test_the_same_file_under_another_video_id_is_a_duplicate(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.intake.handle(RAW, w.upload(V1, b"same bytes"))
    r = w.intake.handle(RAW, w.upload(V2, b"same bytes"), "5")
    assert r.status == "duplicate" and V1 in r.detail
    assert len(w.started) == 1 and V2 not in w.col("videos")
    assert w.col("upload_events")[f"{V2}-5"]["state"] == "duplicate"


def test_a_different_file_under_a_known_video_id_is_refused(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.intake.handle(RAW, w.upload(V1, b"first file"))
    other = b"another file"
    w.store.write_bytes(f"gs://{RAW}/{V1}/Other.mov", other)
    m = {
        "videoId": V1,
        "sourceFile": "Other.mov",
        "sourceBytes": len(other),
        "sourceSha256": hashlib.sha256(other).hexdigest(),
        "source": STREAM,
    }
    (tmp_path / RAW / V1 / "manifest.json").chmod(0o644)
    (tmp_path / RAW / V1 / "manifest.json").write_text(json.dumps(m))
    r = w.intake.handle(RAW, f"{V1}/manifest.json", "2")
    assert r.status == "conflict" and len(w.started) == 1 and len(w.hashed) == 2  # verified, then refused


@pytest.mark.parametrize(
    ("kwargs", "words"),
    [
        ({"sha": "0" * 64}, "SHA-256"),
        ({"size": 999}, "size"),
        (
            {
                "manifest": {
                    "videoId": V1,
                    "sourceFile": "Missing.mov",
                    "sourceBytes": 4,
                    "sourceSha256": "0" * 64,
                    "source": STREAM,
                }
            },
            "original missing",
        ),
        (
            {
                "manifest": {
                    "videoId": V2,
                    "sourceFile": "Leo.mov",
                    "sourceBytes": 4,
                    "sourceSha256": "0" * 64,
                    "source": STREAM,
                }
            },
            "names video",
        ),
        (
            {
                "manifest": {
                    "videoId": V1,
                    "sourceFile": "../x.mov",
                    "sourceBytes": 4,
                    "sourceSha256": "0" * 64,
                    "source": STREAM,
                }
            },
            "not a file name",
        ),
        ({"manifest": {"videoId": V1}}, "invalid manifest"),
    ],
)
def test_bad_uploads_are_rejected_and_recorded(tmp_path: Path, kwargs: dict[str, Any], words: str) -> None:
    w = World(tmp_path)
    r = w.intake.handle(RAW, w.upload(V1, b"data", **kwargs), "3")
    assert r.status == "rejected" and words in r.detail
    assert not w.started and not w.col("uploads") and not w.col("runs")
    assert w.col("upload_events")[f"{V1}-3"]["state"] == "rejected"


def test_one_bad_upload_never_stops_the_others(tmp_path: Path) -> None:
    w = World(tmp_path)
    bad = w.intake.handle(RAW, w.upload(V1, b"broken", sha="0" * 64))
    good = w.intake.handle(RAW, w.upload(V2, b"fine"))
    assert (bad.status, good.status) == ("rejected", "accepted") and w.started == [(V2, good.run_id)]
    # the broken one: its manifest re-sent with the right SHA-256 (a new generation) is accepted
    fixed = {
        "videoId": V1,
        "sourceFile": "Leo.mov",
        "sourceBytes": 6,
        "sourceSha256": hashlib.sha256(b"broken").hexdigest(),
        "source": STREAM,
    }
    (tmp_path / RAW / V1 / "manifest.json").chmod(0o644)
    (tmp_path / RAW / V1 / "manifest.json").write_text(json.dumps(fixed))
    assert w.intake.handle(RAW, f"{V1}/manifest.json", "9").status == "accepted"


def test_a_racing_delivery_is_settled_by_the_create_only_upload_record(tmp_path: Path) -> None:
    w = World(tmp_path)
    name = w.upload(V1, b"racy")
    sha = hashlib.sha256(b"racy").hexdigest()
    real = w.sha256

    def racing(uri: str) -> str:  # the other delivery accepts the upload while this one hashes
        w.col("uploads")[sha] = {"video_id": V1, "run_id": run_id_for(V1, sha), "state": "accepted"}
        return real(uri)

    w.intake.sha256 = racing
    r = w.intake.handle(RAW, name)
    assert r.status == "already_accepted" and r.run_id == run_id_for(V1, sha)
    assert w.started == [(V1, r.run_id)] and list(w.col("runs")) == [r.run_id]


def test_http_eventarc_event_manual_route_and_errors(tmp_path: Path) -> None:
    w = World(tmp_path)
    c = TestClient(create_app(w.intake))
    name = w.upload(V1, b"via eventarc")
    ce = {"ce-type": "google.cloud.storage.object.v1.finalized", "ce-source": f"//storage.googleapis.com/projects/_/buckets/{RAW}",
          "ce-subject": f"objects/{name}", "ce-id": "1", "ce-specversion": "1.0"}  # fmt: skip
    r = c.post("/", json={"bucket": RAW, "name": name, "generation": "17"}, headers=ce)
    assert r.status_code == 200 and r.json()["status"] == "accepted"
    assert c.post("/manifests", json={"bucket": RAW, "name": name}).json()["status"] == "already_accepted"
    assert (
        c.post(
            "/",
            json={"bucket": RAW, "name": name},
            headers={**ce, "ce-type": "google.cloud.storage.object.v1.deleted"},
        ).json()["status"]
        == "ignored"
    )
    assert c.post("/", json={"nothing": 1}, headers=ce).status_code == 400
    assert c.get("/healthz").json() == {"status": "ok"}

    def boom(*a: Any) -> Any:
        raise RuntimeError("Firestore unavailable")

    w.intake.handle = boom  # type: ignore[method-assign]
    with TestClient(c.app, raise_server_exceptions=False) as c2:
        assert (
            c2.post("/manifests", json={"bucket": RAW, "name": name}).status_code == 500
        )  # Eventarc retries


def test_gcs_sha256_is_streamed() -> None:
    import io

    from shree_orchestrator.gcs import GcsStore

    data = b"x" * (3 * 1024 * 1024 + 7)
    reads: list[int] = []

    class Blob:
        def open(self, mode: str, chunk_size: int) -> Any:
            class F(io.BytesIO):
                def read(self, n: int = -1) -> bytes:
                    reads.append(n)
                    return super().read(n)

            return F(data)

    class Bucket:
        def blob(self, name: str) -> Blob:
            return Blob()

    class C:
        def bucket(self, b: str) -> Bucket:
            return Bucket()

    assert GcsStore(C()).sha256("gs://b/o", chunk=1024 * 1024) == hashlib.sha256(data).hexdigest()
    assert set(reads) == {1024 * 1024}  # fixed-size chunks, never the whole file


def test_hand_off_activates_the_run_even_if_callback_is_down(monkeypatch: pytest.MonkeyPatch) -> None:
    import google.oauth2.id_token
    import requests
    import shree_orchestrator.state as state
    from intake_api.app import kick_callback

    activated: list[tuple[str, str]] = []

    class Mirror:
        def __init__(self, project: str | None = None) -> None:
            pass

        def activate(self, v: str, r: str) -> None:
            activated.append((v, r))

    monkeypatch.setenv("SHREE_PROJECT", "jinni-editor-dev")
    monkeypatch.setattr(state, "FirestoreMirror", Mirror)
    monkeypatch.setattr(google.oauth2.id_token, "fetch_id_token", lambda req, aud: "token")
    posted: list[str] = []

    def down(url: str, **kw: Any) -> Any:
        posted.append(url)
        raise requests.ConnectionError("callback-api down")

    monkeypatch.setattr(requests, "post", down)
    kick_callback("https://callback-api.example")(V1, "auto-run")
    assert activated == [(V1, "auto-run")] and posted == [
        "https://callback-api.example/runs"
    ]  # no exception: the sweep starts it
    kick_callback(None)(V2, "auto-run-2")
    assert activated[-1] == (V2, "auto-run-2")


def test_unwrapped_pubsub_push_of_bucket_notifications(tmp_path: Path) -> None:
    """raw-uploads-intake pushes without the Pub/Sub envelope (no_wrapper, write_metadata): the body is the
    notification's object resource and the attributes arrive as headers. The deployed #118 image's ``/``
    route handles it as is."""
    w = World(tmp_path)
    c = TestClient(create_app(w.intake))
    original = w.upload(V1, b"pushed upload").replace("manifest.json", "Leo.mov")

    def push(name: str, gen: str, mid: str) -> Any:
        headers = {"eventType": "OBJECT_FINALIZE", "bucketId": RAW, "objectId": name, "objectGeneration": gen,
                   "payloadFormat": "JSON_API_V1", "x-goog-pubsub-message-id": mid}  # fmt: skip
        return c.post("/", json={"kind": "storage#object", "bucket": RAW, "name": name, "generation": gen, "size": "13"},
                      headers=headers)  # fmt: skip

    assert push(original, "1", "m1").json()["status"] == "ignored"  # the original's own finalize comes first
    r = push(f"{V1}/manifest.json", "2", "m2")
    assert r.status_code == 200 and r.json()["status"] == "accepted"
    again = push(f"{V1}/manifest.json", "2", "m3")  # Pub/Sub redelivery
    assert again.json()["status"] == "already_accepted" and list(w.col("runs")) == [r.json()["run_id"]]
    assert len(w.hashed) == 1


# ---- regression: ingest smoke test 2026-12-25 21:06 (claimed hashes were trusted before verification) ----


def test_a_distinct_upload_claiming_a_known_hash_is_rejected_not_duplicate(tmp_path: Path) -> None:
    w = World(tmp_path)
    accepted = w.intake.handle(RAW, w.upload(V1, b"the real recording"))
    real_sha = hashlib.sha256(b"the real recording").hexdigest()
    # another video id, different bytes, but its manifest claims the accepted file's SHA-256
    r = w.intake.handle(
        RAW, w.upload(V2, b"something else entirely", sha=real_sha, size=len(b"something else entirely")), "4"
    )
    assert r.status == "rejected" and "SHA-256" in r.detail
    assert w.col("upload_events")[f"{V2}-4"]["state"] == "rejected"
    assert w.col("uploads")[real_sha]["video_id"] == V1  # the dedup record is untouched
    assert w.started == [(V1, accepted.run_id)] and V2 not in w.col("videos")


def test_a_resent_manifest_pointing_at_other_bytes_is_verified_not_waved_through(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.intake.handle(RAW, w.upload(V1, b"first recording"))
    real_sha = hashlib.sha256(b"first recording").hexdigest()
    w.store.write_bytes(f"gs://{RAW}/{V1}/Swapped.mov", b"swapped bytes!!")
    m = {
        "videoId": V1,
        "sourceFile": "Swapped.mov",
        "sourceBytes": 15,
        "sourceSha256": real_sha,
        "source": STREAM,
    }
    (tmp_path / RAW / V1 / "manifest.json").chmod(0o644)
    (tmp_path / RAW / V1 / "manifest.json").write_text(json.dumps(m))
    r = w.intake.handle(RAW, f"{V1}/manifest.json", "6")
    assert r.status == "rejected" and len(w.started) == 1


def test_the_same_bytes_under_another_name_of_the_same_video_reuse_its_run(tmp_path: Path) -> None:
    w = World(tmp_path)
    first = w.intake.handle(RAW, w.upload(V1, b"recording"))
    w.store.write_bytes(f"gs://{RAW}/{V1}/Copy.mov", b"recording")
    m = {
        "videoId": V1,
        "sourceFile": "Copy.mov",
        "sourceBytes": 9,
        "sourceSha256": hashlib.sha256(b"recording").hexdigest(),
        "source": STREAM,
    }
    (tmp_path / RAW / V1 / "manifest.json").chmod(0o644)
    (tmp_path / RAW / V1 / "manifest.json").write_text(json.dumps(m))
    r = w.intake.handle(RAW, f"{V1}/manifest.json", "7")
    assert r.status == "already_accepted" and r.run_id == first.run_id and len(w.hashed) == 2  # verified
    assert list(w.col("runs")) == [first.run_id]


def test_records_from_before_generations_are_verified_once_more(tmp_path: Path) -> None:
    w = World(tmp_path)
    first = w.intake.handle(RAW, w.upload(V1, b"older record"))
    sha = hashlib.sha256(b"older record").hexdigest()
    del w.col("uploads")[sha]["source_generation"]  # an upload accepted by the #118 image
    again = w.intake.handle(RAW, f"{V1}/manifest.json")
    assert again.status == "already_accepted" and again.run_id == first.run_id and len(w.hashed) == 2
    assert list(w.col("runs")) == [first.run_id]
