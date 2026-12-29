"""Word timings from faster-whisper medium, UNPROMPTED: the anchor of the audio timeline.

* Never prompted: a prompted Whisper copies the prompt text into its output.
* Silences of 2 s or more (card shuffling, intro music gaps) are never sent to Whisper: the
  detected pauses act as the voice detector. Fed a 30 s silence, Whisper re-decodes it at rising
  temperatures, which on the Gemini reading took >16 min for one chunk and pushed RAM to 3.8 GB.
  Whisper's own VAD stays off: it drops quiet but real speech in these recordings.
* The speech between those silences is cut into chunks of about 20 s (at most ~30 s, one Whisper
  window) at pause middles, so no word is split. Longer chunks lose speech: Whisper moves its 30 s
  window by the timestamps it predicted, and one jump skips what lies between (on the Gemini
  reading a 100 s chunk gave 178 words, the same audio in 20 s chunks 333; whole 20-30 s
  stretches of speech had no words at all). Every finished chunk is cached as JSON: a stopped
  job resumes at the first missing chunk.
* "Words" that still land deep inside a long pause are dropped.
* Repetition loops (the same word 3+ times in a row, e.g. "आपका आपका आपका आपका") are dropped.
* A chunk that comes back with far fewer words than its speech time implies (< 1 word/s) is run
  again with plain beam search (temperature 0 only, deterministic). Whisper's fallback samples at
  temperature 0.2/0.4 at random: on the Gemini reading one 20 s chunk once gave 3 words and 57
  on the next try. The fuller result is kept unless it is implausibly dense (a repetition loop).
* One candidate per temperature retry, and retries only at 0.2 and 0.4: on a hard stretch of the
  Gemini reading the defaults (5 candidates, up to temperature 1.0) peaked at 4.1 GB and took
  409 s per minute of audio; these settings found as many words (149 vs 144) in 121 s at 3.0 GB.
* Chunks are independent (unprompted, no conditioning on earlier text, the plan depends only on the
  pauses), so several processes can decode disjoint shares (``shard_indices``) into a shared cache
  and a final pass assembles the same words a single process would (#90).
* Every chunk is decoded with its own random seed (``chunk_seed``, from its boundaries), set right
  before each decode. The temperature fallback SAMPLES, and CTranslate2's generator was unseeded: the
  same chunk gave other words on every execution, so the 1-task and 4-task Gemini runs differed (Dec 28,
  2026; a 2-min Hindi clip decoded 3 times in one process gave 294, 246 and 222 words). One seed per
  process is not enough: a chunk's draws would then depend on which chunks that process decoded before
  it. With a per-chunk seed the words are identical across repeats, thread counts, AVX2/AVX-512 hosts
  and decode order. The settings (temperatures, beam, model) are unchanged.
"""

import hashlib
import json
import os
import time
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Any, Protocol

import numpy as np
from shree_contracts import AsrTranscript
from shree_contracts.analysis import AsrWord

from shree_media.audio import ANALYSIS_RATE, load_wav

MODEL_SIZE = "medium"
COMPUTE_TYPE = "int8"
CHUNK_TARGET_S = 20.0  # 10-30 s chunks: one Whisper window each
CHUNK_MIN_S = 5.0
SKIP_PAUSE_S = 2.0  # silences at least this long are not transcribed
PAD_S = 0.2  # speech kept on each side of a skipped silence
MIN_WPS = 1.0  # fewer words per second of speech than this: retry the chunk
MAX_WPS = 6.0  # more than this: a repetition loop, not speech
LONG_PAUSE_S = 1.0  # words inside a pause at least this long are hallucinations
EDGE_S = 0.15  # ...unless they touch its edges (pause edges are approximate)
CACHE_VERSION = (
    3  # 2: repetition loops dropped, sparse chunks retried; 3: per-chunk seed (unseeded never mixed in)
)


class _WhisperWord(Protocol):
    start: float
    end: float
    word: str
    probability: float


class _Segment(Protocol):
    words: Sequence[_WhisperWord] | None


class WhisperLike(Protocol):
    def transcribe(self, audio: np.ndarray, **kwargs: Any) -> tuple[Iterable[_Segment], Any]: ...


@dataclass(frozen=True)
class WhisperSettings:
    model_size: str = MODEL_SIZE
    compute_type: str = COMPUTE_TYPE
    language: str = "hi"
    beam_size: int = 5
    best_of: int = 1
    temperatures: tuple[float, ...] = (0.0, 0.2, 0.4)
    cpu_threads: int = 0  # 0 = all cores

    @property
    def label(self) -> str:
        temps = "/".join(f"{t:g}" for t in self.temperatures)
        return (f"faster-whisper {self.model_size} {self.compute_type} beam{self.beam_size} "
                f"best_of{self.best_of} t{temps} unprompted")  # fmt: skip

    def kwargs(self) -> dict[str, Any]:
        return {
            "language": self.language,
            "beam_size": self.beam_size,
            "best_of": self.best_of,
            "temperature": list(self.temperatures),
            "word_timestamps": True,
            "vad_filter": False,
            "condition_on_previous_text": False,
            "initial_prompt": None,  # never prompt (see module docstring)
        }


def load_model(
    settings: WhisperSettings, download_root: str | Path | None = None, *, verify: bool = True
) -> WhisperLike:
    """Load Whisper on CPU.

    ``download_root`` holding ``model.bin`` (the library bucket's mounted copy, see
    ``shree_media.models.model_dir("whisper-medium")``) is loaded directly, after its files are
    checked against the pinned SHA-256s (``verify``); otherwise it is the Hugging Face hub cache that
    ``settings.model_size`` is fetched into (laptop runs).
    """
    from faster_whisper import WhisperModel  # optional extra: shree-media[whisper]

    local = download_root is not None and (Path(download_root) / "model.bin").is_file()
    if local and verify:
        from shree_media.models import verify as verify_model

        verify_model("whisper-medium", str(download_root))
    model: WhisperLike = WhisperModel(
        str(download_root) if local else settings.model_size,
        device="cpu",
        compute_type=settings.compute_type,
        cpu_threads=settings.cpu_threads,
        download_root=None if download_root is None or local else str(download_root),
    )
    return model


def speech_spans(
    duration: float, pauses: Sequence[tuple[float, float]], *, skip: float = SKIP_PAUSE_S, pad: float = PAD_S
) -> list[tuple[float, float]]:
    """[0, duration] minus every pause of at least ``skip`` seconds (kept ``pad`` on each side)."""
    spans: list[tuple[float, float]] = []
    pos = 0.0
    for a, b in sorted(pauses):
        if b - a < skip:
            continue
        if a + pad > pos:
            spans.append((pos, a + pad))
        pos = max(pos, b - pad)
    if duration > pos:
        spans.append((pos, duration))
    return [(round(a, 3), round(b, 3)) for a, b in spans if b - a > 0.05]


def _split(
    a: float, b: float, mids: Sequence[float], target: float, min_len: float
) -> list[tuple[float, float]]:
    cuts: list[float] = []
    pos = a
    while b - pos > target * 1.5:  # the last piece is 0.5-1.5 x target long
        want = pos + target
        options = [m for m in mids if pos + min_len < m < b - min_len and abs(m - want) <= target / 2]
        cut = min(options, key=lambda m: abs(m - want)) if options else want
        cuts.append(cut)
        pos = cut
    edges = [a, *cuts, b]
    return list(pairwise(edges))


def plan_chunks(
    duration: float,
    pauses: Sequence[tuple[float, float]],
    *,
    target: float = CHUNK_TARGET_S,
    min_len: float = CHUNK_MIN_S,
    skip: float = SKIP_PAUSE_S,
) -> list[tuple[float, float]]:
    """Speech spans (long silences removed), each split about every ``target`` s at pause middles."""
    mids = [(a + b) / 2 for a, b in pauses]
    out: list[tuple[float, float]] = []
    for a, b in speech_spans(duration, pauses, skip=skip):
        out += _split(a, b, mids, target, min_len)
    return [(round(a, 3), round(b, 3)) for a, b in out if b - a >= 0.5]  # no slivers


def drop_words_in_pauses(
    words: list[AsrWord], pauses: Sequence[tuple[float, float]], *, long_pause: float = LONG_PAUSE_S
) -> tuple[list[AsrWord], int]:
    long = [(a + EDGE_S, b - EDGE_S) for a, b in pauses if b - a >= long_pause]
    kept = [w for w in words if not any(a <= (w.start + w.end) / 2 <= b for a, b in long)]
    return kept, len(words) - len(kept)


def _speech_seconds(a: float, b: float, pauses: Sequence[tuple[float, float]]) -> float:
    return (b - a) - sum(max(0.0, min(q, b) - max(p, a)) for p, q in pauses)


def chunk_seed(start: float, end: float) -> int:
    """The chunk's random seed: from its own boundaries only, so whichever process decodes it, in
    whatever order, draws the same numbers."""
    return int(hashlib.sha256(f"{start:.3f}_{end:.3f}".encode()).hexdigest()[:8], 16) & 0x7FFFFFFF


def seed_rng(seed: int) -> None:
    """Seed CTranslate2's generator (the one faster-whisper samples from at temperature > 0)."""
    import ctranslate2  # optional extra: shree-media[whisper]

    ctranslate2.set_random_seed(seed)


def _chunk_words(
    model: WhisperLike,
    audio: np.ndarray,
    start: float,
    settings: WhisperSettings,
    speech_s: float,
    stats: dict[str, Any] | None = None,
    seed: int = 0,
) -> list[AsrWord]:
    got = _decode(model, audio, start, settings.kwargs(), seed, stats)
    if speech_s >= 5.0 and len(got) < MIN_WPS * speech_s:
        if stats is not None:
            stats["retried"] = True
        retry = _decode(model, audio, start, {**settings.kwargs(), "temperature": [0.0]}, seed)
        if len(got) < len(retry) <= MAX_WPS * speech_s:
            got = retry
    return got


def drop_repeats(words: list[AsrWord], run: int = 3) -> list[AsrWord]:
    """Remove runs of ``run`` or more identical consecutive words (Whisper repetition loops)."""
    out: list[AsrWord] = []
    k = 0
    while k < len(words):
        m = k
        key = words[k].text.strip(".,!?।").lower()
        while m + 1 < len(words) and words[m + 1].text.strip(".,!?।").lower() == key:
            m += 1
        if m - k + 1 < run:
            out += words[k : m + 1]
        k = m + 1
    return out


def _decode(model: WhisperLike, audio: np.ndarray, start: float, kwargs: dict[str, Any], seed: int,
            stats: dict[str, Any] | None = None) -> list[AsrWord]:  # fmt: skip
    seed_rng(seed)  # right before the decode: nothing else may draw in between (one decode at a time)
    segments, _ = model.transcribe(audio, **kwargs)
    out: list[AsrWord] = []
    fallback = 0
    for seg in segments:
        fallback += 1 if (getattr(seg, "temperature", 0.0) or 0.0) > 0 else 0
        for w in seg.words or []:
            text = w.word.strip()
            if text:
                out.append(
                    AsrWord(
                        text=text,
                        start=round(start + max(0.0, w.start), 3),
                        end=round(start + max(w.start, w.end), 3),
                        probability=round(min(1.0, max(0.0, w.probability)), 4),
                    )
                )
    if stats is not None:
        stats["fallback_segments"] = fallback  # segments decoded by sampling (temperature > 0)
    return drop_repeats(out)


def _write_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)  # a chunk file is either complete or absent


def shard_indices(n_chunks: int, task_index: int, task_count: int) -> list[int]:
    """The chunks one of ``task_count`` parallel tasks decodes: every ``task_count``-th, from its index.
    Interleaved, so every task gets a similar mix of early and late (and hard and easy) audio."""
    if not 0 <= task_index < task_count:
        raise ValueError(f"task {task_index} of {task_count}")
    return list(range(task_index, n_chunks, task_count))


def _cache_file(cache: Path, i: int, a: float, b: float) -> Path:
    return cache / f"whisper_{i:03d}_{a:.3f}_{b:.3f}.json"


def _cached(f: Path, settings: WhisperSettings) -> list[AsrWord] | None:
    if not f.exists():
        return None
    data = json.loads(f.read_text(encoding="utf-8"))
    if data.get("v") != CACHE_VERSION or data.get("settings") != settings.label:
        return None
    return [AsrWord.model_validate(w) for w in data["words"]]


def decode_chunks(
    x: np.ndarray,
    pauses: Sequence[tuple[float, float]],
    *,
    cache_dir: str | Path,
    settings: WhisperSettings | None = None,
    model_factory: Callable[[WhisperSettings], WhisperLike] = load_model,
    only: Collection[int] | None = None,
    log: Callable[[str], None] = lambda m: None,
    timings: list[dict[str, Any]] | None = None,
) -> dict[int, list[AsrWord]]:
    """Decode the chunks of the 16 kHz samples ``x`` that are not cached yet (``only``: just these chunk
    indices), caching each as it finishes. Returns the words of every chunk it has (cached or decoded).
    ``timings`` collects one record per decoded chunk (seconds, words, retried) and the model load."""
    settings = settings or WhisperSettings()
    sr = ANALYSIS_RATE
    cache = Path(cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    model: WhisperLike | None = None
    chunks = plan_chunks(len(x) / sr, pauses)
    got: dict[int, list[AsrWord]] = {}
    for i, (a, b) in enumerate(chunks):
        f = _cache_file(cache, i, a, b)
        cached = _cached(f, settings)
        if cached is not None:
            got[i] = cached
            log(f"chunk {i + 1}/{len(chunks)} {a:.0f}-{b:.0f} s: cached")
            continue
        if only is not None and i not in only:
            continue
        if model is None:  # loaded only if something is left to do
            t0 = time.monotonic()
            model = model_factory(settings)
            if timings is not None:
                timings.append({"step": "model_load", "seconds": round(time.monotonic() - t0, 3)})
        t0 = time.monotonic()
        stats: dict[str, Any] = {"retried": False}
        seed = chunk_seed(a, b)
        words = _chunk_words(
            model, x[int(a * sr) : int(b * sr)], a, settings, _speech_seconds(a, b, pauses), stats, seed
        )
        seconds = time.monotonic() - t0
        _write_atomic(f, {"v": CACHE_VERSION, "settings": settings.label, "seed": seed,
                          "words": [w.model_dump() for w in words]})  # fmt: skip
        got[i] = words
        if timings is not None:
            timings.append({"step": "chunk", "index": i, "start": a, "end": b, "seconds": round(seconds, 3),
                            "words": len(words), "retried": stats["retried"], "seed": seed,
                            "fallback_segments": stats.get("fallback_segments", 0)})  # fmt: skip
        log(f"chunk {i + 1}/{len(chunks)} {a:.0f}-{b:.0f} s: {len(words)} words, {seconds:.1f} s"
            + (" (sparse: retried at t=0)" if stats["retried"] else ""))  # fmt: skip
    return got


def transcribe_words(
    wav: str | Path,
    pauses: Sequence[tuple[float, float]],
    *,
    video_id: str,
    source_sha256: str,
    cache_dir: str | Path,
    settings: WhisperSettings | None = None,
    model_factory: Callable[[WhisperSettings], WhisperLike] = load_model,
    log: Callable[[str], None] = lambda m: None,
    timings: list[dict[str, Any]] | None = None,
) -> AsrTranscript:
    """Transcribe the 16 kHz analysis WAV chunk by chunk, resuming from ``cache_dir``."""
    settings = settings or WhisperSettings()
    x, sr = load_wav(wav)
    if sr != ANALYSIS_RATE:
        raise ValueError(f"{wav}: expected {ANALYSIS_RATE} Hz, got {sr}")
    got = decode_chunks(x, pauses, cache_dir=cache_dir, settings=settings, model_factory=model_factory,
                        log=log, timings=timings)  # fmt: skip
    n = len(plan_chunks(len(x) / sr, pauses))
    if len(got) != n:  # cannot happen without ``only``; a guard against a half-assembled timeline
        raise RuntimeError(f"{n - len(got)} of {n} Whisper chunks missing")
    words: list[AsrWord] = [w for i in range(n) for w in got[i]]
    kept, dropped = drop_words_in_pauses(words, pauses)
    if dropped:
        log(f"dropped {dropped} words placed inside long silences")
    return AsrTranscript(
        videoId=video_id,
        sourceSha256=source_sha256,
        provider="faster-whisper",
        provider_id=settings.label,
        language=settings.language,
        reused=False,
        charged_usd=0.0,
        words=kept,
    )
