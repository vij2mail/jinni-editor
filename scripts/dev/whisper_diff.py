# ruff: noqa: E501
"""Explain a Whisper parity difference (#90), read-only: compares two runs' analysis outputs chunk by
chunk and classifies every difference.

    scripts\\dev\\whisper_diff.cmd VIDEO RUN_A RUN_B [--out-dir .]

For each run it reads ``2-analysis/{whisper,words,sentences}.json``, ``timings.json`` (and the whisper
stage's per-task timings) and every ``whisper-cache/whisper_<i>_<start>_<end>.json``. The report says:

- ``chunk_plan``: identical, or which chunk boundaries differ (the cache file names carry them);
- per chunk: ``identical`` | ``serialization`` (same values, other bytes) | ``probability`` (same words
  and times) | ``timestamps`` (same words) | ``text`` (other words), with counts and the largest change;
- ``retried``: chunks that took the sparse-output retry at temperature 0, per run;
- downstream: where ``words.json`` / ``sentences.json`` first differ.

Writes ``whisper-diff-<video8>-<A>-vs-<B>.json``. Costs nothing: reads the work bucket only.
"""

from __future__ import annotations

import argparse
import difflib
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

    def timings(prefix: str) -> list[dict[str, Any]]:
        out = []
        for u in [
            f"{prefix}/2-analysis/timings.json",
            *sorted(storage.list(f"{prefix}/2-analysis/whisper/")),
        ]:
            if u.endswith("timings.json") and (raw := _read(storage, u)):
                out.append(json.loads(raw))
        return out

    def retried(ts: list[dict[str, Any]]) -> list[int]:
        return sorted(
            {
                c["index"]
                for t in ts
                for c in t.get("whisper_chunks", [])
                if c.get("step") == "chunk" and c.get("retried")
            }
        )

    ta, tb = timings(pa), timings(pb)
    rep["retried"] = {"a": retried(ta), "b": retried(tb)}
    rep["decoded_by"] = {"a": "analyze run" if any(t.get("whisper_chunks") for t in ta[:1]) else "whisper stage",
                         "b": "whisper stage" if len(tb) > 1 else "analyze run"}  # fmt: skip
    for name, key in (("whisper.json", "words"), ("words.json", "words"), ("sentences.json", "sentences")):
        rep[name] = first_difference(
            _read(storage, f"{pa}/2-analysis/{name}"), _read(storage, f"{pb}/2-analysis/{name}"), key
        )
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
