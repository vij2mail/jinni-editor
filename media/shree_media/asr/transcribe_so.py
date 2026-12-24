"""transcribe.so REST client (https://transcribe.so/developers/docs).

Flow for a new recording: find an earlier job by ``client_reference`` (SHA-256 of the original,
or the laptop's older tags) -> upload the analysis WAV (free) -> quote (free) -> refuse if above
the cap -> create with ``max_charge_usd`` = cap and an ``Idempotency-Key`` -> long-poll ``/wait``
-> page ``/words``. A completed earlier job is reused and nothing is charged; one still running
is waited on.

Rate limits and retries (Dec 2026 incident, dev-virgo-50438455): the account runs ONE transcription at a
time (free tier ``max_concurrent_jobs = 1``). While another video's job ran, create returned 429 for
longer than the old ~30 s of retries, and the job's automatic retry then sent the same Idempotency-Key
with a new ``upload_id`` (a fresh upload), which the API refuses (400). Now:

* 429/5xx/connection errors are retried with ``Retry-After`` (seconds or HTTP date) or exponential
  backoff with jitter, capped per wait; a create refused for "too many in progress" keeps waiting up
  to ``RATE_LIMIT_BUDGET_S`` for the other job to finish;
* the Idempotency-Key is derived from the exact create body (``jinni:<sha>:<hash of body>``): HTTP
  retries of one request reuse it, a different body (new upload) gets a new key, never a reused one;
* before creating (and again after an ambiguous failure) jobs tagged with this recording are looked
  up, so a retry - in the same job or a new attempt - waits on a job already created instead of
  paying for a second one.

The API key is never read from a file: the job gets it from Secret Manager as the env var
``TRANSCRIBE_SO_API_KEY`` (Cloud Run secret reference), and the client takes it as an argument.
"""

import hashlib
import json
import random
import time
from collections.abc import Callable, Iterator
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from shree_contracts import AsrTranscript
from shree_contracts.analysis import AsrWord

from shree_media.asr.base import AsrError, AsrRequest, SpendCapExceededError

BASE_URL = "https://transcribe.so"
API_KEY_ENV = "TRANSCRIBE_SO_API_KEY"
SECRET_ID = "transcribe-so-api-key"  # noqa: S105 - the secret's name, not its value
WAIT_SECONDS = 45
PAGE = 5000
MAX_RETRIES = 8  # per request, for 5xx and connection errors
BACKOFF_BASE_S, BACKOFF_CAP_S = 2.0, 60.0
RATE_LIMIT_BUDGET_S = 45 * 60  # a 429 (another job in progress) is waited out this long in total
TERMINAL_BAD = {"failed", "cancelled"}
IN_FLIGHT = {"queued", "pending", "processing"}  # not "quoted": a quote never runs


class TranscribeSo:
    name = "transcribe.so"

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = BASE_URL,
        transport: httpx.BaseTransport | None = None,
        deadline_s: float = 3 * 3600,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not api_key:
            raise AsrError(f"no transcribe.so API key (set {API_KEY_ENV} from secret {SECRET_ID})")
        self._transport = transport
        self._http = httpx.Client(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=httpx.Timeout(30.0, read=WAIT_SECONDS + 15),
            transport=transport,
        )
        self._deadline_s = deadline_s
        self._sleep = sleep
        self._clock = time.monotonic

    # ------------------------------------------------------------------ http

    @staticmethod
    def _retry_after(r: httpx.Response) -> float | None:
        v = r.headers.get("retry-after")
        if not v:
            return None
        try:
            return max(0.0, float(v))
        except ValueError:
            try:
                return max(0.0, parsedate_to_datetime(v).timestamp() - time.time())
            except (TypeError, ValueError):
                return None

    def _backoff(self, attempt: int, r: httpx.Response | None) -> float:
        hinted = self._retry_after(r) if r is not None else None
        base = min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2**attempt)
        wait = hinted if hinted is not None else base * (0.5 + random.random() / 2)  # noqa: S311 - jitter
        return min(max(wait, 0.0), BACKOFF_CAP_S)

    def _call(self, method: str, url: str, **kw: Any) -> dict[str, Any]:
        """One API request. 5xx and connection errors: up to MAX_RETRIES; 429: until RATE_LIMIT_BUDGET_S
        of waiting is spent. Each wait honours Retry-After, else exponential backoff with jitter."""
        attempt, limited_s, r = 0, 0.0, None
        while True:
            try:
                r = self._http.request(method, url, **kw)
            except httpx.TransportError as e:
                if attempt >= MAX_RETRIES:
                    raise AsrError(f"{method} {url}: {type(e).__name__} after {MAX_RETRIES} retries") from e
                self._sleep(self._backoff(attempt, None))
                attempt += 1
                continue
            if r.status_code == 429:
                wait = self._backoff(attempt, r)
                if limited_s + wait > RATE_LIMIT_BUDGET_S:
                    raise AsrError(f"{method} {url}: rate-limited (429) for {limited_s:.0f} s; giving up")
                self._sleep(wait)
                limited_s += wait
                attempt = min(attempt + 1, 10)
                continue
            if r.status_code >= 500:
                if attempt >= MAX_RETRIES:
                    break
                self._sleep(self._backoff(attempt, r))
                attempt += 1
                continue
            if r.status_code >= 400:
                err = (r.json().get("error") or {}) if r.headers.get("content-type", "").startswith(
                    "application/json") else {}  # fmt: skip
                raise AsrError(
                    f"{method} {url}: {r.status_code} {err.get('code', '')} {err.get('message', r.text)}"
                )
            body: dict[str, Any] = r.json()
            return body
        code = r.status_code if r is not None else "no response"
        raise AsrError(f"{method} {url}: still failing after {MAX_RETRIES} retries ({code})")

    # ------------------------------------------------------------------ steps

    def find_existing(self, references: list[str], language: str) -> dict[str, Any] | None:
        """Newest usable job with any of these references (in order) and the same language:
        a completed one first, else one still in flight."""
        jobs: list[dict[str, Any]] = []
        for ref in references:
            body = self._call("GET", "/api/v1/transcriptions", params={"client_reference": ref, "limit": 20})
            jobs += [j for j in body.get("data", []) if j.get("language") in (language, "auto")
                     and (j.get("detected_language") or language) == language]  # fmt: skip
        for wanted in ({"completed"}, IN_FLIGHT):
            for job in jobs:
                if job.get("status") in wanted:
                    return job
        return None

    def _source(self, req: AsrRequest, upload_id: str) -> dict[str, Any]:
        return {
            "source": "upload",
            "upload_id": upload_id,
            "original_filename": f"{req.video_id}.wav",
            "duration_seconds": round(req.duration, 3),
            "language": req.language,
            "features": "transcript",
            "client_reference": req.client_reference,
        }

    def quote(self, req: AsrRequest, upload_id: str) -> float:
        body = self._call("POST", "/api/v1/quotes", json=self._source(req, upload_id))
        return float(body["retail_usd"])

    def upload(self, req: AsrRequest) -> str:
        size = req.audio.stat().st_size
        slot = self._call(
            "POST",
            "/api/v1/uploads",
            json={"filename": req.audio.name, "content_type": "audio/wav", "file_size": size},
        )
        with open(req.audio, "rb") as f, httpx.Client(transport=self._transport, timeout=300.0) as s3:
            put = s3.put(slot["upload_url"], content=f.read(), headers={"Content-Type": "audio/wav"})
        if put.status_code != 200:
            raise AsrError(f"upload PUT failed: {put.status_code}")
        return str(slot["upload_id"])

    @staticmethod
    def idempotency_key(req: AsrRequest, body: dict[str, Any]) -> str:
        """Same key for the same create body only: ``jinni:<sha>:<16 hex of the canonical body>``."""
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return f"{req.client_reference}:{digest[:16]}"

    def create(self, req: AsrRequest, upload_id: str) -> str:
        body = {**self._source(req, upload_id), "max_charge_usd": req.spend_cap_usd}
        try:
            created = self._call("POST", "/api/v1/transcriptions", json=body,
                                 headers={"Idempotency-Key": self.idempotency_key(req, body)})  # fmt: skip
        except AsrError:
            # ambiguous (e.g. 5xx after the server accepted it): a job tagged with this recording
            # may exist now - wait on it rather than fail or pay twice
            if job := self.find_existing([req.client_reference], req.language):
                return str(job["id"])
            raise
        return str(created["id"])

    def wait(self, job_id: str) -> dict[str, Any]:
        start = time.monotonic()
        while True:
            body = self._call(
                "GET", f"/api/v1/transcriptions/{job_id}/wait", params={"timeout": WAIT_SECONDS}
            )
            status = body.get("status")
            if status == "completed":
                return body
            if status in TERMINAL_BAD:
                raise AsrError(
                    f"transcription {job_id} {status}: {body.get('error') or body.get('failure_reason')}"
                )
            if time.monotonic() - start > self._deadline_s:
                raise AsrError(
                    f"transcription {job_id} not done after {self._deadline_s:.0f} s (status {status})"
                )

    def words(self, job_id: str) -> Iterator[AsrWord]:
        offset = 0
        while True:
            body = self._call("GET", f"/api/v1/transcriptions/{job_id}/words",
                              params={"offset": offset, "limit": PAGE})  # fmt: skip
            if not body.get("available", True):
                raise AsrError(f"transcription {job_id} has no word timings ({body.get('reason')})")
            items = body.get("words", [])
            for w in items:
                text = str(w.get("text", "")).strip()
                if text:
                    yield AsrWord(
                        text=text,
                        start=max(0.0, w["start_ms"] / 1000),
                        end=max(0.0, w["end_ms"] / 1000),
                        speaker=None if w.get("speaker") is None else str(w["speaker"]),
                        punctuation=w.get("punctuation"),
                    )
            offset += len(items)
            if not body.get("has_more") or not items:
                return

    # ------------------------------------------------------------------ interface

    def transcribe(self, req: AsrRequest) -> AsrTranscript:
        reused = True
        charged: float | None = 0.0
        if req.existing_id:
            job_id = req.existing_id
        elif job := self.find_existing([req.client_reference, *req.legacy_references], req.language):
            job_id = str(job["id"])
        else:
            upload_id = self.upload(req)
            price = self.quote(req, upload_id)
            if price > req.spend_cap_usd:
                raise SpendCapExceededError(price, req.spend_cap_usd)
            if job := self.find_existing([req.client_reference], req.language):  # created meanwhile
                job_id = str(job["id"])
            else:
                job_id = self.create(req, upload_id)
                reused, charged = False, price
        self.wait(job_id)
        return AsrTranscript(
            videoId=req.video_id,
            sourceSha256=req.source_sha256,
            provider=self.name,
            provider_id=job_id,
            language=req.language,
            reused=reused,
            charged_usd=charged,
            words=list(self.words(job_id)),
        )
