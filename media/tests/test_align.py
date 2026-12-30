from itertools import pairwise

import pytest
from shree_contracts import AsrTranscript
from shree_contracts.analysis import WordSource
from shree_media.align import Anchor, align, best_chain, normalise, similarity, spread

VID = "fd8bc9bdad744be4b90b29f5220e784a"
SHA = "b" * 64
TEXT = [
    "नमस्ते",
    "दोस्तों",
    "आज",
    "हम",
    "मिथुन",
    "राशि",
    "के",
    "लिए",
    "जनवरी",
    "महीने",
    "का",
    "टैरो",
    "रीडिंग",
    "देखेंगे",
    "करियर",
    "फाइनेंस",
    "रिलेशनशिप",
    "हेल्थ",
    "सब",
    "कुछ",
    "जानेंगे",
    "तो",
    "चलिए",
    "शुरू",
    "करते",
    "हैं",
]


def transcript(words: list[tuple[str, float, float]], provider: str = "transcribe.so") -> AsrTranscript:
    ws = [{"text": t, "start": s, "end": e} for t, s, e in words]
    return AsrTranscript(
        videoId=VID,
        sourceSha256=SHA,
        provider=provider,
        provider_id="1",
        language="hi",
        reused=False,
        words=ws,
    )


def truth() -> list[tuple[str, float, float]]:
    """True times: 0.4 s per word from 10 s, with a 3 s pause after word 10."""
    out, t = [], 10.0
    for k, w in enumerate(TEXT):
        out.append((w, round(t, 3), round(t + 0.35, 3)))
        t += 0.4 + (3.0 if k == 10 else 0.0)
    return out


PAUSES = [(14.35, 17.4)]


def test_normalise_and_similarity() -> None:
    assert normalise("ज़िंदगी,") == normalise("जिंदगी")  # nukta, punctuation
    assert normalise("हाँ") == normalise("हां")  # chandrabindu vs anusvara
    assert similarity("बिजनेसमैन", "बिस्नेस्मान") < 0.75 < similarity("रिलेशनशिप", "रिलेशनशीप")
    assert similarity("है", "हैं") == 0.0  # short words must match exactly


def test_best_chain_is_monotonic_and_heaviest() -> None:
    ij_w = [(0, 0, 1.0), (1, 5, 0.9), (1, 1, 0.8), (2, 2, 1.0), (3, 1, 1.0)]
    pairs = [Anchor(i, j, 0, 1, w) for i, j, w in ij_w]
    chain = best_chain(pairs)
    assert [(a.i, a.j) for a in chain] == [(0, 0), (1, 1), (2, 2)]


def test_drifting_transcript_takes_whisper_times() -> None:
    t = truth()
    drifted = [
        (w, s + (20.0 if k >= 8 else 0.0), e + (20.0 if k >= 8 else 0.0)) for k, (w, s, e) in enumerate(t)
    ]
    words = align(transcript(drifted), transcript(t, "faster-whisper"), PAUSES, duration=60)
    assert [(w.start, w.end) for w in words.words] == [(s, e) for _, s, e in t]
    assert all(w.source is WordSource.WHISPER for w in words.words)


def test_words_whisper_missed_are_spread_between_anchors_outside_pauses() -> None:
    t = truth()
    keep = {0, 1, 5, 9, 10, 14, 18, 22, 23}  # Whisper only heard these
    heard = transcript([x for k, x in enumerate(t) if k in keep], "faster-whisper")
    words = align(transcript([(w, s + 7, e + 7) for w, s, e in t]), heard, PAUSES, duration=60)
    ws = words.words
    assert [k for k, w in enumerate(ws) if w.source is WordSource.WHISPER] == sorted(keep)
    for w in ws:
        assert not (PAUSES[0][0] + 0.01 < (w.start + w.end) / 2 < PAUSES[0][1] - 0.01), w
    for k, w in enumerate(ws):  # everything stays in its true neighbourhood
        assert abs(w.start - t[k][1]) < 1.0, (k, w)


def test_forced_anchor_wins() -> None:
    t = truth()
    words = align(
        transcript(t), transcript(t, "faster-whisper"), PAUSES, duration=60, forced=[(3, 11.0, 11.3)]
    )
    assert (words.words[3].start, words.words[3].source) == (11.0, WordSource.ANCHOR)
    assert all(a.end <= b.start for a, b in pairwise(words.words))


def test_no_matches_keeps_transcript_times() -> None:
    t = truth()
    words = align(transcript(t), transcript([("xyzzy", 1.0, 1.2)], "faster-whisper"), [], duration=60)
    assert [round(w.start, 3) for w in words.words][:3] == [t[0][1], t[1][1], t[2][1]]


def test_spread_skips_pauses_and_squeezes() -> None:
    slots = spread(["क", "ख", "ग", "घ"], 0.0, 4.0, [(1.0, 3.0)])
    assert all(not (1.0 < (s + e) / 2 < 3.0) for s, e in slots)
    tiny = spread(["a", "b", "c"], 5.0, 5.03, [])
    assert all(a[1] <= b[0] + 1e-9 for a, b in pairwise(tiny))


def test_rejects_other_recording() -> None:
    other = transcript(truth(), "faster-whisper").model_copy(update={"sourceSha256": "c" * 64})
    with pytest.raises(ValueError, match="different recordings"):
        align(transcript(truth()), other, [], duration=60)


# ---- cloud timing guards (Dec 30, 2026): a Whisper word stretched over speech it skipped ----

_C = "कखगघचछजझटठडढतथदधनपफबभमयरलवशसह"
_V = "ािीुूेैोौ"
LONG_TEXT = [f"{_C[k % len(_C)]}{_V[k % len(_V)]}{_C[(k * 7 + 3) % len(_C)]}न" for k in range(40)]


def long_truth() -> list[tuple[str, float, float]]:
    """40 words, 0.4 s each from 10 s; a 3 s card-drawing pause after word 32."""
    out, t = [], 10.0
    for k, w in enumerate(LONG_TEXT):
        out.append((w, round(t, 3), round(t + 0.35, 3)))
        t += 0.4 + (3.0 if k == 32 else 0.0)
    return out


LONG_PAUSES = [(23.15, 26.0)]  # the detector leaves a sliver of "speech" before word 33 (as at 526.47 s)


def stretched_whisper() -> AsrTranscript:
    """Whisper skipped words 13-32 and stretched word 12 over them (as on the Gemini single-task run)."""
    t = long_truth()
    heard = [x for k, x in enumerate(t) if k <= 12 or k >= 33]
    w12 = heard[12]
    heard[12] = (w12[0], w12[1], t[32][2])  # 8.2 s
    return transcript(heard, "faster-whisper")


def test_laptop_profile_lets_a_stretched_word_squeeze_the_words_it_hid() -> None:
    """The defect the cloud guards fix, kept as is on the laptop profile (golden references)."""
    from shree_media.timing_qc import squeezed

    words = align(transcript(long_truth()), stretched_whisper(), LONG_PAUSES, duration=60)
    found = squeezed(words)
    assert found and found[0].start > 25.0  # the hidden words pile up after the card-drawing pause


def test_cloud_profile_places_the_hidden_words_where_she_says_them() -> None:
    from shree_media.align import CLOUD
    from shree_media.timing_qc import squeezed

    t = long_truth()
    words = align(transcript(t), stretched_whisper(), LONG_PAUSES, duration=60, profile=CLOUD)
    assert squeezed(words) == []
    for k, w in enumerate(words.words):
        assert abs(w.start - t[k][1]) < 1.0, (k, w, t[k])
    assert words.words[12].source is WordSource.REDISTRIBUTED  # the stretched word no longer anchors
    assert "cloud timing guards" in words.aligner


def test_cloud_profile_keeps_a_long_but_real_word_anchored() -> None:
    """A held word (1.6 s, longer than any she says on the Gemini reading) keeps its own anchored times."""
    from shree_media.align import CLOUD

    t = long_truth()
    held = [*t[:20], (t[20][0], t[20][1], t[20][1] + 1.6), *t[21:]]
    shifted = [
        (w, s + (1.2 if k > 20 else 0), e + (1.2 if k > 20 else 0)) for k, (w, s, e) in enumerate(held)
    ]
    words = align(transcript(t), transcript(shifted, "faster-whisper"), [], duration=60, profile=CLOUD)
    w20 = words.words[20]
    assert (w20.source, w20.start, w20.end) == (WordSource.WHISPER, t[20][1], round(t[20][1] + 1.6, 3))


def test_cloud_profile_spreads_words_after_the_last_anchor_at_a_speakable_rate() -> None:
    """transcribe.so gives a whole cue one time; after the last anchor the laptop profile stacks them."""
    from shree_media.align import CLOUD, TAIL_WPS
    from shree_media.timing_qc import squeezed

    t = long_truth()[:30]
    asr = transcript([*t[:20], *[(w, t[20][1], t[20][1]) for w, _, _ in t[20:]]])  # 10 words, one instant
    heard = transcript(t[:20], "faster-whisper")
    assert squeezed(align(asr, heard, [], duration=60))
    words = align(asr, heard, [], duration=60, profile=CLOUD)
    tail = words.words[20:]
    assert squeezed(words) == []
    assert (tail[-1].end - tail[0].start) >= len(tail) / TAIL_WPS - 1e-6
