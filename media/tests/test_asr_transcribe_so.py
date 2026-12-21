"""transcribe.so client against a fake API (shapes copied from real responses, Dec 2026)."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from shree_media.asr import AsrError, AsrRequest, SpendCapExceededError, TranscribeSo

VID = "fd8bc9bdad744be4b90b29f5220e784a"
SHA = "165293e3c1851046c196989bd035b0ba7dc0de12c347a056355236a028fb86c3"
# first words of the real Gemini transcript (transcribe.so 104907)
WORDS = [
    {"text": "नमस्ते", "start_ms": 15840, "end_ms": 16320, "segment_id": 5407276, "word_index": 0,
     "speaker": "SPEAKER_00", "punctuation": None},
    {"text": "स्त्रीकाल", "start_ms": 16320, "end_ms": 16800, "segment_id": 5407276, "word_index": 1,
     "speaker": "SPEAKER_00", "punctuation": None},
    {"text": "सलाम", "start_ms": 16800, "end_ms": 17200, "segment_id": 5407276, "word_index": 2,
     "speaker": "SPEAKER_00", "punctuation": ","},
]  # fmt: skip


class FakeApi:
    def __init__(self, existing: dict[str, list[dict[str, Any]]] | None = None, price: float = 0.25) -> None:
        self.existing = existing or {}
        self.price = price
        self.calls: list[str] = []
        self.created: dict[str, Any] | None = None
        self.wait_status = ["processing", "completed"]
        self.fail_first_with: int | None = None

    def __call__(self, req: httpx.Request) -> httpx.Response:
        key = f"{req.method} {req.url.path}"
        self.calls.append(key)
        if self.fail_first_with:
            code, self.fail_first_with = self.fail_first_with, None
            return httpx.Response(
                code, headers={"retry-after": "0"}, json={"error": {"code": "rate_limited"}}
            )
        if req.url.host == "s3.example":
            assert req.headers["content-type"] == "audio/wav"
            return httpx.Response(200)
        assert req.headers["authorization"] == "Bearer tsk_live_test"
        q = dict(req.url.params)
        if key == "GET /api/v1/transcriptions":
            return httpx.Response(
                200, json={"data": self.existing.get(q["client_reference"], []), "next_cursor": None}
            )
        if key == "POST /api/v1/uploads":
            body = json.loads(req.content)
            assert body["content_type"] == "audio/wav" and body["file_size"] > 0
            return httpx.Response(
                200, json={"upload_id": "up_1", "upload_url": "https://s3.example/put", "expires_in": 900}
            )
        if key == "POST /api/v1/quotes":
            assert json.loads(req.content)["upload_id"] == "up_1"
            return httpx.Response(200, json={"retail_usd": self.price, "billed_minutes": 15})
        if key == "POST /api/v1/transcriptions":
            self.created = {"body": json.loads(req.content), "idem": req.headers.get("idempotency-key")}
            return httpx.Response(202, json={"id": 555, "status": "processing", "stage": "queued"})
        if key.endswith("/wait"):
            return httpx.Response(
                200, json={"id": 555, "status": self.wait_status.pop(0), "_timed_out": False}
            )
        if key.endswith("/words"):
            off = int(q["offset"])
            page = WORDS[off : off + 2] if off < len(WORDS) else []
            return httpx.Response(200, json={"available": True, "words": page, "count": len(WORDS),
                                             "has_more": off + 2 < len(WORDS)})  # fmt: skip
        raise AssertionError(f"unexpected {key}")


@pytest.fixture
def req(tmp_path: Path) -> AsrRequest:
    wav = tmp_path / "a16.wav"
    wav.write_bytes(b"RIFF" + b"\0" * 1000)
    return AsrRequest(audio=wav, duration=855.07, video_id=VID, source_sha256=SHA)


def client(api: FakeApi) -> TranscribeSo:
    return TranscribeSo("tsk_live_test", transport=httpx.MockTransport(api), sleep=lambda s: None)


def test_new_recording_is_quoted_capped_and_tagged(req: AsrRequest) -> None:
    api = FakeApi()
    t = client(api).transcribe(req)
    assert api.created is not None
    body = api.created["body"]
    assert body["max_charge_usd"] == 1.0  # the per-video cap is also enforced server-side
    assert body["client_reference"] == f"jinni:{SHA}" == api.created["idem"]
    assert body["language"] == "hi" and body["duration_seconds"] == 855.07
    assert (t.reused, t.charged_usd, t.provider_id) == (False, 0.25, "555")
    assert [w.text for w in t.words] == ["नमस्ते", "स्त्रीकाल", "सलाम"]  # paged 2 + 1
    assert (t.words[0].start, t.words[0].end, t.words[2].punctuation) == (15.84, 16.32, ",")


def test_laptop_transcript_is_reused_not_paid_again(req: AsrRequest) -> None:
    done = {"id": 104907, "status": "completed", "language": "hi", "detected_language": "hi"}
    api = FakeApi(existing={"fd8bc9bd": [done]})
    t = client(api).transcribe(req)
    assert api.created is None
    assert not any(c.startswith(("POST /api/v1/uploads", "POST /api/v1/quotes")) for c in api.calls)
    assert (t.reused, t.charged_usd, t.provider_id) == (True, 0.0, "104907")


def test_running_job_is_waited_on(req: AsrRequest) -> None:
    api = FakeApi(existing={f"jinni:{SHA}": [{"id": 555, "status": "processing", "language": "hi"}]})
    assert client(api).transcribe(req).reused
    assert api.created is None


def test_other_language_or_quote_only_jobs_are_not_reused(req: AsrRequest) -> None:
    api = FakeApi(existing={"fd8bc9bd": [{"id": 1, "status": "completed", "language": "en"},
                                         {"id": 2, "status": "quoted", "language": "hi"}]})  # fmt: skip
    client(api).transcribe(req)
    assert api.created is not None


def test_spend_cap_refuses_before_creating(req: AsrRequest) -> None:
    api = FakeApi(price=1.75)
    with pytest.raises(SpendCapExceededError, match=r"\$1.75 is above the per-video cap of \$1.00"):
        client(api).transcribe(req)
    assert api.created is None


def test_explicit_existing_id(req: AsrRequest) -> None:
    api = FakeApi()
    from dataclasses import replace

    t = client(api).transcribe(replace(req, existing_id="104907"))
    assert t.reused and api.calls[0].endswith("/104907/wait")


def test_rate_limit_is_retried(req: AsrRequest) -> None:
    api = FakeApi()
    api.fail_first_with = 429
    assert client(api).transcribe(req).words


def test_failed_job_raises(req: AsrRequest) -> None:
    api = FakeApi()
    api.wait_status = ["failed"]
    with pytest.raises(AsrError, match="failed"):
        client(api).transcribe(req)


def test_missing_key_is_a_clear_error() -> None:
    with pytest.raises(AsrError, match="TRANSCRIBE_SO_API_KEY"):
        TranscribeSo("")
