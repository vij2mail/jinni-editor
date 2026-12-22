"""Golden check: aligned word times vs the approved v3 subtitles (Gemini and Cancer).

Needs the golden package (SHREE_GOLDEN_ROOT, see shree_evals.golden): the real transcripts are not
in this public repo. Measured when written, cue-start error:
Gemini median 0.09 s, p90 0.90 s, max 4.1 s (raw transcribe.so: median 6.0 s, p90 30.5 s, max 54 s);
Cancer median 0.29 s, p90 3.1 s, 40 of 296 cues off by > 2 s (raw transcribe.so median 11 s), with
377-447 s left out: there the approved Cancer subtitles themselves run up to 15 s late (unprompted
Whisper hears "देखोगे आप किस के पास क्या है" at 378 s, the approved cue says 392 s). Most of the
remaining misses are a Whisper hole: the 504-533 s chunk came back with no words after 517.7 s, so
the transcript words there are spread across the gap (a follow-up for shree_media.whisper).
"""

import json
import statistics
from difflib import SequenceMatcher
from pathlib import Path

import pytest
from shree_contracts import AsrTranscript
from shree_evals import golden as gold
from shree_media.align import align, normalise

pytestmark = [pytest.mark.golden, pytest.mark.skipif(gold.root() is None, reason="SHREE_GOLDEN_ROOT not set")]
ROOT = Path(__file__).parents[2]
# pauses fixture, duration, source span left out, limits (median, p90, cues off by > 2 s)
VIDEOS = {
    gold.GEMINI: ("gemini_pauses.json", 855.067, (0.0, 0.0), (0.2, 1.5, 12)),
    gold.CANCER: ("cancer_pauses.json", 869.4, (370.0, 450.0), (0.4, 4.0, 45)),
}


def _tc(s: str) -> float:
    h, m, rest = s.split(":")
    sec, ms = rest.split(",")
    return int(h) * 3600 + int(m) * 60 + int(sec) + int(ms) / 1000


@pytest.mark.parametrize("vid", VIDEOS)
def test_alignment_matches_approved_subtitles(vid: str) -> None:
    pauses_file, duration, (skip_a, skip_b), (max_median, max_p90, max_far) = VIDEOS[vid]
    asr = AsrTranscript.model_validate_json(gold.golden_file(vid, "asr.json").read_text(encoding="utf-8"))
    wh = AsrTranscript.model_validate_json(gold.golden_file(vid, "whisper.json").read_text(encoding="utf-8"))
    p = json.loads((ROOT / "media/tests/fixtures" / pauses_file).read_text(encoding="utf-8"))["pauses"]
    words = align(asr, wh, [(x["start"], x["end"]) for x in p], duration=duration)

    plan = json.loads((ROOT / f"contracts/tests/fixtures/{vid}/plan_v3.json").read_text(encoding="utf-8"))
    keep = [(k["start"], k["end"]) for k in plan["keepRanges"]]

    def to_source(e: float) -> float:
        for a, b in keep:
            if e <= b - a + 1e-6:
                return a + e
            e -= b - a
        raise ValueError(e)

    tokens: list[tuple[str, float | None]] = []
    srt = gold.golden_file(vid, "subtitles_v3.srt").read_text(encoding="utf-8-sig")
    for block in srt.strip().split("\n\n"):
        lines = block.strip().splitlines()
        start = to_source(_tc(lines[1].split(" --> ")[0]))  # subtitles are on the edited timeline
        for k, w in enumerate(" ".join(lines[2:]).split()):
            tokens.append((normalise(w), start if k == 0 else None))
    sm = SequenceMatcher(None, [t for t, _ in tokens], [normalise(w.text) for w in asr.words], autojunk=False)
    err = []
    for m in sm.get_matching_blocks():
        for d in range(m.size):
            cue = tokens[m.a + d][1]
            if cue is not None and not skip_a <= cue < skip_b:
                err.append(abs(words.words[m.b + d].start - cue))
    err.sort()
    assert len(err) >= 290
    assert statistics.median(err) < max_median
    assert err[int(0.9 * len(err))] < max_p90
    assert sum(e > 2.0 for e in err) <= max_far
