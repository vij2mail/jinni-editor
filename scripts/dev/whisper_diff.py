# ruff: noqa: E501
"""Explain a Whisper parity difference (#90), read-only: compares two runs' analysis outputs chunk by
chunk and classifies every difference.

    scripts\\dev\\whisper_diff.cmd VIDEO RUN_A RUN_B [--out-dir .]

For each run it finds ``whisper.json``, ``words.json``, ``sentences.json`` and ``timings.json`` through
the analysis phase manifest (``2-analysis/manifest.json``; the files themselves sit in the attempt's own
folder), the whisper stage's per-task timings through its task manifests
(``2-analysis/whisper/manifest[.task-NNN].json``), and every
``2-analysis/whisper-cache/whisper_<i>_<start>_<end>.json``. A file is checked against the SHA-256 its
manifest lists. A run without a manifest is reported as ``missing``, never read from a guessed path.
The report says:

- ``chunk_plan``: identical, or which chunk boundaries differ (the cache file names carry them);
- per chunk: ``identical`` | ``serialization`` (same values, other bytes) | ``probability`` (same words
  and times) | ``timestamps`` (same words) | ``text`` (other words), with counts and the largest change;
- ``retried``: chunks that took the sparse-output retry at temperature 0, per run (from the timings of
  whichever execution decoded them: the analyze run, or the whisper stage's tasks);
- ``decoded_by``: ``analyze run`` or ``whisper stage (N tasks)``;
- downstream: where ``words.json`` / ``sentences.json`` first differ.

Writes ``whisper-diff-<video8>-<A>-vs-<B>.json``. Costs nothing: reads the work bucket only.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dev_run

CACHE_RE = re.compile(r"whisper_(\d{3})_(\d+\.\d{3})_(\d+\.\d{3})\.json$")


def _read(storage: Any, uri: str) -> bytes | None:
    try:
        return storage.read_bytes(uri) if storage.stat(uri) is not None else None
    except Exception:
        return None


class HashMismatchError(Exception):
    """A file's bytes do not match the SHA-256 its manifest lists."""


def manifest_outputs(storage: Any, uri: str) -> dict[str, dict[str, Any]] | None:
    """``{file name: output entry}`` of the manifest at ``uri``, or None when there is no manifest."""
    raw = _read(storage, uri)
    if raw is None:
        return None
    return {o["uri"].rsplit("/", 1)[-1]: o for o in json.loads(raw).get("outputs", [])}


def fetch(storage: Any, entry: dict[str, Any] | None) -> bytes | None:
    """The bytes a manifest entry points to, checked against its SHA-256 (None: not listed)."""
    if entry is None:
        return None
    raw = storage.read_bytes(entry["uri"])
    if hashlib.sha256(raw).hexdigest() != entry["sha256"]:
        raise HashMismatchError(entry["uri"])
    return raw


def stage_manifests(storage: Any, prefix: str) -> list[dict[str, dict[str, Any]]]:
    """Outputs of every task manifest of the whisper stage, in task order (empty: no stage ran)."""
    base = f"{prefix}/2-analysis/whisper/"
    uris = sorted(
        u
        for u in storage.list(base)
        if "/" not in u[len(base) :] and u.rsplit("/", 1)[-1].startswith("manifest")
    )
    return [m for u in uris if (m := manifest_outputs(storage, u)) is not None]


def cache(storage: Any, prefix: str) -> dict[int, tuple[float, float, bytes]]:
    out = {}
    for u in storage.list(f"{prefix}/2-analysis/whisper-cache/"):
        m = CACHE_RE.search(u)
        if m:
            out[int(m[1])] = (float(m[2]), float(m[3]), storage.read_bytes(u))
    return out


def compare_words(a: list[dict[str, Any]], b: list[dict[str, Any]]) -> dict[str, Any]:
    ta, tb = [w["text"] for w in a], [w["text"] for w in b]
    if ta != tb:
        sm = difflib.SequenceMatcher(a=ta, b=tb, autojunk=False)
        ops = [(op, ta[i1:i2], tb[j1:j2]) for op, i1, i2, j1, j2 in sm.get_opcodes() if op != "equal"]
        return {"kind": "text", "words": [len(ta), len(tb)], "similarity": round(sm.ratio(), 4),
                "changes": len(ops), "examples": [{"op": o, "a": " ".join(x)[:120], "b": " ".join(y)[:120]} for o, x, y in ops[:5]]}  # fmt: skip
    dt = max(
        (max(abs(x["start"] - y["start"]), abs(x["end"] - y["end"])) for x, y in zip(a, b, strict=True)),
        default=0.0,
    )
    if dt > 0:
        n = sum(1 for x, y in zip(a, b, strict=True) if x["start"] != y["start"] or x["end"] != y["end"])
        return {"kind": "timestamps", "words": len(ta), "words_moved": n, "max_shift_s": round(dt, 3)}
    dp = max(
        (abs(x.get("probability", 0) - y.get("probability", 0)) for x, y in zip(a, b, strict=True)),
        default=0.0,
    )
    if dp > 0:
        return {"kind": "probability", "words": len(ta), "max_change": round(dp, 4)}
    return {"kind": "identical"}


def _words(raw: bytes | None) -> list[dict[str, Any]] | None:
    if raw is None:
        return None
    d = json.loads(raw)
    return d.get("words", d) if isinstance(d, dict) else d


def first_difference(a: bytes | None, b: bytes | None, key: str) -> dict[str, Any]:
    if a is None or b is None:
        return {"status": "missing", "a": a is not None, "b": b is not None}
    if a == b:
        return {"status": "identical"}
    da, db = json.loads(a), json.loads(b)
    if da == db:
        return {"status": "serialization"}
    xa, xb = da.get(key, []), db.get(key, [])
    i = next((k for k, (x, y) in enumerate(zip(xa, xb, strict=False)) if x != y), min(len(xa), len(xb)))
    return {"status": "different", "count": [len(xa), len(xb)], "first_index": i,
            "a": xa[i] if i < len(xa) else None, "b": xb[i] if i < len(xb) else None}  # fmt: skip


def diff(storage: Any, video: str, run_a: str, run_b: str) -> dict[str, Any]:
    pa, pb = f"{dev_run.WORK}/{video}/{run_a}", f"{dev_run.WORK}/{video}/{run_b}"
    ca, cb = cache(storage, pa), cache(storage, pb)
    plan_a = {i: (s, e) for i, (s, e, _) in ca.items()}
    plan_b = {i: (s, e) for i, (s, e, _) in cb.items()}
    rep: dict[str, Any] = {"video": video, "a": run_a, "b": run_b,
                           "chunk_plan": "identical" if plan_a == plan_b else
                           {"a_count": len(plan_a), "b_count": len(plan_b),
                            "differ": [i for i in sorted(set(plan_a) | set(plan_b)) if plan_a.get(i) != plan_b.get(i)][:20]}}  # fmt: skip
    chunks, kinds = [], {}
    for i in sorted(set(ca) & set(cb)):
        ra, rb = ca[i][2], cb[i][2]
        if ra == rb:
            c = {"kind": "identical"}
        else:
            ja, jb = json.loads(ra), json.loads(rb)
            if ja == jb:
                c = {"kind": "serialization"}
            elif ja.get("settings") != jb.get("settings") or ja.get("v") != jb.get("v"):
                c = {
                    "kind": "settings",
                    "a": [ja.get("v"), ja.get("settings")],
                    "b": [jb.get("v"), jb.get("settings")],
                }
            else:
                c = compare_words(ja["words"], jb["words"])
        kinds[c["kind"]] = kinds.get(c["kind"], 0) + 1
        chunks.append({"index": i, "start": ca[i][0], "end": ca[i][1], **c})
    rep["chunks_by_kind"] = kinds
    rep["chunks"] = [c for c in chunks if c["kind"] != "identical"]

    def retried(ts: list[dict[str, Any]]) -> list[int]:
        return sorted(
            {
                c["index"]
                for t in ts
                for c in t.get("whisper_chunks", [])
                if c.get("step") == "chunk" and c.get("retried")
            }
        )

    loaded: dict[str, dict[str, bytes | None]] = {}
    for side, prefix in (("a", pa), ("b", pb)):
        analysis = manifest_outputs(storage, f"{prefix}/2-analysis/manifest.json")
        stage = stage_manifests(storage, prefix)
        rep.setdefault("manifest", {})[side] = "found" if analysis is not None else "missing"
        files: dict[str, bytes | None] = {}
        try:
            for name in ("whisper.json", "words.json", "sentences.json", "timings.json"):
                files[name] = fetch(storage, (analysis or {}).get(name))
            task_timings = [fetch(storage, m.get("timings.json")) for m in stage]
        except HashMismatchError as e:
            rep.setdefault("hash_mismatch", []).append(str(e))
            files, task_timings = {}, []
        ts = [json.loads(raw) for raw in [files.get("timings.json"), *task_timings] if raw]
        rep.setdefault("retried", {})[side] = retried(ts)
        rep.setdefault("decoded_by", {})[side] = (
            f"whisper stage ({len(stage)} tasks)" if stage else "analyze run"
        )
        loaded[side] = files
    for name, key in (("whisper.json", "words"), ("words.json", "words"), ("sentences.json", "sentences")):
        rep[name] = first_difference(loaded["a"].get(name), loaded["b"].get(name), key)
    return rep


def main(argv: list[str] | None = None, storage: Any = None) -> int:
    ap = argparse.ArgumentParser(
        prog="whisper_diff", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("video")
    ap.add_argument("run_a")
    ap.add_argument("run_b")
    ap.add_argument("--out-dir", type=Path, default=Path())
    a = ap.parse_args(argv)
    if storage is None:
        from shree_jobs.runtime import GcsStorage

        storage = GcsStorage()
    rep = diff(storage, a.video, a.run_a, a.run_b)
    out = a.out_dir / f"whisper-diff-{a.video[:8]}-{a.run_a}-vs-{a.run_b}.json"
    out.write_text(json.dumps(rep, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k: rep[k] for k in ("chunk_plan", "chunks_by_kind", "retried")}, ensure_ascii=False))
    print(f"report: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
