# ruff: noqa: E501
"""DEV only: validates the upload trigger (raw-uploads -> intake-api) with NEW video ids only.

    uv run python scripts/dev/ingest_smoke.py [--source "C:\\SRC\\SEEMA VIJAY\\videos\\Virgo.mov"] [--reading-s 20 --tail-s 20]
    uv run python scripts/dev/ingest_smoke.py --status [--retire-stale]   read-only listing of smoke uploads and runs

Nothing existing is touched: it builds a short but COMPLETE recording from the source (its opening: intro,
welcome card, DISCLAIMER; 20 s of reading; the last 20 s of reading, the dissolve and the THANK YOU card),
re-encoded once with a unique tag in its metadata (a new SHA-256 every run), checks it with the real
section detection BEFORE uploading, then uploads it under new random video ids, create-only. Approved videos, their runs and outputs are compared
before and after.

  A  valid upload: complete fixture + manifest (last)    -> accepted; exactly one run, handed to the cloud flow
  B  duplicate event: the manifest's notification re-published to raw-uploads -> no second run, no second job
  C  the same file under another new video id            -> duplicate; no run
  D  other bytes whose manifest claims A's SHA-256       -> rejected (verified first); no run
  E  a non-manifest object                                -> ignored; nothing recorded
  F  other recordings: runs/ and orchestrations/ of every other video unchanged
  G  run A: intake-job and analyze-job each succeed once (their manifests exist); the run then WAITS for
     reviewed decisions (the cloud flow has no decision source until the AI decisions are approved).
  Afterwards run A is retired (create-only marker), so the sweep stops looking at it.

Cost: intake + analysis of a ~1 min fixture (transcribe.so cents, a few minutes of compute).
Writes ingest-smoke-<time>.json. Needs `gcloud auth application-default login`.
"""

from __future__ import annotations

import argparse
import base64
import json
import shutil
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import delivery
import dev_run
import orchestrate
from dev_run import PROJECT, RAW, WORK

INTAKE_DIR = orchestrate.INTAKE_DIR
TOPIC = f"projects/{PROJECT}/topics/raw-uploads"
RAW_BUCKET = RAW[len("gs://") :]


def source_boundaries(path: Path) -> dict[str, Any]:
    """The recording's own sections, found by the real detection (shree_media.sections, unchanged)."""
    from shree_media import sections as sec
    from shree_media.probe import count_frames, probe

    total = count_frames(path)
    welcome, disclaimer, reading = sec.find_opening(sec.thumbnails(path, first_s=sec.OPENING_S))
    tail = sec.thumbnails(path, last_s=sec.TAIL_S)
    end_card = sec.find_end_card(tail, total - len(tail))
    return {"fps": probe(path).fps, "total": total, "welcome": welcome, "disclaimer": disclaimer,
            "reading": reading, "end_card": end_card}  # fmt: skip


def make_fixture(
    source: Path, out: Path, tag: str, *, reading_s: float = 20, tail_s: float = 20
) -> dict[str, Any]:
    """A short but COMPLETE recording from ``source``: its opening (intro, welcome card, DISCLAIMER) and the
    first ``reading_s`` of the reading, then its last ``tail_s`` of reading, the dissolve and the THANK YOU
    card to the last frame. Cut by frame index (video) and by time on 48 kHz audio, re-encoded once
    (H.264 CRF 14, yuv420p, BT.709 TV tags), with a unique ``tag`` in the metadata: a new SHA-256 every run.
    The source stays untouched."""
    from shree_media.ffmpeg import run_tool
    from shree_media.render.profile import BT709_TAGS

    b = source_boundaries(source)
    fps = b["fps"]
    head_end = b["reading"] + round(reading_s * fps)
    tail_start = b["end_card"] - round(tail_s * fps)
    if not b["reading"] < head_end <= tail_start < b["end_card"]:
        raise SystemExit(f"{source.name} is too short for a {reading_s}+{tail_s} s reading fixture")
    t = lambda frame: f"{frame / fps:.6f}"  # noqa: E731
    graph = (
        f"[0:v:0]trim=start_frame=0:end_frame={head_end},setpts=N/({fps.numerator}/{fps.denominator}*TB)[v0];"
        f"[0:v:0]trim=start_frame={tail_start}:end_frame={b['total']},setpts=N/({fps.numerator}/{fps.denominator}*TB)[v1];"
        f"[0:a:0]aresample=48000,atrim=start=0:end={t(head_end)},asetpts=N/SR/TB[a0];"
        f"[0:a:0]aresample=48000,atrim=start={t(tail_start)}:end={t(b['total'])},asetpts=N/SR/TB[a1];"
        "[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][a]"
    )
    run_tool(["ffmpeg", "-v", "error", "-nostdin", "-n", "-i", str(source), "-filter_complex", graph, "-map", "[v]", "-map", "[a]",
              "-c:v", "libx264", "-preset", "veryfast", "-crf", "14", "-pix_fmt", "yuv420p", *BT709_TAGS,
              "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "-metadata", f"comment=jinni ingest smoke {tag}", str(out)])  # fmt: skip
    return {"source": b, "head_frames": head_end, "tail_frames": b["total"] - tail_start,
            "expected_reading": b["reading"], "expected_end_card": head_end + (b["end_card"] - tail_start)}  # fmt: skip


def check_fixture(path: Path, expected: dict[str, Any]) -> Any:
    """The fixture through the REAL section detection, as intake-job runs it; refuses it otherwise."""
    from shree_media.probe import probe
    from shree_media.sections import detect

    found = detect(path, video_id="0" * 32, source_sha256="0" * 64, fps=probe(path).fps)
    starts = {s.kind.value: s.start_frame for s in found.sections}
    if abs(starts.get("reading", -99) - expected["expected_reading"]) > 2:
        raise SystemExit(
            f"fixture reading starts at {starts.get('reading')}, expected {expected['expected_reading']}"
        )
    return found


def notification(obj: dict[str, Any]) -> dict[str, Any]:
    """A Cloud Storage OBJECT_FINALIZE notification as the raw bucket sends it (JSON_API_V1)."""
    return {"data": base64.b64encode(json.dumps(obj).encode()).decode(),
            "attributes": {"eventType": "OBJECT_FINALIZE", "bucketId": obj["bucket"], "objectId": obj["name"],
                           "objectGeneration": str(obj["generation"]), "payloadFormat": "JSON_API_V1"}}  # fmt: skip


def snapshot(db: Any, exclude: set[str]) -> dict[str, Any]:
    runs = {d.id: (d.to_dict() or {}).get("video_id") for d in db.collection("runs").stream()}
    orch = {d.id: (d.to_dict() or {}).get("state") for d in db.collection("orchestrations").stream()}
    return {"runs": {k: v for k, v in runs.items() if v not in exclude},
            "orchestrations": {k: v for k, v in orch.items() if not any(k.endswith(x[:8]) for x in exclude) and "auto-" not in k}}  # fmt: skip


def events_for(db: Any, video: str) -> list[dict[str, Any]]:
    from google.cloud.firestore_v1.base_query import FieldFilter

    return [
        d.to_dict() or {}
        for d in db.collection("upload_events").where(filter=FieldFilter("video_id", "==", video)).stream()
    ]


def runs_for(db: Any, video: str) -> list[str]:
    from google.cloud.firestore_v1.base_query import FieldFilter

    return [d.id for d in db.collection("runs").where(filter=FieldFilter("video_id", "==", video)).stream()]


def wait_for(fn: Any, timeout_s: float, every: float = 10) -> Any:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        if (got := fn()) is not None:
            return got
        time.sleep(every)
    return None


def smoke_runs(db: Any) -> list[dict[str, Any]]:
    """Accepted smoke-test uploads (their file names contain ingest-smoke-) and where their runs stand."""
    rows = []
    for d in db.collection("uploads").stream():
        u = d.to_dict() or {}
        if "ingest-smoke-" not in str(u.get("source_uri", "")):
            continue
        o = db.collection("orchestrations").document(str(u.get("run_id"))).get().to_dict() or {}
        rows.append({"video_id": u.get("video_id"), "run_id": u.get("run_id"), "source": u.get("source_uri"),
                     "state": o.get("state"), "step": o.get("step"), "active": bool(o.get("active"))})  # fmt: skip
    return sorted(rows, key=lambda r: str(r["run_id"]))


def put_manifest(storage: Any, video: str, manifest: Any) -> None:
    data = (
        manifest.model_copy(update={"videoId": video}).model_dump_json(indent=2, exclude_none=True).encode()
    )
    storage.write_bytes(f"{RAW}/{video}/manifest.json", data, "application/json")


def main(argv: list[str] | None = None) -> int:
    import google.auth
    from google.auth.transport.requests import AuthorizedSession
    from google.cloud import firestore
    from shree_contracts import Manifest, Phase
    from shree_jobs.runtime import GcsStorage
    from shree_orchestrator.layout import claims

    dev_run._utf8_output()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", type=Path, default=Path(r"C:\SRC\SEEMA VIJAY\videos\Virgo.mov"))
    ap.add_argument("--reading-s", type=float, default=20, help="seconds of reading after the opening")
    ap.add_argument("--tail-s", type=float, default=20, help="seconds of reading before the end card")
    ap.add_argument("--workshop", type=Path, default=INTAKE_DIR)
    ap.add_argument("--timeout-min", type=float, default=30)
    ap.add_argument(
        "--status", action="store_true", help="read-only: list smoke-test uploads, their runs and states"
    )
    ap.add_argument(
        "--retire-stale",
        action="store_true",
        help="with --status: retire smoke runs still active (create-only marker)",
    )
    a = ap.parse_args(argv)

    storage, db = GcsStorage(), firestore.Client(project=PROJECT)
    if a.status:
        rows = smoke_runs(db)
        for r in rows:
            print(
                f"{r['video_id']}  {r['run_id']}  {r['state']} at {r['step']}  active={r['active']}  {r['source']}"
            )
        stale = [r for r in rows if r["active"]]
        print(f"{len(rows)} smoke-test upload(s); {len(stale)} run(s) still active")
        if a.retire_stale:
            for r in stale:
                orchestrate.retire(r["video_id"], r["run_id"], "ingest smoke test (stale)", storage=storage)
        return 0
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    session = AuthorizedSession(creds)
    results: list[tuple[str, bool | None, str]] = []
    tmp = Path(tempfile.mkdtemp(prefix="ingest-smoke-"))

    print("A. valid upload (a unique, complete fixture)")
    tag = uuid.uuid4().hex
    clip = tmp / f"ingest-smoke-{datetime.now():%Y%m%d-%H%M}-{tag[:8]}.mp4"
    plan = make_fixture(a.source, clip, tag, reading_s=a.reading_s, tail_s=a.tail_s)
    found = check_fixture(clip, plan)  # the real section detection, before anything is uploaded
    print(f"   fixture {clip.name}: {found.total_frames} frames; "
          + ", ".join(f"{x.kind.value} {x.start_frame}-{x.end_frame}" for x in found.sections))  # fmt: skip
    clip_sha = delivery.sha256_file(clip)
    if db.collection("uploads").document(clip_sha).get().exists:
        raise SystemExit(f"fixture {clip.name} (SHA-256 {clip_sha}) was accepted before; nothing uploaded")
    v1 = delivery.prepare_raw(clip, a.workshop)
    before = snapshot(db, {v1})
    dev_run.upload_raw(storage, v1, a.workshop)  # original (+ proxy) first, manifest last, create-only
    manifest = Manifest.model_validate_json(
        (a.workshop / delivery.OPS / "Proxies" / v1 / "manifest.json").read_text(encoding="utf-8")
    )
    accepted = wait_for(
        lambda: next((e for e in events_for(db, v1) if e.get("state") == "accepted"), None), 300
    )
    run = accepted.get("run_id") if accepted else None
    orch = db.collection("orchestrations").document(run).get().to_dict() if run else {}
    results.append(("A accepted; exactly one run, handed to the cloud flow",
                    bool(run) and runs_for(db, v1) == [run] and (orch or {}).get("cloud") is True,
                    f"run {run}, runs {runs_for(db, v1)}"))  # fmt: skip

    print("B. duplicate event (the manifest's notification published again)")
    meta = session.get(
        f"https://storage.googleapis.com/storage/v1/b/{RAW_BUCKET}/o/{quote(f'{v1}/manifest.json', safe='')}",
        timeout=60,
    ).json()
    r = session.post(
        f"https://pubsub.googleapis.com/v1/{TOPIC}:publish",
        json={"messages": [notification(meta)]},
        timeout=60,
    )
    r.raise_for_status()
    time.sleep(60)
    prefix = f"{WORK}/{v1}/{run}"
    results.append(("B duplicate event: still one run; intake started once",
                    runs_for(db, v1) == [run] and len(claims(storage, prefix, Phase.INTAKE, None)) <= 1,
                    f"runs {runs_for(db, v1)}, intake claims {claims(storage, prefix, Phase.INTAKE, None)}"))  # fmt: skip

    print("C. the same file under another new video id")
    v2 = uuid.uuid4().hex
    storage.upload_file(
        a.workshop / delivery.OPS / "Queue" / manifest.sourceFile, f"{RAW}/{v2}/{manifest.sourceFile}"
    )
    put_manifest(storage, v2, manifest)
    dup = wait_for(lambda: next(iter(events_for(db, v2)), None), 300)
    results.append(("C same file, other id: duplicate, no run", (dup or {}).get("state") == "duplicate" and not runs_for(db, v2),
                    f"{(dup or {}).get('state')}: {(dup or {}).get('detail')}"))  # fmt: skip

    print("D. bad upload: other bytes claiming A's (known) SHA-256")
    v3 = uuid.uuid4().hex
    bad = tmp / "bad.mov"
    bad.write_bytes(b"not the recording the manifest describes " + tag.encode())
    storage.upload_file(bad, f"{RAW}/{v3}/bad.mov")
    put_manifest(
        storage, v3, manifest.model_copy(update={"sourceFile": "bad.mov", "sourceBytes": bad.stat().st_size})
    )
    rej = wait_for(lambda: next(iter(events_for(db, v3)), None), 300)
    results.append(("D other bytes claiming a known SHA-256: rejected (verified, not called a duplicate), no run",
                    (rej or {}).get("state") == "rejected" and not runs_for(db, v3),
                    f"{(rej or {}).get('state')}: {(rej or {}).get('detail')}"))  # fmt: skip

    print("E. a non-manifest object")
    v4 = uuid.uuid4().hex
    storage.write_bytes(f"{RAW}/{v4}/notes.txt", b"not a manifest", "text/plain")
    time.sleep(45)
    results.append(
        ("E non-manifest: ignored, nothing recorded", not events_for(db, v4) and not runs_for(db, v4), "")
    )

    print("G. run A: intake + analysis once each, then waiting for reviewed decisions")
    state = (
        wait_for(
            lambda: (
                (
                    (d := db.collection("orchestrations").document(run).get().to_dict() or {}).get("state")
                    in ("waiting", "failed", "awaiting_approval", "spend_cap")
                    and d
                )
                or None
            ),
            a.timeout_min * 60,
            20,
        )
        if run
        else None
    )
    once = all(len(claims(storage, prefix, ph, None)) == 1 for ph in (Phase.INTAKE, Phase.ANALYSIS))
    done = all(
        storage.stat(f"{prefix}/{ph.value}/manifest.json") is not None
        for ph in (Phase.INTAKE, Phase.ANALYSIS)
    )
    waiting = (state or {}).get("state") == "waiting" and (state or {}).get("step") == "decisions"
    results.append(("G intake + analysis succeeded, each started once", once and done,
                    f"claims intake {claims(storage, prefix, Phase.INTAKE, None)}, analysis {claims(storage, prefix, Phase.ANALYSIS, None)}, manifests {done}"))  # fmt: skip
    results.append(("G waits for reviewed decisions (nothing edited or rendered)", waiting,
                    f"{(state or {}).get('state')} at {(state or {}).get('step')}: {(state or {}).get('detail') or ''}"))  # fmt: skip

    print("F. other recordings untouched")
    after = snapshot(db, {v1, v2, v3, v4})
    results.append(("F other videos' runs and orchestrations unchanged", after == before,
                    "" if after == before else f"changed: {set(after['runs']) ^ set(before['runs'])}"))  # fmt: skip

    if run:
        orchestrate.retire(v1, run, "ingest smoke test", storage=storage)
    shutil.rmtree(tmp, ignore_errors=True)
    for name, ok, info in results:
        print(
            f"   {'WARN' if ok is None else 'PASS' if ok else 'FAIL'}  {name}"
            + (f" ({info})" if info else "")
        )
    passed = all(ok is not False for _, ok, _ in results)
    out = Path(f"ingest-smoke-{datetime.now(UTC):%Y%m%d-%H%M}.json")
    out.write_text(json.dumps({"passed": passed, "videos": {"valid": v1, "duplicate": v2, "rejected": v3, "ignored": v4},
                               "run": run, "checks": [{"check": n, "passed": ok, "info": i} for n, ok, i in results]}, indent=2), encoding="utf-8")  # fmt: skip
    print(f"VERDICT {'PASS' if passed else 'FAIL'}  ({out.resolve()})")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
