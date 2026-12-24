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
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path

from shree_contracts import AsrTranscript, MediaProbe, Phase
from shree_media.align import align
from shree_media.asr import AsrProvider, AsrRequest
from shree_media.audio import ANALYSIS_RATE, load_wav
from shree_media.pauses import detect_pauses
from shree_media.pauses import to_contract as pauses_contract
from shree_media.plan.sentences import build_sentences
from shree_media.whisper import WhisperLike, WhisperSettings, load_model, transcribe_words

from shree_jobs.runtime import AlreadyExistsError, JobContext
from shree_jobs.runtime.runner import phase_dir
from shree_jobs.runtime.storage import join

CACHE = "whisper-cache"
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
        self.prefix = join(phase_dir(ctx.args), CACHE) + "/"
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


def make_work(
    asr_factory: AsrFactory = transcribe_so, model_factory: ModelFactory = mounted_whisper
) -> Callable[[JobContext], None]:
    def work(ctx: JobContext) -> None:
        intake = {o.uri.rsplit("/", 1)[-1]: o for o in ctx.phase_manifest(Phase.INTAKE).outputs}
        probe = MediaProbe.model_validate_json(ctx.fetch(intake["probe.json"]).read_text(encoding="utf-8"))
        plain = ctx.fetch(intake["audio_plain.wav"])
        normalised = ctx.fetch(intake["audio_normalised.wav"])
        x, sr = load_wav(normalised)
        if sr != ANALYSIS_RATE:
            raise ValueError(f"audio_normalised.wav is {sr} Hz, expected {ANALYSIS_RATE}")
        duration = len(x) / sr
        del x
        ids = {"video_id": probe.videoId, "source_sha256": probe.sourceSha256}
        out = ctx.out_dir

        pauses = detect_pauses(plain, duration=duration)
        _write(out / "pauses.json", pauses_contract(pauses, **ids))
        print(f"pauses: {len(pauses)}", flush=True)

        # ASR is mostly waiting on the provider (and, with one job per account, on other videos'
        # transcriptions): it runs in a thread while Whisper uses the CPUs, so the job takes the longer
        # of the two, not their sum. A failed ASR still lets Whisper finish and cache its chunks for the
        # retry.
        request = AsrRequest(audio=normalised, duration=duration, video_id=probe.videoId,
                             source_sha256=probe.sourceSha256)  # fmt: skip
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="asr") as pool:
            pending = pool.submit(asr_factory().transcribe, request)
            sync = _CacheSync(ctx, ctx.work_dir / CACHE)
            if n := sync.restore():
                print(f"whisper: {n} chunk(s) restored from an earlier attempt", flush=True)
            whisper = transcribe_words(
                normalised, pauses, cache_dir=sync.local, model_factory=model_factory, log=sync.push, **ids
            )
            _write(out / "whisper.json", whisper)
            asr: AsrTranscript = pending.result()
        ctx.cost_usd += asr.charged_usd or 0.0
        _write(out / "asr.json", asr)
        how = "reused" if asr.reused else f"paid ${asr.charged_usd or 0:.2f}"
        print(f"asr: {asr.provider}:{asr.provider_id}, {len(asr.words)} words ({how})", flush=True)

        words = align(asr, whisper, pauses, duration=duration)
        _write(out / "words.json", words)
        _write(out / "sentences.json", build_sentences(words, pauses))
        print(f"aligned: {words.aligner}", flush=True)

    return work


work = make_work()
