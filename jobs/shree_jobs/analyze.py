# ruff: noqa: E501
"""analyze-job (phase 2-analysis): the audio-anchored word timeline.

From intake's two WAVs (contracts in shree_contracts.analysis):

1. ``pauses.json``     silencedetect on the plain audio (-35 dB, >= 0.18 s)
2. ``asr.json``        transcript text from the ASR provider (transcribe.so; an earlier transcript of
                       the same recording is reused, never paid for twice; spend cap per video)
3. ``whisper.json``    unprompted Whisper medium word times on the normalised audio (model from the
                       read-only /mnt/models mount, SHA-256 checked)
4. ``words.json``      transcript text aligned onto Whisper times (monotonic DP + pause-aware spread)
5. ``sentences.json``  sentences split at pauses of 0.25 s or more

Whisper is the slow step. Each finished chunk is also saved under ``2-analysis/whisper-cache/``
(create-only), so a retried task resumes where the last one stopped instead of starting over.

Parallel Whisper (#90): the orchestrator may first run stage ``whisper`` with N tasks. Task i decodes
chunks i, i+N, i+2N, ... into the same cache; task 0 also runs the ASR request meanwhile and keeps its
``asr.json``. The analyze run that follows then restores every chunk (decoding only what a failed
task left), takes that ``asr.json`` instead of asking the provider again, and writes the same files
as a single-task run: chunk words depend only on the audio, the pauses, the model, the settings and
the CPU count, which every task of the job shares.

Every run writes ``timings.json``: seconds per step (and per Whisper chunk, with its retries).
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from shree_contracts import AsrTranscript, MediaProbe, Phase
from shree_media.align import CLOUD, align
from shree_media.asr import AsrProvider, AsrRequest
from shree_media.audio import ANALYSIS_RATE, load_wav
from shree_media.pauses import detect_pauses
from shree_media.pauses import to_contract as pauses_contract
from shree_media.plan.sentences import build_sentences
from shree_media.whisper import (
    WhisperLike,
    WhisperSettings,
    decode_chunks,
    load_model,
    plan_chunks,
    shard_indices,
    transcribe_words,
)

from shree_jobs.runtime import AlreadyExistsError, JobContext
from shree_jobs.runtime.runner import phase_dir
from shree_jobs.runtime.storage import join

CACHE = "whisper-cache"
WHISPER_STAGE = "whisper"
AsrFactory = Callable[[], AsrProvider]
ModelFactory = Callable[[WhisperSettings], WhisperLike]


def transcribe_so() -> AsrProvider:
    from shree_media.asr.transcribe_so import API_KEY_ENV, SECRET_ID, TranscribeSo

    from shree_jobs.secrets import secret

    return TranscribeSo(secret(API_KEY_ENV, SECRET_ID))


def mounted_whisper(settings: WhisperSettings) -> WhisperLike:
    from shree_media.models import mounted_dir

    return load_model(settings, mounted_dir("whisper-medium"))


class _CacheSync:
    """Mirror the local Whisper chunk cache to the work bucket, create-only."""

    def __init__(self, ctx: JobContext, local: Path) -> None:
        self.ctx, self.local = ctx, local
        # the phase's folder, whatever the stage: the whisper tasks and the final run share one cache
        self.prefix = join(phase_dir(ctx.args, Phase.ANALYSIS), CACHE) + "/"
        self.synced: set[str] = set()

    def restore(self) -> int:
        self.local.mkdir(parents=True, exist_ok=True)
        for uri in self.ctx.storage.list(self.prefix):
            name = uri.rsplit("/", 1)[-1]
            self.ctx.storage.download_file(uri, self.local / name)
            self.synced.add(name)
        return len(self.synced)

    def push(self, message: str = "") -> None:
        print(message, flush=True)
        for f in sorted(self.local.glob("*.json")):
            if f.name in self.synced:
                continue
            with suppress(AlreadyExistsError):  # another attempt saved the same chunk first
                self.ctx.storage.upload_file(f, self.prefix + f.name, "application/json")
            self.synced.add(f.name)


def _write(path: Path, model: object) -> None:
    path.write_text(model.model_dump_json(indent=2), encoding="utf-8")  # type: ignore[attr-defined]


class Timings:
    """Seconds per step, printed as they happen and written to ``timings.json``."""

    def __init__(self) -> None:
        self.t0 = time.monotonic()
        self.steps: list[dict[str, Any]] = []

    @contextmanager
    def step(self, name: str) -> Iterator[None]:
        t = time.monotonic()
        try:
            yield
        finally:
            sec = round(time.monotonic() - t, 3)
            self.steps.append({"step": name, "seconds": sec})
            print(f"[time] {name}: {sec:.1f} s", flush=True)

    def write(self, path: Path, **extra: Any) -> None:
        doc = {"total_seconds": round(time.monotonic() - self.t0, 3), "steps": self.steps, **extra}
        path.write_text(json.dumps(doc, indent=2), encoding="utf-8")


def _inputs(ctx: JobContext, t: Timings) -> tuple[MediaProbe, Path, Path, float]:
    with t.step("fetch_inputs"):
        intake = {o.uri.rsplit("/", 1)[-1]: o for o in ctx.phase_manifest(Phase.INTAKE).outputs}
        probe = MediaProbe.model_validate_json(ctx.fetch(intake["probe.json"]).read_text(encoding="utf-8"))
        plain = ctx.fetch(intake["audio_plain.wav"])
        normalised = ctx.fetch(intake["audio_normalised.wav"])
        x, sr = load_wav(normalised)
        if sr != ANALYSIS_RATE:
            raise ValueError(f"audio_normalised.wav is {sr} Hz, expected {ANALYSIS_RATE}")
        duration = len(x) / sr
    return probe, plain, normalised, duration


def _stage_asr(ctx: JobContext) -> AsrTranscript | None:
    """The transcript task 0 of the whisper stage already got (no second provider call), if any."""
    try:
        tasks = ctx.stage_manifests(Phase.ANALYSIS, WHISPER_STAGE)
    except (FileNotFoundError, RuntimeError):
        return None
    for f in tasks[0].outputs:
        if f.uri.endswith("/asr.json"):
            return AsrTranscript.model_validate_json(
                ctx.fetch(f, "stage-asr.json").read_text(encoding="utf-8")
            )
    return None


def make_work(
    asr_factory: AsrFactory = transcribe_so, model_factory: ModelFactory = mounted_whisper
) -> Callable[[JobContext], None]:
    def shard(ctx: JobContext) -> None:
        """Stage ``whisper``: decode this task's share of the chunks into the shared cache."""
        t = Timings()
        probe, plain, normalised, duration = _inputs(ctx, t)
        with t.step("pauses"):
            pauses = detect_pauses(plain, duration=duration)
        x, _ = load_wav(normalised)
        n = len(plan_chunks(duration, pauses))
        mine = shard_indices(n, ctx.task.index, ctx.task.count)
        print(f"whisper task {ctx.task.index}/{ctx.task.count}: chunks {mine} of {n}", flush=True)
        request = AsrRequest(audio=normalised, duration=duration, video_id=probe.videoId,
                             source_sha256=probe.sourceSha256)  # fmt: skip
        chunk_times: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="asr") as pool:
            # task 0 asks the provider while the CPUs decode (the final run then reuses its answer)
            pending = pool.submit(asr_factory().transcribe, request) if ctx.task.index == 0 else None
            sync = _CacheSync(ctx, ctx.work_dir / CACHE)
            with t.step("whisper_restore"):
                sync.restore()
            with t.step("whisper_decode"):
                decode_chunks(x, pauses, cache_dir=sync.local, model_factory=model_factory, only=mine,
                              log=sync.push, timings=chunk_times)  # fmt: skip
                sync.push()
            if pending is not None:
                with t.step("asr_wait"):
                    try:
                        asr: AsrTranscript = pending.result()
                    except Exception as e:  # the final run asks again (an earlier job is reused, not repaid)
                        print(f"asr failed in the whisper stage ({type(e).__name__}: {e}); "
                              "the analyze run will ask again", flush=True)  # fmt: skip
                    else:
                        ctx.cost_usd += asr.charged_usd or 0.0
                        _write(ctx.out_dir / "asr.json", asr)
        t.write(ctx.out_dir / "timings.json", task_index=ctx.task.index, task_count=ctx.task.count,
                chunks=mine, whisper_chunks=chunk_times)  # fmt: skip

    def work(ctx: JobContext) -> None:
        if ctx.args.stage == WHISPER_STAGE:
            return shard(ctx)
        if ctx.args.stage is not None:
            raise ValueError(f"analyze-job has no stage {ctx.args.stage!r}")
        t = Timings()
        probe, plain, normalised, duration = _inputs(ctx, t)
        ids = {"video_id": probe.videoId, "source_sha256": probe.sourceSha256}
        out = ctx.out_dir

        with t.step("pauses"):
            pauses = detect_pauses(plain, duration=duration)
        _write(out / "pauses.json", pauses_contract(pauses, **ids))
        print(f"pauses: {len(pauses)}", flush=True)

        # ASR is mostly waiting on the provider (and, with one job per account, on other videos'
        # transcriptions): it runs in a thread while Whisper uses the CPUs, so the job takes the longer
        # of the two, not their sum. A failed ASR still lets Whisper finish and cache its chunks for the
        # retry. After a whisper stage, its transcript is taken as is.
        staged = _stage_asr(ctx)
        request = AsrRequest(audio=normalised, duration=duration, video_id=probe.videoId,
                             source_sha256=probe.sourceSha256)  # fmt: skip
        chunk_times: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="asr") as pool:
            pending = None if staged else pool.submit(asr_factory().transcribe, request)
            sync = _CacheSync(ctx, ctx.work_dir / CACHE)
            with t.step("whisper_restore"):
                if n := sync.restore():
                    print(f"whisper: {n} chunk(s) restored from the cache", flush=True)
            with t.step("whisper_decode"):
                whisper = transcribe_words(normalised, pauses, cache_dir=sync.local, model_factory=model_factory,
                                           log=sync.push, timings=chunk_times, **ids)  # fmt: skip
                sync.push()
            _write(out / "whisper.json", whisper)
            with t.step("asr_wait"):
                asr: AsrTranscript = staged or pending.result()  # type: ignore[union-attr]
        if staged is None:
            ctx.cost_usd += asr.charged_usd or 0.0  # a staged transcript was counted by its own task
        _write(out / "asr.json", asr)
        how = (
            "from the whisper stage"
            if staged
            else ("reused" if asr.reused else f"paid ${asr.charged_usd or 0:.2f}")
        )
        print(f"asr: {asr.provider}:{asr.provider_id}, {len(asr.words)} words ({how})", flush=True)

        with t.step("align"):
            words = align(asr, whisper, pauses, duration=duration, profile=CLOUD)  # timing guards (Dec 30)
            _write(out / "words.json", words)
            _write(out / "sentences.json", build_sentences(words, pauses))
        print(f"aligned: {words.aligner}", flush=True)
        t.write(
            out / "timings.json", whisper_chunks=chunk_times, asr_source="stage" if staged else "provider"
        )

    return work


work = make_work()
