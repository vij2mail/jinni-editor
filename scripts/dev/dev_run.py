"""DEV-only helper: run intake, analyze and assets on one recording before the orchestrator (M3) exists.

Everything here targets the project ``jinni-editor-dev`` and nothing else (there is no option to
change it). Every write is create-only, like the jobs: nothing is overwritten.

    upload-raw  VIDEO --workshop DIR     original + proxy + manifest.json (last) to the raw bucket
    create-run  VIDEO RUN                Firestore runs/RUN (the jobs record their status there)
    seed-decisions VIDEO RUN [--file F]  the fixed decisions file as phase 4-decisions (stands in
                                         for the M3 LLM nodes); every B-roll clip must be in the library
    execute     JOB VIDEO RUN            start intake|analyze|assets on Cloud Run with its JobArgs, wait
    status      VIDEO RUN                which phases have a manifest, and the run's Firestore status

Each run id gets its own work folder (gs://jinni-editor-dev-shree-work/VIDEO/RUN), so a new run id
starts clean while finished phases of an existing run are skipped by the jobs themselves.
Needs ``gcloud auth application-default login`` and ``gcloud auth login`` on the laptop.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from shree_contracts import (
    EditDecisions,
    JobArgs,
    JobName,
    Manifest,
    OutputFile,
    Phase,
    PhaseManifest,
    RunDoc,
)
from shree_jobs.runtime import GcsStorage
from shree_jobs.runtime.runner import manifest_uri
from shree_jobs.runtime.storage import AlreadyExistsError, Storage, join, sha256_file

PROJECT = "jinni-editor-dev"  # DEV only, by design
REGION = "us-central1"
RAW = f"gs://{PROJECT}-shree-raw"
WORK = f"gs://{PROJECT}-shree-work"
LIBRARY = f"gs://{PROJECT}-shree-library"
DECISIONS_DIR = Path(__file__).resolve().parent / "decisions"
PHASES = {JobName.INTAKE: Phase.INTAKE, JobName.ANALYZE: Phase.ANALYSIS, JobName.ASSETS: Phase.ASSETS}
OPS = "Oprations"  # the Workshop folder's own spelling


def job_args(job: JobName, video: str, run: str) -> JobArgs:
    extra = {"manifest_uri": f"{RAW}/{video}/manifest.json"} if job is JobName.INTAKE else {}
    prefix = f"{WORK}/{video}/{run}"
    return JobArgs(job=job, video_id=video, run_id=run, phase=PHASES[job], work_prefix=prefix, **extra)


def upload_raw(storage: Storage, video: str, workshop: Path) -> None:
    folder = workshop / OPS / "Proxies" / video
    manifest = Manifest.model_validate_json((folder / "manifest.json").read_text(encoding="utf-8"))
    original = workshop / OPS / "Queue" / manifest.sourceFile
    print(f"checking {original.name} against manifest.json (SHA-256, size)...")
    if original.stat().st_size != manifest.sourceBytes or sha256_file(original) != manifest.sourceSha256:
        raise SystemExit(f"{original} does not match manifest.json; nothing uploaded")
    files = [(original, manifest.sourceFile)]
    if manifest.proxyFile:
        files.append((folder / manifest.proxyFile, manifest.proxyFile))
    for local, name in [*files, (folder / "manifest.json", "manifest.json")]:  # manifest last
        uri = f"{RAW}/{video}/{name}"
        try:
            storage.upload_file(local, uri)
            print(f"uploaded {uri}")
        except AlreadyExistsError:
            print(f"already there (kept): {uri}")


def create_run(video: str, run: str, client: object | None = None) -> None:
    from google.cloud import firestore

    db = client or firestore.Client(project=PROJECT)
    doc = RunDoc(run_id=run, video_id=video, created_at=datetime.now(UTC))
    db.collection("runs").document(run).create(doc.model_dump())  # type: ignore[attr-defined]
    print(f"created runs/{run} in {PROJECT}")


def seed_decisions(storage: Storage, video: str, run: str, file: Path) -> None:
    decisions = EditDecisions.model_validate_json(file.read_text(encoding="utf-8"))
    if decisions.videoId != video:
        raise SystemExit(f"{file.name} is for video {decisions.videoId}, not {video}")
    missing = [b.clip for b in decisions.broll if storage.stat(join(LIBRARY, b.clip)) is None]
    if missing:
        raise SystemExit("B-roll clips not in the library (seed it first): " + ", ".join(missing))
    args = job_args(JobName.ASSETS, video, run)
    info = storage.upload_file(
        file, join(args.work_prefix, Phase.DECISIONS.value, "attempt-manual", "decisions.json")
    )
    out = OutputFile(uri=info.uri, sha256=info.sha256 or "", bytes=info.bytes)
    m = PhaseManifest(video_id=video, run_id=run, phase=Phase.DECISIONS, job=JobName.ASSETS, attempt="manual",
                      inputs=[], outputs=[out], seconds=0, finished_at=datetime.now(UTC))  # fmt: skip
    uri = manifest_uri(args, 0, Phase.DECISIONS)
    storage.write_bytes(uri, m.model_dump_json(indent=2).encode(), "application/json")
    print(f"4-decisions committed: {uri}")


def execute_command(job: JobName, video: str, run: str) -> list[str]:
    raw = job_args(job, video, run).model_dump_json()
    return [
        shutil.which("gcloud") or "gcloud", "run", "jobs", "execute", f"{job.value}-job",
        "--project", PROJECT, "--region", REGION, "--wait",
        f"--update-env-vars=^@^SHREE_JOB_ARGS={raw}",  # ^@^: JSON commas are not separators
    ]  # fmt: skip


def status(storage: Storage, video: str, run: str) -> None:
    args = job_args(JobName.ASSETS, video, run)
    for phase in (Phase.INTAKE, Phase.ANALYSIS, Phase.DECISIONS, Phase.ASSETS):
        uri = manifest_uri(args, 0, phase)
        if storage.stat(uri) is None:
            print(f"{phase.value:12} -")
            continue
        m = PhaseManifest.model_validate_json(storage.read_bytes(uri))
        names = ", ".join(o.uri.rsplit("/", 1)[-1] for o in m.outputs[:8])
        print(f"{phase.value:12} done (attempt {m.attempt}, {m.seconds:.0f} s, ${m.cost_usd:.2f}): {names}")
    from google.cloud import firestore

    snap = firestore.Client(project=PROJECT).collection("runs").document(run).get()
    print(json.dumps(snap.to_dict(), indent=2, default=str) if snap.exists else f"runs/{run}: missing")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("upload-raw")
    p.add_argument("video")
    p.add_argument("--workshop", type=Path, required=True)
    for name in ("create-run", "status"):
        p = sub.add_parser(name)
        p.add_argument("video")
        p.add_argument("run")
    p = sub.add_parser("seed-decisions")
    p.add_argument("video")
    p.add_argument("run")
    p.add_argument("--file", type=Path)
    p = sub.add_parser("execute")
    p.add_argument("job", choices=[j.value for j in PHASES])
    p.add_argument("video")
    p.add_argument("run")
    a = ap.parse_args(argv)

    if a.cmd == "upload-raw":
        upload_raw(GcsStorage(), a.video, a.workshop)
    elif a.cmd == "create-run":
        create_run(a.video, a.run)
    elif a.cmd == "seed-decisions":
        seed_decisions(GcsStorage(), a.video, a.run, a.file or DECISIONS_DIR / f"{a.video}.json")
    elif a.cmd == "execute":
        cmd = execute_command(JobName(a.job), a.video, a.run)
        print(" ".join(cmd[:10]), "...")
        return subprocess.run(cmd, check=False).returncode  # noqa: S603 - fixed program, list args
    elif a.cmd == "status":
        status(GcsStorage(), a.video, a.run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
