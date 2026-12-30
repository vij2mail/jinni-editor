"""Cloud-profile word timing on real DEV analysis outputs (timing-v1 package, see shree_evals.golden_timing):

- the cloud profile holds none of the 11 runs (no false holds on normal speech);
- the per-run check still finds every defect the laptop profile leaves (the detector works);
- against an independent reference (MMS forced alignment) the cloud profile is at least as close on the
  bulk of the words, and within the recorded bound on words more than 1 s off;
- words Whisper anchored with a normal length keep their times.
"""

import json
from pathlib import Path

import numpy as np
import pytest
from shree_contracts import AsrTranscript
from shree_contracts.analysis import WordSource
from shree_evals import golden_timing as gt
from shree_media.align import CLOUD, LAPTOP, align
from shree_media.plan.subtitles import build_srt
from shree_media.timing_qc import check

pytestmark = [pytest.mark.golden]
EXPECTED = json.loads(gt.EXPECTED.read_text(encoding="utf-8"))
CASES = sorted(EXPECTED["cases"])


@pytest.fixture(scope="module")
def pkg() -> Path:
    r = gt.root()
    if r is None:
        if gt.required():
            pytest.fail("SHREE_REQUIRE_GOLDEN_TIMING=1 but SHREE_GOLDEN_TIMING_ROOT is not set")
        pytest.skip("SHREE_GOLDEN_TIMING_ROOT not set")
    if problems := gt.check(r):
        pytest.fail("timing package is incomplete: " + "; ".join(problems))
    return r


def _case(pkg: Path, name: str):  # type: ignore[no-untyped-def]
    meta = gt.manifest(pkg)["cases"][name]
    d = pkg / name
    asr = AsrTranscript.model_validate_json((d / "asr.json").read_text(encoding="utf-8"))
    wh = AsrTranscript.model_validate_json((d / "whisper.json").read_text(encoding="utf-8"))
    pauses = [tuple(p) for p in json.loads((d / "pauses.json").read_text(encoding="utf-8"))["pauses"]]
    return meta, asr, wh, pauses


def _qc(words, meta) -> dict:  # type: ignore[no-untyped-def]
    keeps = [(0.0, meta["duration"])]
    reading = tuple(meta["reading"])
    return check(words, build_srt(words, keeps, reading), keeps, reading)


@pytest.mark.parametrize("name", CASES)
def test_cloud_profile_holds_no_run(pkg: Path, name: str) -> None:
    meta, asr, wh, pauses = _case(pkg, name)
    rep = _qc(align(asr, wh, pauses, duration=meta["duration"], profile=CLOUD), meta)
    assert rep["passed"], rep["held"]


@pytest.mark.parametrize("name", CASES)
def test_the_check_still_finds_what_the_laptop_profile_leaves(pkg: Path, name: str) -> None:
    meta, asr, wh, pauses = _case(pkg, name)
    rep = _qc(align(asr, wh, pauses, duration=meta["duration"], profile=LAPTOP), meta)
    held = rep["held"]
    assert isinstance(held, list)
    assert len(held) == EXPECTED["cases"][name]["laptop_held"]
    for h in held:
        assert h["start"] <= h["end"] and h["reason"] and "timing_accepts" in h["action"]


@pytest.mark.parametrize("name", [c for c in CASES if "reference" in EXPECTED["cases"][c]])
def test_cloud_profile_against_the_independent_reference(pkg: Path, name: str) -> None:
    meta, asr, wh, pauses = _case(pkg, name)
    ref = json.loads((pkg / name / "reference.json").read_text(encoding="utf-8"))["words"]
    ok = np.array([r is not None and r[2] >= 0.3 for r in ref])
    rs = np.array([r[0] if r else np.nan for r in ref])

    def err(profile):  # type: ignore[no-untyped-def]
        w = align(asr, wh, pauses, duration=meta["duration"], profile=profile)
        return np.abs(np.array([x.start for x in w.words]) - rs)[ok]

    cloud, laptop = err(CLOUD), err(LAPTOP)
    exp = EXPECTED["cases"][name]["reference"]
    assert np.mean(cloud <= 0.25) >= np.mean(laptop <= 0.25) - 1e-9
    assert np.percentile(cloud, 90) <= np.percentile(laptop, 90) + 1e-9
    assert int((cloud > 1.0).sum()) <= exp["cloud_over_1s_max"]


@pytest.mark.parametrize("name", CASES)
def test_normal_whisper_anchors_keep_their_times(pkg: Path, name: str) -> None:
    meta, asr, wh, pauses = _case(pkg, name)
    a = align(asr, wh, pauses, duration=meta["duration"], profile=LAPTOP).words
    b = align(asr, wh, pauses, duration=meta["duration"], profile=CLOUD).words
    anchored = [k for k, w in enumerate(a) if w.source is WordSource.WHISPER and w.end - w.start <= 2.0]
    same = sum((a[k].start, a[k].end) == (b[k].start, b[k].end) for k in anchored)
    assert same / len(anchored) >= EXPECTED["min_anchor_kept"]
