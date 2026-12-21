"""Gemini golden check: aligned word times vs the approved v3 subtitles.

Needs the real transcripts, which are not in this public repo. Point SHREE_GOLDEN_DIR at a folder
with ``asr.json`` (transcribe.so 104907) and ``whisper.json`` (shree_media.whisper on the
recording) and ``subtitles_v3.srt``; M1-11 puts these in the golden bucket.
Measured when written: cue-start error median 0.09 s, p90 0.90 s, max 4.1 s (raw transcribe.so:
median 6.0 s, p90 30.5 s, max 54 s).
"""

import json
import os
import statistics
from difflib import SequenceMatcher
from pathlib import Path

import pytest
from shree_contracts import AsrTranscript
from shree_media.align import align, normalise

GOLDEN = os.environ.get("SHREE_GOLDEN_DIR")
pytestmark = [pytest.mark.golden, pytest.mark.skipif(not GOLDEN, reason="SHREE_GOLDEN_DIR not set")]
ROOT = Path(__file__).parents[2]
VID = "fd8bc9bdad744be4b90b29f5220e784a"


def _tc(s: str) -> float:
    h, m, rest = s.split(":")
    sec, ms = rest.split(",")
    return int(h) * 3600 + int(m) * 60 + int(sec) + int(ms) / 1000


def test_gemini_alignment_matches_approved_subtitles() -> None:
    g = Path(str(GOLDEN))
    asr = AsrTranscript.model_validate_json((g / "asr.json").read_text(encoding="utf-8"))
    wh = AsrTranscript.model_validate_json((g / "whisper.json").read_text(encoding="utf-8"))
    p = json.loads((ROOT / "media/tests/fixtures/gemini_pauses.json").read_text())["pauses"]
    words = align(asr, wh, [(x["start"], x["end"]) for x in p], duration=855.067)

    plan = json.loads((ROOT / f"contracts/tests/fixtures/{VID}/plan_v3.json").read_text())
    keep = [(k["start"], k["end"]) for k in plan["keepRanges"]]

    def to_source(e: float) -> float:
        for a, b in keep:
            if e <= b - a + 1e-6:
                return a + e
            e -= b - a
        raise ValueError(e)

    tokens: list[tuple[str, float | None]] = []
    for block in (g / "subtitles_v3.srt").read_text(encoding="utf-8-sig").strip().split("\n\n"):
        lines = block.strip().splitlines()
        start = to_source(_tc(lines[1].split(" --> ")[0]))  # subtitles are on the edited timeline
        for k, w in enumerate(" ".join(lines[2:]).split()):
            tokens.append((normalise(w), start if k == 0 else None))
    sm = SequenceMatcher(None, [t for t, _ in tokens], [normalise(w.text) for w in asr.words], autojunk=False)
    err = []
    for m in sm.get_matching_blocks():
        for d in range(m.size):
            cue = tokens[m.a + d][1]
            if cue is not None:
                err.append(abs(words.words[m.b + d].start - cue))
    err.sort()
    assert len(err) >= 300
    assert statistics.median(err) < 0.2
    assert err[int(0.9 * len(err))] < 1.5
    assert sum(e > 2.0 for e in err) <= 12
