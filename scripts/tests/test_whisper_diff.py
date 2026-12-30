"""whisper_diff classifies every chunk difference and reports where the analysis files diverge.

The fixtures are laid out the way the job runner publishes them: outputs in the attempt's own folder
(``2-analysis/attempt-<a>.<t>/...``, the whisper stage's under ``2-analysis/whisper/attempt-.../task-NNN/``),
found only through the phase and stage manifests; the chunk cache is shared at ``2-analysis/whisper-cache/``.
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from shree_contracts import JobName, Phase, PhaseManifest
from shree_contracts.jobs import OutputFile
from shree_jobs.runtime import LocalStorage

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dev"))
import dev_run
import whisper_diff

V = "fd8bc9bdad744be4b90b29f5220e784a"
JSON = "application/json"


def _w(text: str, s: float, p: float = 0.9) -> dict:
    return {"text": text, "start": s, "end": s + 0.4, "probability": p}


def _put(st: LocalStorage, uri: str, body: bytes) -> OutputFile:
    st.write_bytes(uri, body, JSON)
    return OutputFile(uri=uri, sha256=hashlib.sha256(body).hexdigest(), bytes=len(body))


def _manifest(st: LocalStorage, uri: str, run: str, outputs: list[OutputFile], **kw: object) -> None:
    when = datetime(2026, 12, 30, tzinfo=UTC)
    m = PhaseManifest(video_id=V, run_id=run, phase=Phase.ANALYSIS, job=JobName.ANALYZE, attempt="1.0",
                      outputs=outputs, seconds=1.0, finished_at=when, **kw)  # fmt: skip
    st.write_bytes(uri, m.model_dump_json().encode(), JSON)


def _run(st: LocalStorage, run: str, chunks: dict[int, list[dict]], *, retried: list[int],
         tasks: int = 1, manifest: bool = True, indent: int | None = None) -> str:  # fmt: skip
    """Publish one run; ``tasks`` > 1 adds a whisper stage (task i decodes chunks i, i+N, ...)."""
    p = f"{dev_run.WORK}/{V}/{run}/2-analysis"
    for i, words in chunks.items():
        body = json.dumps({"v": 3, "settings": "s", "words": words}, indent=indent if i == 4 else None)
        st.write_bytes(
            f"{p}/whisper-cache/whisper_{i:03d}_{i * 20:.3f}_{i * 20 + 20:.3f}.json", body.encode(), JSON
        )
    allw = [w for i in sorted(chunks) for w in chunks[i]]
    chunk_rows = lambda idx: [{"step": "chunk", "index": i, "retried": i in retried} for i in idx]  # noqa: E731
    out = f"{p}/attempt-1.0"
    files = [
        _put(st, f"{out}/whisper.json", json.dumps({"words": allw}).encode()),
        _put(st, f"{out}/words.json", json.dumps({"words": allw}).encode()),
        _put(st, f"{out}/sentences.json", json.dumps({"sentences": [{"text": "x"}]}).encode()),
        # after a whisper stage the analyze run decodes nothing: its timings list no chunk
        _put(st, f"{out}/timings.json",
             json.dumps({"whisper_chunks": [] if tasks > 1 else chunk_rows(sorted(chunks))}).encode()),
    ]  # fmt: skip
    if manifest:
        _manifest(st, f"{p}/manifest.json", run, files)
    for t in range(tasks if tasks > 1 else 0):
        mine = sorted(chunks)[t::tasks]
        tf = _put(st, f"{p}/whisper/attempt-1.0/task-{t:03d}/timings.json",
                  json.dumps({"task_index": t, "whisper_chunks": chunk_rows(mine)}).encode())  # fmt: skip
        _manifest(st, f"{p}/whisper/manifest.task-{t:03d}.json", run, [tf], task_index=t, task_count=tasks,
                  stage="whisper")  # fmt: skip
    return p


BASE = {0: [_w("a", 0.0)], 1: [_w("b", 20.0)], 2: [_w("c", 40.0)], 3: [_w("d", 60.0)], 4: [_w("e", 80.0)]}
OTHER = {**BASE, 1: [_w("b", 20.5)], 2: [_w("c", 40.0, 0.5)], 3: [_w("x", 60.0), _w("y", 61.0)]}


def test_every_kind_of_difference_is_named(tmp_path: Path) -> None:
    st = LocalStorage(tmp_path)
    _run(st, "a", BASE, retried=[1])
    _run(st, "b", OTHER, retried=[], indent=1)  # chunk 4: same values, other bytes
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
    assert rep["manifest"] == {"a": "found", "b": "found"}
    assert rep["whisper.json"]["status"] == "different" and rep["whisper.json"]["first_index"] == 1
    assert rep["words.json"]["status"] == "different"
    assert rep["sentences.json"]["status"] == "identical"


def test_files_are_found_through_the_manifests_not_beside_them(tmp_path: Path) -> None:
    """The bug this guards: the tool read ``2-analysis/<file>`` directly, where the runner never writes,
    so every file came back missing and no retry was ever reported."""
    st = LocalStorage(tmp_path)
    pa = _run(st, "a", BASE, retried=[0])
    _run(st, "b", BASE, retried=[0])
    assert st.stat(f"{pa}/words.json") is None and st.stat(f"{pa}/attempt-1.0/words.json") is not None
    rep = whisper_diff.diff(st, V, "a", "b")
    assert rep["words.json"] == {"status": "identical"} and rep["whisper.json"] == {"status": "identical"}
    assert rep["retried"] == {"a": [0], "b": [0]}
    assert rep["decoded_by"] == {"a": "analyze run", "b": "analyze run"}


def test_a_parallel_run_reports_the_retries_of_its_whisper_stage_tasks(tmp_path: Path) -> None:
    """The Dec 29 report said chunk 0 was retried "only in the parallel path": the single-task run's
    retry was never read. Both executions decode chunk 0 with a retry; both must show it."""
    st = LocalStorage(tmp_path)
    _run(st, "x1", BASE, retried=[0])
    _run(st, "x4", BASE, retried=[0, 3], tasks=4)
    rep = whisper_diff.diff(st, V, "x1", "x4")
    assert rep["decoded_by"] == {"a": "analyze run", "b": "whisper stage (4 tasks)"}
    assert rep["retried"] == {"a": [0], "b": [0, 3]}


def test_a_run_without_a_manifest_is_missing_not_guessed(tmp_path: Path) -> None:
    st = LocalStorage(tmp_path)
    _run(st, "a", BASE, retried=[])
    _run(st, "b", BASE, retried=[], manifest=False)
    rep = whisper_diff.diff(st, V, "a", "b")
    assert rep["manifest"] == {"a": "found", "b": "missing"}
    assert rep["words.json"] == {"status": "missing", "a": True, "b": False}


def test_a_file_that_does_not_match_its_manifest_hash_is_reported(tmp_path: Path) -> None:
    st = LocalStorage(tmp_path)
    _run(st, "a", BASE, retried=[])
    pb = _run(st, "b", BASE, retried=[])
    st.path(f"{pb}/attempt-1.0/words.json").write_bytes(b'{"words": []}')  # changed after publishing
    rep = whisper_diff.diff(st, V, "a", "b")
    assert rep["hash_mismatch"] == [f"{pb}/attempt-1.0/words.json"]
    assert rep["words.json"]["status"] == "missing"
