import json
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from shree_contracts.analysis import AsrWord
from shree_media.models import ModelIntegrityError
from shree_media.whisper import (
    WhisperSettings,
    drop_repeats,
    drop_words_in_pauses,
    load_model,
    plan_chunks,
    speech_spans,
    transcribe_words,
)

VID = "fd8bc9bdad744be4b90b29f5220e784a"
SHA = "a" * 64


@dataclass
class W:
    start: float
    end: float
    word: str
    probability: float = 0.9


@dataclass
class Seg:
    words: list[W]


class FakeModel:
    """Says one word per second of audio it is given, at chunk-relative times."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, dict[str, Any]]] = []

    def transcribe(self, audio: np.ndarray, **kw: Any) -> tuple[list[Seg], None]:
        self.calls.append((len(audio), kw))
        n = len(audio) // 16_000
        return [Seg([W(i + 0.2, i + 0.7, f" w{i}") for i in range(n)])], None


def wav(path: Path, seconds: int) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16_000)
        w.writeframes(np.zeros(seconds * 16_000, np.int16).tobytes())
    return path


def test_chunks_cut_at_pause_middles() -> None:
    pauses = [(290.0, 291.0), (310.0, 310.4), (598.0, 599.5)]
    kw = {"target": 300.0, "min_len": 60.0}
    assert plan_chunks(900.0, pauses, **kw) == [(0.0, 290.5), (290.5, 598.75), (598.75, 900.0)]
    assert plan_chunks(200.0, pauses, **kw) == [(0.0, 200.0)]  # short file: one chunk
    assert plan_chunks(700.0, [], **kw) == [(0.0, 300.0), (300.0, 700.0)]  # no pauses: fixed cut


def test_long_silences_are_not_transcribed() -> None:
    # Gemini-like: intro, a 31.7 s card-shuffling silence, a short 0.5 s pause
    pauses = [(103.7, 135.4), (150.0, 150.5)]
    assert speech_spans(200.0, pauses) == [(0.0, 103.9), (135.2, 200.0)]
    chunks = plan_chunks(200.0, pauses)
    assert not any(a < 120 < b for a, b in chunks)  # nothing of the silence is sent
    assert chunks[0][0] == 0.0 and chunks[-1][1] == 200.0
    assert all(b - a <= 30.0 for a, b in chunks)  # one Whisper window each


def test_words_inside_long_silences_are_dropped() -> None:
    words = [
        AsrWord(text=t, start=s, end=e) for t, s, e in [("a", 1, 1.4), ("ghost", 12, 12.5), ("b", 20.0, 20.3)]
    ]
    kept, dropped = drop_words_in_pauses(words, [(10.0, 15.0), (19.9, 20.5)])  # 2nd pause < 1 s: ignored
    assert [w.text for w in kept] == ["a", "b"] and dropped == 1


def test_unprompted_settings() -> None:
    kw = WhisperSettings().kwargs()
    assert kw["initial_prompt"] is None and kw["vad_filter"] is False
    assert kw["word_timestamps"] and not kw["condition_on_previous_text"]
    assert kw["best_of"] == 1 and kw["temperature"] == [0.0, 0.2, 0.4]


def test_no_sliver_chunks() -> None:
    # Gemini: the end card leaves 0.07 s of "speech" after the last long pause
    chunks = plan_chunks(855.067, [(852.62, 855.075)])
    assert chunks[-1][1] == 852.82
    assert all(b - a >= 0.5 for a, b in chunks)


def test_transcribe_offsets_and_resumes(tmp_path: Path) -> None:
    audio = wav(tmp_path / "a16.wav", 700)
    pauses = [(299.5, 300.5)]
    cache = tmp_path / "cache"
    model = FakeModel()
    r = transcribe_words(audio, pauses, video_id=VID, source_sha256=SHA, cache_dir=cache,
                         model_factory=lambda s: model)  # fmt: skip
    chunks = plan_chunks(700.0, pauses)
    assert 300.0 in {b for _, b in chunks}  # the cut near 300 s is at the pause middle
    assert [n for n, _ in model.calls] == [round((b - a) * 16_000) for a, b in chunks]
    assert r.provider_id == "faster-whisper medium int8 beam5 best_of1 t0/0.2/0.4 unprompted"
    assert r.charged_usd == 0
    assert r.words[0].text == "w0" and (r.words[0].start, r.words[0].end) == (0.2, 0.7)
    after = next(w for w in r.words if w.start >= 300)
    assert (after.text, after.start) == ("w0", 300.2)  # chunk times shifted onto the recording
    assert len(r.words) == 700  # nothing sits deep inside the 1 s pause (its edges are tolerated)

    # second run: everything cached, the model is never even loaded
    def no_model(s: WhisperSettings) -> FakeModel:
        raise AssertionError("model loaded although all chunks are cached")

    again = transcribe_words(
        audio, pauses, video_id=VID, source_sha256=SHA, cache_dir=cache, model_factory=no_model
    )
    assert again.words == r.words

    # a run stopped before chunk 2 finished: only chunk 2 is redone
    files = sorted(cache.glob("whisper_*.json"))
    files[1].unlink()
    model2 = FakeModel()
    transcribe_words(
        audio, pauses, video_id=VID, source_sha256=SHA, cache_dir=cache, model_factory=lambda s: model2
    )
    a, b = chunks[1]
    assert [n for n, _ in model2.calls] == [round((b - a) * 16_000)]


def test_cache_from_other_settings_is_ignored(tmp_path: Path) -> None:
    audio = wav(tmp_path / "a16.wav", 30)
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "whisper_000_0.000_30.000.json").write_text(
        json.dumps({"v": 1, "settings": "small", "words": []}), encoding="utf-8"
    )
    model = FakeModel()
    r = transcribe_words(
        audio, [], video_id=VID, source_sha256=SHA, cache_dir=cache, model_factory=lambda s: model
    )
    assert len(model.calls) == 1 and len(r.words) == 30


def test_rejects_wrong_sample_rate(tmp_path: Path) -> None:
    p = tmp_path / "x.wav"
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(48_000)
        w.writeframes(b"\0\0" * 48_000)
    with pytest.raises(ValueError, match="16000"):
        transcribe_words(
            p, [], video_id=VID, source_sha256=SHA, cache_dir=tmp_path, model_factory=lambda s: FakeModel()
        )


class Flaky(FakeModel):
    """First call per chunk returns almost nothing (an unlucky temperature sample)."""

    def transcribe(self, audio: np.ndarray, **kw: Any) -> tuple[list[Seg], None]:
        segs, _ = super().transcribe(audio, **kw)
        if kw["temperature"] != [0.0]:
            return [Seg(segs[0].words[:1])], None
        return segs, None


def test_sparse_chunk_is_retried_deterministically(tmp_path: Path) -> None:
    audio = wav(tmp_path / "a16.wav", 20)
    model = Flaky()
    r = transcribe_words(
        audio, [], video_id=VID, source_sha256=SHA, cache_dir=tmp_path / "c", model_factory=lambda s: model
    )
    assert [kw["temperature"] for _, kw in model.calls] == [[0.0, 0.2, 0.4], [0.0]]
    assert len(r.words) == 20


class Looping(FakeModel):
    def transcribe(self, audio: np.ndarray, **kw: Any) -> tuple[list[Seg], None]:
        if kw["temperature"] != [0.0]:
            return [Seg([W(0.1, 0.2, "x")])], None
        return [Seg([W(k * 0.01, k * 0.01 + 0.005, "ha") for k in range(1500)])], None


def test_repetition_loop_on_retry_is_rejected(tmp_path: Path) -> None:
    audio = wav(tmp_path / "a16.wav", 20)
    r = transcribe_words(audio, [], video_id=VID, source_sha256=SHA, cache_dir=tmp_path / "c",
                         model_factory=lambda s: Looping())  # fmt: skip
    assert [w.text for w in r.words] == ["x"]


def test_repetition_loops_dropped() -> None:
    w = [
        AsrWord(text=t, start=k, end=k + 0.5)
        for k, t in enumerate(["मेरा", "आपका", "आपका", "आपका", "आपका", "नाम", "नाम", "है"])
    ]
    assert [x.text for x in drop_repeats(w)] == ["मेरा", "नाम", "नाम", "है"]


def test_load_model_uses_a_baked_in_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The image bakes the converted model in a plain folder: load it from there, not from the hub."""
    import sys
    import types

    calls: list[tuple[str, dict[str, Any]]] = []

    class WhisperModel:
        def __init__(self, name: str, **kw: Any) -> None:
            calls.append((name, kw))

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=WhisperModel))
    (tmp_path / "model.bin").write_bytes(b"")
    with pytest.raises(ModelIntegrityError, match="not the pinned one"):  # checked before loading
        load_model(WhisperSettings(), tmp_path)
    assert calls == []
    load_model(WhisperSettings(), tmp_path, verify=False)
    assert calls[-1][0] == str(tmp_path) and calls[-1][1]["download_root"] is None
    load_model(WhisperSettings(), tmp_path / "hub-cache")
    assert calls[-1][0] == "medium" and calls[-1][1]["download_root"] == str(tmp_path / "hub-cache")
    assert calls[-1][1]["compute_type"] == "int8"


# ---- parallel Whisper (#90) ------------------------------------------------------------------------


class ContentModel:
    """Words that depend on the samples it gets (so a chunk decoded in the wrong place would show)."""

    def __init__(self) -> None:
        self.calls = 0

    def transcribe(self, audio: np.ndarray, **kw: Any) -> tuple[list[Seg], None]:
        self.calls += 1
        n = max(1, len(audio) // 16_000)
        tag = int(np.abs(audio[::997]).sum() * 1000) % 100_003
        return [Seg([W(i + 0.21, i + 0.73, f" c{tag}_{i}", 0.8123) for i in range(n)])], None


def noisy_wav(path: Path, seconds: int) -> Path:
    rng = np.random.default_rng(7)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16_000)
        w.writeframes((rng.standard_normal(seconds * 16_000) * 3000).astype(np.int16).tobytes())
    return path


def test_shards_cover_every_chunk_once() -> None:
    from shree_media.whisper import shard_indices

    for n in (0, 1, 5, 43):
        for count in (1, 2, 4, 7):
            parts = [shard_indices(n, i, count) for i in range(count)]
            assert sorted(i for p in parts for i in p) == list(range(n))
    assert shard_indices(10, 1, 4) == [1, 5, 9]
    with pytest.raises(ValueError):
        shard_indices(10, 4, 4)


@pytest.mark.parametrize("tasks", [2, 3, 4])
def test_sharded_decoding_gives_byte_identical_words(tmp_path: Path, tasks: int) -> None:
    from shree_media.audio import load_wav
    from shree_media.whisper import decode_chunks, shard_indices

    audio = noisy_wav(tmp_path / "a16.wav", 200)
    pauses = [(40.0, 40.4), (61.0, 64.5), (99.8, 100.3), (150.0, 150.25)]
    single = transcribe_words(audio, pauses, video_id=VID, source_sha256=SHA, cache_dir=tmp_path / "single",
                              model_factory=lambda s: ContentModel())  # fmt: skip

    # N tasks, each with its own disk, decode their share; the shared cache is their union
    x, _ = load_wav(audio)
    n = len(plan_chunks(200.0, pauses))
    shared = tmp_path / "shared"
    shared.mkdir()
    for i in range(tasks):
        own = tmp_path / f"task{i}"
        timings: list[dict[str, Any]] = []
        decode_chunks(x, pauses, cache_dir=own, model_factory=lambda s: ContentModel(),
                      only=shard_indices(n, i, tasks), timings=timings)  # fmt: skip
        assert [t["index"] for t in timings if t["step"] == "chunk"] == shard_indices(n, i, tasks)
        for f in own.glob("whisper_*.json"):
            (shared / f.name).write_bytes(f.read_bytes())

    def no_model(s: WhisperSettings) -> ContentModel:
        raise AssertionError("the final run decoded a chunk the tasks had already done")

    merged = transcribe_words(
        audio, pauses, video_id=VID, source_sha256=SHA, cache_dir=shared, model_factory=no_model
    )
    assert merged.model_dump_json(indent=2) == single.model_dump_json(indent=2)  # byte-identical whisper.json


def test_the_final_run_decodes_what_a_failed_task_left(tmp_path: Path) -> None:
    from shree_media.audio import load_wav
    from shree_media.whisper import decode_chunks, shard_indices

    audio = noisy_wav(tmp_path / "a16.wav", 120)
    pauses = [(50.0, 50.5)]
    x, _ = load_wav(audio)
    n = len(plan_chunks(120.0, pauses))
    cache = tmp_path / "c"
    decode_chunks(
        x, pauses, cache_dir=cache, model_factory=lambda s: ContentModel(), only=shard_indices(n, 0, 2)
    )
    timings: list[dict[str, Any]] = []  # task 1 never finished
    r = transcribe_words(audio, pauses, video_id=VID, source_sha256=SHA, cache_dir=cache,
                         model_factory=lambda s: ContentModel(), timings=timings)  # fmt: skip
    assert [t["index"] for t in timings if t["step"] == "chunk"] == shard_indices(n, 1, 2)
    ref = transcribe_words(audio, pauses, video_id=VID, source_sha256=SHA, cache_dir=tmp_path / "ref",
                           model_factory=lambda s: ContentModel())  # fmt: skip
    assert r.words == ref.words


def test_chunk_timings_are_recorded(tmp_path: Path) -> None:
    audio = wav(tmp_path / "a16.wav", 60)
    timings: list[dict[str, Any]] = []
    transcribe_words(audio, [], video_id=VID, source_sha256=SHA, cache_dir=tmp_path / "c",
                     model_factory=lambda s: FakeModel(), timings=timings)  # fmt: skip
    assert timings[0]["step"] == "model_load"
    chunks = [t for t in timings if t["step"] == "chunk"]
    assert len(chunks) == len(plan_chunks(60.0, [])) and all(t["seconds"] >= 0 for t in chunks)
    assert {"index", "start", "end", "words", "retried"} <= set(chunks[0])


# ---- per-chunk seed (Dec 28, 2026: the Gemini 1-vs-4-task parity differed) ------------------------


class Generator:
    """Stands in for CTranslate2's process-wide random generator."""

    def __init__(self, state: int) -> None:
        import random

        self.rng = random.Random(state)

    def seed(self, seed: int) -> None:
        import random

        self.rng = random.Random(seed)


@dataclass
class SSeg:
    words: list[W]
    temperature: float


class SamplingModel:
    """Like Whisper's temperature fallback: what it says depends on the generator's draws."""

    def __init__(self, gen: Generator) -> None:
        self.gen = gen

    def transcribe(self, audio: np.ndarray, **kw: Any) -> tuple[list[SSeg], None]:
        n = max(1, len(audio) // 16_000)
        sampled = kw["temperature"] != [0.0]
        words = [W(i + 0.2 + (self.gen.rng.random() / 10 if sampled else 0), i + 0.7,
                   f" s{self.gen.rng.randrange(1000) if sampled else 0}_{i}") for i in range(n)]  # fmt: skip
        return [SSeg(words, 0.2 if sampled else 0.0)], None


def _parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seeded: bool, tasks: int = 4) -> tuple[str, str]:
    """whisper.json from one process vs from ``tasks`` processes (each with its own generator state)."""
    import shree_media.whisper as wh
    from shree_media.audio import load_wav

    audio = noisy_wav(tmp_path / "a16.wav", 200)
    pauses = [(40.0, 40.4), (61.0, 64.5), (99.8, 100.3), (150.0, 150.25)]
    current: list[Generator] = []
    monkeypatch.setattr(wh, "seed_rng", (lambda s: current[0].seed(s)) if seeded else (lambda s: None))

    current[:] = [Generator(12345)]
    single = transcribe_words(audio, pauses, video_id=VID, source_sha256=SHA, cache_dir=tmp_path / "single",
                              model_factory=lambda s: SamplingModel(current[0]))  # fmt: skip
    x, _ = load_wav(audio)
    n = len(plan_chunks(200.0, pauses))
    shared = tmp_path / "shared"
    shared.mkdir()
    for i in range(tasks):
        current[:] = [Generator(1000 + i)]  # a fresh process: another generator state
        own = tmp_path / f"task{i}"
        wh.decode_chunks(x, pauses, cache_dir=own, model_factory=lambda s: SamplingModel(current[0]),
                         only=wh.shard_indices(n, i, tasks))  # fmt: skip
        for f in own.glob("whisper_*.json"):
            (shared / f.name).write_bytes(f.read_bytes())
    merged = transcribe_words(audio, pauses, video_id=VID, source_sha256=SHA, cache_dir=shared,
                              model_factory=lambda s: SamplingModel(current[0]))  # fmt: skip
    return single.model_dump_json(indent=2), merged.model_dump_json(indent=2)


def test_sampled_chunks_are_byte_identical_across_processes_with_the_per_chunk_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    single, merged = _parity(tmp_path, monkeypatch, seeded=True)
    assert merged == single


def test_without_the_seed_the_same_chunks_differ(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The failure the Gemini parity showed: the test above would catch it."""
    single, merged = _parity(tmp_path, monkeypatch, seeded=False)
    assert merged != single


def test_chunk_seed_depends_only_on_the_chunk_and_is_set_before_every_decode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shree_media.whisper as wh

    assert wh.chunk_seed(12.5, 33.25) == wh.chunk_seed(12.5, 33.25) != wh.chunk_seed(12.5, 33.251)
    assert 0 <= wh.chunk_seed(0, 1) < 2**31
    seen: list[int] = []
    monkeypatch.setattr(wh, "seed_rng", seen.append)
    audio = wav(tmp_path / "a16.wav", 60)
    timings: list[dict[str, Any]] = []
    transcribe_words(audio, [], video_id=VID, source_sha256=SHA, cache_dir=tmp_path / "c",
                     model_factory=lambda s: FakeModel(), timings=timings)  # fmt: skip
    chunks = [t for t in timings if t["step"] == "chunk"]
    assert seen == [wh.chunk_seed(t["start"], t["end"]) for t in chunks]  # one per decode, in order
    assert all("fallback_segments" in t and t["seed"] == wh.chunk_seed(t["start"], t["end"]) for t in chunks)
    f = next((tmp_path / "c").glob("whisper_000_*.json"))
    assert json.loads(f.read_text())["v"] == 3


def test_an_unseeded_cache_is_never_reused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Caches written before the seed (version 2) are decoded again, never mixed with seeded chunks."""
    import shree_media.whisper as wh

    monkeypatch.setattr(wh, "seed_rng", lambda s: None)
    audio = wav(tmp_path / "a16.wav", 30)
    cache = tmp_path / "c"
    transcribe_words(
        audio, [], video_id=VID, source_sha256=SHA, cache_dir=cache, model_factory=lambda s: FakeModel()
    )
    for f in cache.glob("whisper_*.json"):
        d = json.loads(f.read_text())
        f.write_text(json.dumps({**d, "v": 2, "words": []}))
    model = FakeModel()
    transcribe_words(
        audio, [], video_id=VID, source_sha256=SHA, cache_dir=cache, model_factory=lambda s: model
    )
    assert len(model.calls) == len(list(cache.glob("whisper_*.json")))
