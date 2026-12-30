"""Per-run word-timing / subtitle check: holds squeezed words and unreadable subtitles, never normal
fast speech, and says where, why and what to do."""

from shree_contracts import Words
from shree_contracts.analysis import Word, WordSource
from shree_media import timing_qc as q

IDS = {"videoId": "fd8bc9bdad744be4b90b29f5220e784a", "sourceSha256": "b" * 64}


def words_at(rate_wps: float, n: int = 12, start: float = 10.0) -> Words:
    step = 1.0 / rate_wps
    ws = [Word(text=f"w{k}", start=round(start + k * step, 3), end=round(start + k * step + step * 0.9, 3),
               source=WordSource.WHISPER) for k in range(n)]  # fmt: skip
    return Words(**IDS, asr="t:1", aligner="t", words=ws)


def test_her_fastest_natural_speech_never_holds() -> None:
    """Her fastest stretch: 13.2 words/s over 5 words (Gemini, independent forced aligner); 15 passes too."""
    for rate in (4.4, 9.6, 13.2, 15.0):
        assert q.squeezed(words_at(rate)) == [], rate


def test_squeezed_words_are_held_with_where_why_and_what_to_do() -> None:
    (f,) = q.squeezed(words_at(40.0, n=8, start=526.47))
    assert f.kind == q.SQUEEZED and f.start == 526.47 and f.end < 526.7
    assert "8 words placed in" in f.reason and "words/s" in f.reason
    assert f.words.split() == [f"w{k}" for k in range(8)]
    assert "8:46.5-8:46.7" in f.action and "timing_accepts" in f.action and "words.json" in f.action
    assert not f.accepted


def test_only_the_reading_is_checked_and_accepted_spans_do_not_hold() -> None:
    w = words_at(40.0, n=8, start=526.47)
    assert q.squeezed(w, span=(0.0, 500.0)) == []
    (f,) = q.squeezed(w, accepts=[(526.0, 527.0)])
    assert f.accepted
    rep = q.report([f])
    assert rep["passed"] is True and rep["held"] == [] and len(rep["accepted"]) == 1  # type: ignore[arg-type]


def test_subtitles_faster_than_any_approved_cue_are_held_in_original_time() -> None:
    srt = ("1\n00:00:01,000 --> 00:00:03,000\nठीक है आप देखिए\n\n"
           "2\n00:00:03,000 --> 00:00:03,200\nबहुत सारे शब्द एक साथ बहुत जल्दी आ रहे हैं\n")  # fmt: skip
    keeps = [(0.0, 2.0), (10.0, 20.0)]  # edited 3.0 s is original 11.0 s
    (f,) = q.fast_subtitles(srt, lambda t: q.edit_to_source(t, keeps))
    assert f.kind == q.FAST_SUBTITLE and f.start == 11.0 and abs(f.end - 11.2) < 1e-6
    assert "characters/s" in f.reason and "0:11.0-0:11.2" in f.action


def test_check_combines_both_and_sorts_by_time() -> None:
    w = words_at(40.0, n=8, start=12.0)
    srt = "1\n00:00:01,000 --> 00:00:01,100\nबहुत सारे शब्द एक साथ बहुत जल्दी आ रहे हैं\n"
    rep = q.check(w, srt, [(0.0, 60.0)], (5.0, 50.0))
    assert rep["passed"] is False
    assert [h["kind"] for h in rep["held"]] == [q.FAST_SUBTITLE, q.SQUEEZED]  # type: ignore[union-attr]
