# ruff: noqa: E501
"""jinni-uploader: resumable, create-only, verified before the manifest, one file never stops the others."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import jinni_uploader
import pytest
from jinni_uploader.transport import DONE, Obj, ObjectExistsError, SessionGoneError, TransientError, _next
from jinni_uploader.upload import Uploader, object_name
from shree_contracts import Manifest
from shree_contracts.manifest import StreamInfo

RAW = "gs://jinni-editor-dev-shree-raw"
INFO = StreamInfo(duration=900.0, width=1920, height=1080, audio=True, videoIndex=0, audioIndex=1, transfer="bt709",
                  primaries="bt709", space="bt709", range="tv", pixelFormat="yuv420p")  # fmt: skip


class Killed(BaseException):
    """The laptop sleeps / the process is killed mid-upload."""


class FakeGcs:
    """Cloud Storage's resumable protocol, in memory; create-only; faults on demand."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.sessions: dict[str, tuple[str, int, bytearray]] = {}
        self.writes: list[str] = []  # order objects were completed
        self.puts = 0
        self.sent = 0  # bytes received over all PUTs
        self.transient_puts: set[int] = set()  # PUT numbers that fail before storing
        self.lost_responses: set[int] = set()  # PUT numbers that store, then lose the response
        self.kill_at_put: int | None = None
        self.corrupt = False

    def stat(self, uri: str) -> Obj | None:
        d = self.objects.get(uri)
        return None if d is None else Obj(len(d), base64.b64encode(hashlib.md5(d).digest()).decode(), "1")

    def read(self, uri: str) -> bytes:
        return self.objects[uri]

    def start(self, uri: str, size: int, content_type: str, origin: str | None = None) -> str:
        url = f"https://upload/{len(self.sessions)}"
        self.sessions[url] = (uri, size, bytearray())
        return url

    def offset(self, session: str, size: int) -> int:
        if session not in self.sessions:
            raise SessionGoneError(session)
        uri, _, buf = self.sessions[session]
        return DONE if uri in self.objects else len(buf)

    def put(self, session: str, data: bytes, start: int, size: int) -> int:
        self.puts += 1
        if self.kill_at_put == self.puts:
            raise Killed
        if self.puts in self.transient_puts:
            raise TransientError("HTTP 503")
        uri, total, buf = self.sessions[session]
        assert start == len(buf), f"PUT at {start} but the session holds {len(buf)}"
        buf += data
        self.sent += len(data)
        if len(buf) == total:
            if uri in self.objects:
                raise ObjectExistsError(uri)
            self.objects[uri] = bytes(buf) + (b"x" if self.corrupt else b"")
            self.writes.append(uri)
        if self.puts in self.lost_responses:
            raise TransientError("connection reset after the bytes arrived")
        return DONE if len(buf) == total else len(buf)

    def create(self, uri: str, data: bytes, content_type: str) -> None:
        if uri in self.objects:
            raise ObjectExistsError(uri)
        self.objects[uri] = data
        self.writes.append(uri)


def recording(tmp: Path, name: str, size: int = 50_000, seed: int = 1) -> Path:
    p = tmp / name
    p.write_bytes(bytes((i * seed + seed) % 251 for i in range(size)))
    return p


def uploader(tmp: Path, gcs: FakeGcs, **kw: object) -> Uploader:
    defaults: dict[str, object] = {
        "probe": lambda p: INFO,
        "chunk": 256 * 40,
        "sleep": lambda s: None,
        "log": lambda m: None,
    }
    defaults.update(kw)
    return Uploader(gcs, RAW, tmp / "state", **defaults)  # type: ignore[arg-type]


def test_version() -> None:
    assert jinni_uploader.__version__ == "0.1.0"


def test_upload_writes_the_original_then_the_manifest_last(tmp_path: Path) -> None:
    gcs, seen = FakeGcs(), []
    f = recording(tmp_path, "Scorpio 2027 (final).mov")
    r = uploader(tmp_path, gcs, progress=lambda n, d, t: seen.append(d)).upload(f)
    sha = hashlib.sha256(f.read_bytes()).hexdigest()
    assert r.status == "uploaded" and r.video_id == sha[:32]
    obj = f"{RAW}/{sha[:32]}/Scorpio_2027_final_.mov"
    assert gcs.writes == [obj, f"{RAW}/{sha[:32]}/manifest.json"]  # manifest LAST
    m = Manifest.model_validate_json(gcs.objects[f"{RAW}/{sha[:32]}/manifest.json"])
    assert (m.videoId, m.sourceFile, m.sourceBytes, m.sourceSha256) == (
        sha[:32],
        "Scorpio_2027_final_.mov",
        50_000,
        sha,
    )
    assert gcs.objects[obj] == f.read_bytes()
    assert seen[-1] == 50_000 and seen == sorted(seen)  # per-file progress up to 100%
    assert not list((tmp_path / "state").glob("*.json"))  # nothing left to resume


def test_transient_errors_are_retried_with_backoff_and_lost_responses_do_not_resend(tmp_path: Path) -> None:
    gcs, waits = FakeGcs(), []
    gcs.transient_puts = {2, 3}
    gcs.lost_responses = {4}
    f = recording(tmp_path, "Libra.mov")
    r = uploader(tmp_path, gcs, sleep=waits.append).upload(f)
    assert r.status == "uploaded" and gcs.objects[f"{RAW}/{r.video_id}/Libra.mov"] == f.read_bytes()
    assert gcs.sent == 50_000  # every byte sent exactly once: after a lost response the stored offset counts
    assert len(waits) == 3 and waits[1] > waits[0] * 1.0  # backoff grows (with jitter)


def test_an_interrupted_upload_resumes_where_cloud_storage_stopped(tmp_path: Path) -> None:
    gcs = FakeGcs()
    f = recording(tmp_path, "Aries.mov")
    gcs.kill_at_put = 3  # two chunks stored, then the process dies
    with pytest.raises(Killed):
        uploader(tmp_path, gcs).upload(f)
    assert not gcs.writes and list((tmp_path / "state").glob("*.json"))  # the session is remembered
    stored_before = gcs.sent
    gcs.kill_at_put = None
    r = uploader(tmp_path, gcs).upload(f)  # the same command again, a new process
    assert r.status == "uploaded" and len(gcs.sessions) == 1  # the same session, continued
    assert gcs.sent == 50_000 and stored_before == 2 * 256 * 40  # nothing sent twice


def test_an_expired_session_starts_over(tmp_path: Path) -> None:
    gcs = FakeGcs()
    f = recording(tmp_path, "Leo2.mov")
    gcs.kill_at_put = 2
    with pytest.raises(Killed):
        uploader(tmp_path, gcs).upload(f)
    gcs.sessions.clear()  # a week later: the session is gone
    gcs.kill_at_put = None
    assert uploader(tmp_path, gcs).upload(f).status == "uploaded"


def test_the_same_file_again_changes_nothing(tmp_path: Path) -> None:
    gcs = FakeGcs()
    f = recording(tmp_path, "Gemini.mov")
    first = uploader(tmp_path, gcs).upload(f)
    writes, puts = list(gcs.writes), gcs.puts
    again = uploader(tmp_path, gcs).upload(f)
    copy = tmp_path / "Gemini copy.mov"
    copy.write_bytes(f.read_bytes())
    third = uploader(tmp_path, gcs).upload(copy)  # the same bytes under another name: the same video
    assert first.status == "uploaded" and again.status == third.status == "already_uploaded"
    assert again.video_id == third.video_id == first.video_id
    assert gcs.writes == writes and gcs.puts == puts  # no new object, no second manifest, no second run


def test_never_overwrites(tmp_path: Path) -> None:
    gcs = FakeGcs()
    f = recording(tmp_path, "Virgo.mov")
    sha = hashlib.sha256(f.read_bytes()).hexdigest()
    gcs.objects[f"{RAW}/{sha[:32]}/Virgo.mov"] = b"something else"
    r = uploader(tmp_path, gcs).upload_batch([f])[0]
    assert r.status == "failed" and "other content" in r.detail
    assert (
        gcs.objects[f"{RAW}/{sha[:32]}/Virgo.mov"] == b"something else"
        and f"{RAW}/{sha[:32]}/manifest.json" not in gcs.objects
    )


def test_an_object_left_by_an_earlier_upload_is_reused_when_it_holds_these_bytes(tmp_path: Path) -> None:
    gcs = FakeGcs()
    f = recording(tmp_path, "Pisces.mov")
    sha = hashlib.sha256(f.read_bytes()).hexdigest()
    gcs.objects[f"{RAW}/{sha[:32]}/Pisces.mov"] = f.read_bytes()  # uploaded, but the manifest never was
    r = uploader(tmp_path, gcs).upload(f)
    assert r.status == "uploaded" and gcs.puts == 0 and gcs.writes == [f"{RAW}/{sha[:32]}/manifest.json"]


def test_no_manifest_when_the_upload_does_not_match(tmp_path: Path) -> None:
    gcs = FakeGcs()
    gcs.corrupt = True
    f = recording(tmp_path, "Cancer.mov")
    r = uploader(tmp_path, gcs).upload_batch([f])[0]
    assert r.status == "failed" and "size/MD5" in r.detail
    assert not [u for u in gcs.objects if u.endswith("manifest.json")]  # processing never starts


def test_one_failed_file_never_stops_the_others(tmp_path: Path) -> None:
    gcs = FakeGcs()
    good1, good2 = recording(tmp_path, "One.mov", seed=2), recording(tmp_path, "Three.mov", seed=3)
    hdr = recording(tmp_path, "HDR.mov", seed=4)

    def probe(p: Path) -> StreamInfo:
        if p.name == "HDR.mov":
            raise ValueError("HDR.mov is HDR (smpte2084); export it as SDR BT.709 first")
        return INFO

    results = uploader(tmp_path, gcs, probe=probe).upload_batch([good1, hdr, good2])
    assert [r.status for r in results] == ["uploaded", "failed", "uploaded"]
    assert "HDR" in results[1].detail and len([u for u in gcs.objects if u.endswith("manifest.json")]) == 2


def test_a_foreign_manifest_under_the_id_is_never_replaced(tmp_path: Path) -> None:
    gcs = FakeGcs()
    f = recording(tmp_path, "Taurus.mov")
    sha = hashlib.sha256(f.read_bytes()).hexdigest()
    foreign = Manifest(
        videoId=sha[:32], sourceFile="x.mov", sourceBytes=1, sourceSha256="0" * 64, source=INFO
    )
    gcs.objects[f"{RAW}/{sha[:32]}/manifest.json"] = foreign.model_dump_json().encode()
    r = uploader(tmp_path, gcs).upload_batch([f])[0]
    assert r.status == "failed" and "other bytes" in r.detail
    assert json.loads(gcs.objects[f"{RAW}/{sha[:32]}/manifest.json"])["sourceSha256"] == "0" * 64


def test_resumable_protocol_answers() -> None:
    class R:
        def __init__(self, code: int, headers: dict[str, str] | None = None) -> None:
            self.status_code, self.headers, self.text = code, headers or {}, ""

    assert _next(R(308, {"Range": "bytes=0-8388607"}), 100) == 8388608
    assert _next(R(308), 100) == 0 and _next(R(200), 100) == DONE and _next(R(201), 100) == DONE
    with pytest.raises(ObjectExistsError):
        _next(R(412), 100)
    with pytest.raises(SessionGoneError):
        _next(R(410), 100)
    with pytest.raises(TransientError):
        _next(R(503), 100)


def test_object_names_are_safe() -> None:
    assert object_name(Path("Scorpio 2027 (final).MOV")) == "Scorpio_2027_final_.MOV"
    assert object_name(Path("../../etc/passwd")) == "passwd"


def test_stream_info_from_a_real_clip(tmp_path: Path) -> None:
    from jinni_uploader.upload import stream_info
    from shree_media.ffmpeg import run_tool
    from shree_media.render.profile import BT709_TAGS

    clip = tmp_path / "clip.mp4"
    run_tool(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=1", "-f", "lavfi",
              "-i", "sine=d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", *BT709_TAGS, "-c:a", "aac", "-shortest", str(clip)])  # fmt: skip
    info = stream_info(clip)
    assert (info.width, info.height, info.audio, info.transfer, info.range) == (320, 180, True, "bt709", "tv")


def test_cli_summary_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import jinni_uploader.__main__ as cli
    import jinni_uploader.transport as transport

    gcs = FakeGcs()
    monkeypatch.setattr(transport, "GcsTransport", lambda: gcs)
    monkeypatch.setattr(
        cli, "Uploader", lambda t, raw, state, progress: uploader(tmp_path, gcs, progress=progress)
    )
    good = recording(tmp_path, "Good.mov")
    assert cli.main([str(good), "--state-dir", str(tmp_path / "s")]) == 0
    assert cli.main([str(good), str(tmp_path / "missing.mov"), "--state-dir", str(tmp_path / "s")]) == 1
    assert len([u for u in gcs.objects if u.endswith("manifest.json")]) == 1
