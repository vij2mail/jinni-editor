"""whisper_diff classifies every chunk difference and reports where the analysis files diverge."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from shree_jobs.runtime import LocalStorage

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dev"))
import dev_run
import whisper_diff

V = "fd8bc9bdad744be4b90b29f5220e784a"


def _w(text: str, s: float, p: float = 0.9) -> dict:
    return {"text": text, "start": s, "end": s + 0.4, "probability": p}


def _run(st: LocalStorage, run: str, chunks: dict[int, list[dict]], indent: int | None = None) -> None:
    p = f"{dev_run.WORK}/{V}/{run}/2-analysis"
    for i, words in chunks.items():
        body = json.dumps({"v": 3, "settings": "s", "words": words}, indent=indent if i == 4 else None)
        st.write_bytes(
            f"{p}/whisper-cache/whisper_{i:03d}_{i * 20:.3f}_{i * 20 + 20:.3f}.json",
            body.encode(),
            "application/json",
        )
    allw = [w for i in sorted(chunks) for w in chunks[i]]
    st.write_bytes(f"{p}/whisper.json", json.dumps({"words": allw}).encode(), "application/json")
    st.write_bytes(
        f"{p}/timings.json",
        json.dumps({"whisper_chunks": [{"step": "chunk", "index": 1, "retried": run == "a"}]}).encode(),
        "application/json",
    )


def test_every_kind_of_difference_is_named(tmp_path: Path) -> None:
    st = LocalStorage(tmp_path)
    base = {0: [_w("a", 0.0)], 1: [_w("b", 20.0)], 2: [_w("c", 40.0)], 3: [_w("d", 60.0)], 4: [_w("e", 80.0)]}
    _run(st, "a", base)
    other = {**base, 1: [_w("b", 20.5)], 2: [_w("c", 40.0, 0.5)], 3: [_w("x", 60.0), _w("y", 61.0)]}
    _run(st, "b", other, indent=1)  # chunk 4: same values, other bytes
    # chunk 4: same values, other bytes (whitespace)
    p = f"{dev_run.WORK}/{V}/b/2-analysis/whisper-cache/whisper_004_80.000_100.000.json"
    st.delete(p) if hasattr(st, "delete") else None
    (tmp_path / p.removeprefix("gs://")).write_text(
        json.dumps({"v": 3, "settings": "s", "words": base[4]}, indent=1)
    ) if False else None
    rep = whisper_diff.diff(st, V, "a", "b")
    kinds = {c["index"]: c["kind"] for c in rep["chunks"]}
    assert rep["chunk_plan"] == "identical"
    assert kinds == {1: "timestamps", 2: "probability", 3: "text", 4: "serialization"}
    assert rep["chunks_by_kind"] == {
        "identical": 1,
        "timestamps": 1,
        "probability": 1,
        "text": 1,
        "serialization": 1,
    }
    assert rep["retried"] == {"a": [1], "b": []}
    assert rep["whisper.json"]["status"] == "different" and rep["whisper.json"]["first_index"] == 1
