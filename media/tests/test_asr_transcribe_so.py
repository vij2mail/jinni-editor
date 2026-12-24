# ruff: noqa: E501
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
        self.uploads = 0
        self.keys: dict[str, str] = {}  # Idempotency-Key -> body, as the real API keeps them
        self.create_429: list[dict[str, str]] = []  # headers of 429s to answer create with first
        self.create_500_after_accept = 0  # create succeeds server-side, then the response is a 500
        self.jobs: list[dict[str, Any]] = []  # created jobs, listed by client_reference
        self.replay: dict[str, dict[str, Any]] = {}
        self.lose_all = False  # every create answer is a 5xx (the job still exists)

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
            made = [j for j in self.jobs if j["client_reference"] == q["client_reference"]]
            return httpx.Response(
                200, json={"data": self.existing.get(q["client_reference"], []) + made, "next_cursor": None}
            )
        if key == "POST /api/v1/uploads":
            body = json.loads(req.content)
            assert body["content_type"] == "audio/wav" and body["file_size"] > 0
            self.uploads += 1
            return httpx.Response(200, json={"upload_id": f"up_{self.uploads}",
                                             "upload_url": "https://s3.example/put", "expires_in": 900})  # fmt: skip
        if key == "POST /api/v1/quotes":
            assert json.loads(req.content)["upload_id"].startswith("up_")
            return httpx.Response(200, json={"retail_usd": self.price, "billed_minutes": 15})
        if key == "POST /api/v1/transcriptions":
            idem, raw = req.headers.get("idempotency-key", ""), req.content.decode()
            if idem in self.keys and self.keys[idem] != raw:
                return httpx.Response(400, json={"error": {"code": "invalid_request", "message":
                                      "Idempotency-Key reused with a different request"}})  # fmt: skip
            self.keys[idem] = raw
            if (
                idem in self.replay and not self.lose_all
            ):  # same key, same body: the stored answer, no second job
                return httpx.Response(202, json=self.replay[idem])
            if self.create_429:
                return httpx.Response(
                    429, headers=self.create_429.pop(0), json={"error": {"code": "rate_limited"}}
                )
            body = json.loads(raw)
            self.created = {"body": body, "idem": idem}
            self.jobs.append({"id": 555, "status": "processing", "language": "hi",
                              "client_reference": body["client_reference"]})  # fmt: skip
            self.replay[idem] = {"id": 555, "status": "processing", "stage": "queued"}
            if self.lose_all:
                return httpx.Response(503, json={"error": {"code": "unavailable"}})
            if self.create_500_after_accept:
                self.create_500_after_accept -= 1
                return httpx.Response(502, json={"error": {"code": "bad_gateway"}})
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


def client(api: FakeApi, slept: list[float] | None = None) -> TranscribeSo:
    sleep = (lambda s: None) if slept is None else slept.append
    return TranscribeSo("tsk_live_test", transport=httpx.MockTransport(api), sleep=sleep)


def test_new_recording_is_quoted_capped_and_tagged(req: AsrRequest) -> None:
    api = FakeApi()
    t = client(api).transcribe(req)
    assert api.created is not None
    body = api.created["body"]
    assert body["max_charge_usd"] == 1.0  # the per-video cap is also enforced server-side
    assert body["client_reference"] == f"jinni:{SHA}"
    assert api.created["idem"] == TranscribeSo.idempotency_key(req, body)
    assert (
        api.created["idem"].startswith(f"jinni:{SHA}:")
        and len(api.created["idem"]) == len(f"jinni:{SHA}:") + 16
    )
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


# ---- Dec 2026 incident (dev-virgo-50438455): one job at a time on the account, 429 then 400 on retry


def test_429_waits_for_the_other_job_using_retry_after(req: AsrRequest) -> None:
    api = FakeApi()
    api.create_429 = [{"retry-after": "30"}] * 12  # 6 minutes of "another job is in progress"
    slept: list[float] = []
    t = client(api, slept).transcribe(req)
    assert t.provider_id == "555" and slept == [30.0] * 12
    assert api.calls.count("POST /api/v1/transcriptions") == 13 and api.uploads == 1


def test_429_without_retry_after_backs_off_exponentially_and_has_a_budget(req: AsrRequest) -> None:
    api = FakeApi()
    api.create_429 = [{}] * 500
    slept: list[float] = []
    with pytest.raises(AsrError, match="rate-limited"):
        client(api, slept).transcribe(req)
    assert slept[0] <= 2.0 and slept[3] > slept[0] and max(slept) <= 60.0  # grows, capped at 60 s
    assert sum(slept) <= 45 * 60 and api.created is None  # nothing created, nothing charged


def test_retry_after_as_http_date() -> None:
    from datetime import UTC, datetime, timedelta
    from email.utils import format_datetime

    when = format_datetime(datetime.now(UTC) + timedelta(seconds=20), usegmt=True)
    wait = TranscribeSo._retry_after(httpx.Response(429, headers={"retry-after": when}))
    assert wait is not None and 15 <= wait <= 21


def test_a_job_retry_with_a_new_upload_gets_a_new_key_not_a_400(req: AsrRequest) -> None:
    api = FakeApi()
    api.create_429 = [{"retry-after": "60"}] * 100  # attempt 1 gives up: 429 for the whole budget
    with pytest.raises(AsrError, match="rate-limited"):
        client(api).transcribe(req)
    api.create_429 = []  # the other job finished; the Cloud Run retry is a fresh process
    t = client(api).transcribe(req)
    assert t.provider_id == "555" and api.uploads == 2
    assert len(api.keys) == 2  # one key per distinct body: no "Idempotency-Key reused" 400


def test_same_body_same_key() -> None:
    r = AsrRequest(audio=Path("a.wav"), duration=1.0, video_id=VID, source_sha256=SHA)
    a = TranscribeSo.idempotency_key(r, {"upload_id": "up_1", "x": 1})
    assert a == TranscribeSo.idempotency_key(r, {"x": 1, "upload_id": "up_1"})
    assert a != TranscribeSo.idempotency_key(r, {"upload_id": "up_2", "x": 1})


def test_ambiguous_create_waits_on_the_job_instead_of_paying_twice(req: AsrRequest) -> None:
    api = FakeApi()
    api.create_500_after_accept = 99  # accepted, but every response is lost
    t = client(api).transcribe(req)
    assert t.provider_id == "555" and len(api.jobs) == 1  # found by its tag, never created twice


def test_a_new_attempt_reuses_the_job_the_last_one_created(req: AsrRequest) -> None:
    api = FakeApi()
    client(api).transcribe(req)
    api.wait_status = ["processing", "completed"]
    t = client(api).transcribe(req)  # e.g. the job timed out after creating, Cloud Run retried
    assert t.reused and len(api.jobs) == 1 and api.uploads == 1


def test_connection_errors_are_retried(req: AsrRequest) -> None:
    api = FakeApi()
    state = {"n": 0}

    def flaky(r: httpx.Request) -> httpx.Response:
        state["n"] += 1
        if state["n"] <= 2:
            raise httpx.ConnectError("reset")
        return api(r)

    t = TranscribeSo("tsk_live_test", transport=httpx.MockTransport(flaky), sleep=lambda s: None).transcribe(
        req
    )
    assert t.words


def test_create_that_never_answers_is_found_by_its_tag(req: AsrRequest) -> None:
    api = FakeApi()
    api.lose_all = True
    t = client(api).transcribe(req)
    assert t.provider_id == "555" and not t.reused  # paid once, waited on, not created again
