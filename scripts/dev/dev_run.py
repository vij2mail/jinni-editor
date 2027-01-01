"""DEV-only helper: run intake, analyze and assets on one recording before the orchestrator (M3) exists.

Everything here targets the project ``jinni-editor-dev`` and nothing else (there is no option to
change it). Every write is create-only, like the jobs: nothing is overwritten.

    upload-raw  VIDEO --workshop DIR     original + proxy + manifest.json (last) to the raw bucket
    create-run  VIDEO RUN                Firestore runs/RUN (the jobs record their status there)
    seed-decisions VIDEO RUN [--file F]  the fixed decisions file as phase 4-decisions (stands in
                  [--cloud]              for the M3 LLM nodes); every B-roll clip must be in the library;
                                         the newest confirmed card-drawing review (review-ui) supplies
                                         card_drawing. For a cloud run (--cloud, or orchestrations/RUN
                                         is marked cloud) card drawing is unverified unless a review
                                         confirms it or the file states "card_drawing_status": "confirmed"
    execute     JOB VIDEO RUN            start intake|analyze|assets|render on Cloud Run with its JobArgs,
                [--tasks N] [--stage S]  wait (render stages: shimmer, pro; none = the final step)
    render      VIDEO RUN [--tasks N]    the whole render in order: shimmer (N tasks), pro (N tasks, when
                                         the effects-plan has a grade or cameras), final (1 task)
    status      VIDEO RUN                which phases have a manifest, and the run's Firestore status
    validate-assets VIDEO RUN            compare the 5-assets package with the approved edit (writes
                                         assets-validation-VIDEO-RUN.json next to where it runs)
    validate-fresh VIDEO RUN             a new recording (no approved edit): check the 5-assets package
                                         against the editing rules (fresh-validation-VIDEO-RUN.json)
    fork-run    VIDEO FROM TO            a new run that reuses FROM's finished intake + analysis: new
                [--through intake|analysis]  manifests (create-only) listing the same immutable files
    verify-cut  VIDEO RUN                every join of the run's cut on its own audio + words: no word
                                         clipped, joins in quiet audio, margins (verify-cut-VIDEO-RUN.json)
    prepare-raw / download-analysis / download-final / qc / report: see scripts/dev/delivery.py
    diagnose-cut VIDEO RUN               which analysis audio (the run's original vs its proxy) gives
                                         the approved trim pauses and keep ranges (needs ffmpeg)

Jobs are started through the Cloud Run Admin API (no gcloud subprocess): on Windows gcloud is a .cmd
file, and cmd.exe re-parses the JSON job arguments (quotes, ^, commas), which broke them.

Each run id gets its own work folder (gs://jinni-editor-dev-shree-work/VIDEO/RUN), so a new run id
starts clean while finished phases of an existing run are skipped by the jobs themselves.
Needs ``gcloud auth application-default login`` and ``gcloud auth login`` on the laptop.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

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
from shree_orchestrator.card_drawing import (
    CardDrawingReviews,
    FirestoreCardDrawingReviews,
    confirmed_decisions,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import delivery

PROJECT = "jinni-editor-dev"  # DEV only, by design
REGION = "us-central1"
RAW = f"gs://{PROJECT}-shree-raw"
WORK = f"gs://{PROJECT}-shree-work"
LIBRARY = f"gs://{PROJECT}-shree-library"
DECISIONS_DIR = Path(__file__).resolve().parent / "decisions"
PHASES = {JobName.INTAKE: Phase.INTAKE, JobName.ANALYZE: Phase.ANALYSIS, JobName.ASSETS: Phase.ASSETS,
          JobName.RENDER: Phase.RENDER}  # fmt: skip
RENDER_TASKS = 8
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
    ref = db.collection("runs").document(run)  # type: ignore[attr-defined]
    if ref.get().exists:
        print(f"runs/{run} already exists (kept)")
        return
    ref.create(doc.model_dump())
    print(f"created runs/{run} in {PROJECT}")


def seed_decisions(
    storage: Storage, video: str, run: str, file: Path, reviews: CardDrawingReviews | None = None,
    *, cloud: bool = False,
) -> None:  # fmt: skip
    """Commit the reviewed decisions file. With ``reviews`` (the CLI reads Firestore), the newest confirmed
    card-drawing review of the recording supplies card_drawing (owner decision Dec 31, 2026). ``cloud``: the
    run is (or is about to be) handed to the cloud flow, so card drawing is unverified unless a review
    confirms it or the file states ``"card_drawing_status": "confirmed"`` (owner decision Dec 31, 19:54).
    The file's bytes are committed as they are when neither changes anything."""
    decisions = EditDecisions.model_validate_json(file.read_text(encoding="utf-8"))
    if decisions.videoId != video:
        raise SystemExit(f"{file.name} is for video {decisions.videoId}, not {video}")
    merged, note = confirmed_decisions(decisions, reviews, cloud=cloud)
    if note:
        print(note)
    changed = merged.card_drawing_status != decisions.card_drawing_status
    if merged.card_drawing_review or changed:  # commit the merged decisions instead of the file's bytes
        import tempfile

        tmp = Path(tempfile.mkdtemp(prefix="decisions-")) / "decisions.json"
        tmp.write_text(merged.model_dump_json(indent=2) + "\n", encoding="utf-8")
        file, decisions = tmp, merged
    missing = [b.clip for b in decisions.broll if storage.stat(join(LIBRARY, b.clip)) is None]
    if missing:
        raise SystemExit("B-roll clips not in the library (seed it first): " + ", ".join(missing))
    args = job_args(JobName.ASSETS, video, run)
    done = manifest_uri(args, 0, Phase.DECISIONS)
    if storage.stat(done) is not None:  # a re-run: the same file is fine, a different one is refused
        m = PhaseManifest.model_validate_json(storage.read_bytes(done))
        if m.outputs and m.outputs[0].sha256 == sha256_file(file):
            print(f"4-decisions already committed (same file): {done}")
            return
        raise SystemExit(f"{run} already has different decisions ({done}); fork a new run to change them")
    info = storage.upload_file(
        file, join(args.work_prefix, Phase.DECISIONS.value, "attempt-manual", "decisions.json")
    )
    out = OutputFile(uri=info.uri, sha256=info.sha256 or "", bytes=info.bytes)
    m = PhaseManifest(video_id=video, run_id=run, phase=Phase.DECISIONS, job=JobName.ASSETS, attempt="manual",
                      inputs=[], outputs=[out], seconds=0, finished_at=datetime.now(UTC))  # fmt: skip
    uri = manifest_uri(args, 0, Phase.DECISIONS)
    storage.write_bytes(uri, m.model_dump_json(indent=2).encode(), "application/json")
    print(f"4-decisions committed: {uri}")


RUN_API = "https://run.googleapis.com/v2"
POLL_S = 20.0
WAIT_MAX_S = 2 * 3600  # job timeout is 1 h, plus Cloud Run's one retry


def run_request(
    job: JobName, video: str, run: str, tasks: int = 1, stage: str | None = None
) -> tuple[str, dict[str, Any]]:
    """(URL, body) for jobs:run with this execution's JobArgs as an environment override."""
    url = f"{RUN_API}/projects/{PROJECT}/locations/{REGION}/jobs/{job.value}-job:run"
    args = JobArgs.model_validate(
        {**job_args(job, video, run).model_dump(), "task_count": tasks, "stage": stage}
    )
    raw = args.model_dump_json()
    body: dict[str, Any] = {
        "overrides": {"containerOverrides": [{"env": [{"name": "SHREE_JOB_ARGS", "value": raw}]}]}
    }
    if tasks != 1:
        body["overrides"]["taskCount"] = tasks
    return url, body


def _session() -> Any:
    import google.auth
    from google.auth.transport.requests import AuthorizedSession

    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    return AuthorizedSession(creds)


def execute(
    job: JobName, video: str, run: str, *, tasks: int = 1, stage: str | None = None, session: Any = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:  # fmt: skip
    """Start the job, wait for its execution to finish; 0 when every task succeeded."""
    session = session or _session()
    url, body = run_request(job, video, run, tasks, stage)
    r = session.post(url, json=body, timeout=60)
    if r.status_code != 200:
        print(f"could not start {job.value}-job: HTTP {r.status_code} {r.text[:500]}")
        return 1
    op = r.json()
    execution = (op.get("metadata") or {}).get("name", "?")
    print(f"started {execution.rsplit('/', 1)[-1]} ({job.value}-job, {PROJECT}); waiting...", flush=True)
    waited = 0.0
    while not op.get("done"):
        if waited > WAIT_MAX_S:
            print("still running after 2 h; check the execution in the Cloud console")
            return 1
        sleep(POLL_S)
        waited += POLL_S
        r = session.get(f"{RUN_API}/{op['name']}", timeout=60)
        r.raise_for_status()
        op = r.json()
    if "error" in op:
        print(f"{job.value}-job failed: {op['error'].get('message', op['error'])}")
        return 1
    ex = op.get("response") or {}
    ok, failed = ex.get("succeededCount", 0), ex.get("failedCount", 0)
    print(f"{job.value}-job finished: {ok} task(s) succeeded, {failed} failed")
    return 0 if failed == 0 and ok >= tasks else 1


def render_stages(storage: Storage, video: str, run: str) -> list[str | None]:
    """shimmer, [pro,] final: pro only when the run's effects-plan has a grade or virtual cameras."""
    args = job_args(JobName.ASSETS, video, run)
    m = PhaseManifest.model_validate_json(storage.read_bytes(manifest_uri(args, 0, Phase.ASSETS)))
    plan_uri = next(o.uri for o in m.outputs if o.uri.endswith("/effects-plan.json"))
    pro = json.loads(storage.read_bytes(plan_uri)).get("pro") or {}
    has_pro = pro.get("camera", {}).get("enabled") or pro.get("grade", {}).get("enabled")
    return ["shimmer", "pro", None] if has_pro else ["shimmer", None]


def render_all(storage: Storage, video: str, run: str, tasks: int, **kw: Any) -> int:
    for stage in render_stages(storage, video, run):
        n = tasks if stage else 1
        print(f"--- render {stage or 'final'} ({n} task(s))", flush=True)
        if (code := execute(JobName.RENDER, video, run, tasks=n, stage=stage, **kw)) != 0:
            return code
    return 0


def fork_run(
    storage: Storage, video: str, src_run: str, dst_run: str, through: Phase = Phase.ANALYSIS
) -> None:
    """Reuse src_run's finished phases (intake, and analysis unless through=intake) in dst_run.

    Nothing is copied or changed: dst_run gets new manifests (create-only) that list the same files,
    with their SHA-256s, under src_run's folder. Jobs read files by the URIs in the manifests, so
    assets-job in dst_run uses them as they are; the dst_run phases after ``through`` start empty."""
    if src_run == dst_run:
        raise SystemExit("FROM and TO must differ")
    phases = [Phase.INTAKE] if through is Phase.INTAKE else [Phase.INTAKE, Phase.ANALYSIS]
    src, dst = job_args(JobName.ASSETS, video, src_run), job_args(JobName.ASSETS, video, dst_run)
    for phase in phases:
        m = PhaseManifest.model_validate_json(storage.read_bytes(manifest_uri(src, 0, phase)))
        forked = m.model_copy(update={"run_id": dst_run, "attempt": f"fork:{src_run}:{m.attempt}",
                                      "finished_at": datetime.now(UTC), "cost_usd": 0.0})  # fmt: skip
        uri = manifest_uri(dst, 0, phase)
        storage.write_bytes(uri, forked.model_dump_json(indent=2).encode(), "application/json")
        print(f"{phase.value}: {len(m.outputs)} file(s) of {src_run} reused by {dst_run} ({uri})")


def diagnose_cut(storage: Storage, video: str, run: str, work: Path) -> dict[str, Any]:
    """Trim pauses and keep ranges from the run's analysis audio (the original) and from its proxy,
    each compared with the approved edit. The approved Gemini/Cancer cuts were made on proxy audio."""
    from shree_media.audio import Variant, extract_speech
    from shree_media.pauses import detect_pauses
    from shree_media.plan import cut
    from shree_media.probe import probe

    fix = FIXTURES / video
    approved_keeps = [
        (k["start"], k["end"])
        for k in json.loads((fix / "plan_v3.json").read_text(encoding="utf-8"))["keepRanges"]
    ]
    a = job_args(JobName.ASSETS, video, run)
    intake = {
        o.uri.rsplit("/", 1)[-1]: o
        for o in PhaseManifest.model_validate_json(
            storage.read_bytes(manifest_uri(a, 0, Phase.INTAKE))
        ).outputs
    }
    assets = PhaseManifest.model_validate_json(storage.read_bytes(manifest_uri(a, 0, Phase.ASSETS)))
    eff = json.loads(
        storage.read_bytes(next(o.uri for o in assets.outputs if o.uri.endswith("/effects-plan.json")))
    )
    protected = [(p["start"], p["end"]) for p in eff["protected_sections"]]  # as plan.build protects them
    decided = PhaseManifest.model_validate_json(storage.read_bytes(manifest_uri(a, 0, Phase.DECISIONS)))
    decisions = EditDecisions.model_validate_json(storage.read_bytes(decided.outputs[0].uri))
    retakes = [(r.start, r.end) for r in decisions.retakes]
    duration = eff["timeline"]["source_duration"]
    fps = float(eff["fps"])
    work.mkdir(parents=True, exist_ok=True)
    original = work / "audio_plain_original.wav"
    if not original.exists():
        storage.download_file(intake["audio_plain.wav"].uri, original)
    proxy_wav = work / "audio_plain_proxy.wav"
    if not proxy_wav.exists():
        proxy = work / "proxy.mp4"
        if not proxy.exists():
            storage.download_file(intake["proxy.mp4"].uri, proxy)
        extract_speech(proxy, proxy_wav, variant=Variant.PLAIN, audio_offset=probe(proxy).audio_offset)

    def frames(x: float) -> float:
        return round(abs(x) * fps, 1)

    report: dict[str, Any] = {"video": video, "run": run}
    for name, wav in (("original", original), ("proxy", proxy_wav)):
        trim = detect_pauses(
            wav, noise_db=cut.TRIM_NOISE_DB, min_duration=cut.TRIM_MIN_PAUSE_S, duration=duration
        )
        keeps = cut.keep_ranges(duration, fps, cut.removals(trim, protected, retakes))
        moved = [
            {"keep": i, "ours": k, "approved": g, "frames": max(frames(k[0] - g[0]), frames(k[1] - g[1]))}
            for i, (k, g) in enumerate(zip(keeps, approved_keeps, strict=False))
            if max(frames(k[0] - g[0]), frames(k[1] - g[1])) > 1
        ]
        report[name] = {
            "trim_pauses": len(trim),
            "keep_ranges": len(keeps),
            "approved_keep_ranges": len(approved_keeps),
            "moved_more_than_1_frame": moved,
            "trim": trim,
        }
        largest = max((m["frames"] for m in moved), default=0)
        state = (
            "matches the approved cut (all edges within 1 frame)"
            if not moved and len(keeps) == len(approved_keeps)
            else f"{len(moved)} keep edge(s) moved; largest {largest} frames"
        )
        print(f"{name:9} audio: {len(trim)} trim pauses, {len(keeps)} keep ranges -> {state}")
        for m in moved:
            print(f"          keep {m['keep']}: ours {m['ours']} approved {m['approved']} ({m['frames']} fr)")
    o, pr = report["original"]["trim"], report["proxy"]["trim"]
    only_o = [x for x in o if not any(abs(x[0] - y[0]) < 0.05 and abs(x[1] - y[1]) < 0.05 for y in pr)]
    only_p = [y for y in pr if not any(abs(x[0] - y[0]) < 0.05 and abs(x[1] - y[1]) < 0.05 for x in o)]
    report["trim_pauses_differ"] = {"original_only": only_o, "proxy_only": only_p}
    print(f"trim pauses that differ: original-only {only_o}; proxy-only {only_p}")
    out = Path(f"cut-diagnosis-{video}-{run}.json")
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"report: {out.resolve()}")
    return report


FIXTURES = Path(__file__).resolve().parents[2] / "contracts" / "tests" / "fixtures"
ACCEPTED = Path(__file__).resolve().parents[2] / "evals" / "accepted_differences"
#: the channel's approved Shimmer settings are the same for every video; read from this approved package
SHIMMER_REFERENCE = "fd8bc9bdad744be4b90b29f5220e784a"


def validate_assets(
    storage: Storage, video: str, run: str, out_dir: Path = Path(), accepted_dir: Path = ACCEPTED
) -> int:
    """Compare the run's 5-assets package with the approved edit in contracts/tests/fixtures/VIDEO,
    then apply the reviewed accepted differences in evals/accepted_differences/VIDEO.json (if any)."""
    from shree_jobs import acceptance
    from shree_jobs.compare import compare, verdict

    fix = FIXTURES / video
    if not (fix / "effects-plan_v3.json").is_file():
        raise SystemExit(f"no approved edit in the repo for {video} (golden videos only)")
    args = job_args(JobName.ASSETS, video, run)
    m = PhaseManifest.model_validate_json(storage.read_bytes(manifest_uri(args, 0, Phase.ASSETS)))
    top = {o.uri.rsplit("/", 1)[-1]: o.uri for o in m.outputs if "/assets/" not in o.uri}

    def load(name: str) -> str:
        return storage.read_bytes(top[name]).decode("utf-8")

    def fixture(name: str) -> dict[str, Any]:
        return dict(json.loads((fix / name).read_text(encoding="utf-8")))

    pro = fix / "effects-plan_pro.json"
    checks = compare(
        json.loads(load("effects-plan.json")), json.loads(load("plan.json")),
        fixture("effects-plan_v3.json"), fixture("plan_v3.json"),
        srt=load("subtitles.srt"), validation=json.loads(load("validation.json")),
        approved_pro=fixture(pro.name) if pro.is_file() else None,
    )  # fmt: skip
    acc_file = accepted_dir / f"{video}.json"
    checks, used = acceptance.apply(checks, acceptance.load(acc_file))
    result = verdict(checks)
    width = max(len(c.name) for c in checks)
    for c in checks:
        print(f"{c.status:8}  {c.name:{width}}  {c.detail}")
    print(f"assets validation for {video} / {run}: {result}")
    report = {
        "video": video, "run": run, "manifest": manifest_uri(args, 0, Phase.ASSETS), "result": result,
        "checks": [c.__dict__ for c in checks], "checked_at": datetime.now(UTC).isoformat(),
        "accepted_differences_file": str(acc_file) if acc_file.is_file() else None,
        "accepted": [a.model_dump(mode="json") for a in used],
    }  # fmt: skip
    path = out_dir / f"assets-validation-{video}-{run}.json"
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"report: {path.resolve()}")
    return 0 if result != "FAIL" else 1


def validate_fresh(storage: Storage, video: str, run: str, out_dir: Path = Path()) -> int:
    """Check the run's 5-assets package against the channel's editing rules (shree_jobs.freshcheck):
    for a recording with no approved edit. Uses only this run's decisions, analysis and outputs; the
    approved Shimmer settings are the channel's (taken from the approved packages, as seed_library does)."""
    from shree_contracts import Words
    from shree_contracts.analysis import Pauses
    from shree_jobs.compare import verdict
    from shree_jobs.freshcheck import check

    a = job_args(JobName.ASSETS, video, run)

    def outputs(phase: Phase) -> dict[str, str]:
        m = PhaseManifest.model_validate_json(storage.read_bytes(manifest_uri(a, 0, phase)))
        return {o.uri.rsplit("/", 1)[-1]: o.uri for o in m.outputs if "/assets/" not in o.uri}

    assets, analysis = outputs(Phase.ASSETS), outputs(Phase.ANALYSIS)

    def load(uri: str) -> Any:
        return json.loads(storage.read_bytes(uri))

    decisions = EditDecisions.model_validate_json(
        storage.read_bytes(next(iter(outputs(Phase.DECISIONS).values())))
    )
    words = Words.model_validate_json(storage.read_bytes(analysis["words.json"]))
    pauses = Pauses.model_validate_json(storage.read_bytes(analysis["pauses.json"]))
    shimmer = json.loads((FIXTURES / SHIMMER_REFERENCE / "effects-plan_v3.json").read_text(encoding="utf-8"))
    checks = check(
        load(assets["effects-plan.json"]), load(assets["plan.json"]), decisions,
        srt=storage.read_bytes(assets["subtitles.srt"]).decode("utf-8"),
        validation=load(assets["validation.json"]),
        pauses=[(p.start, p.end) for p in pauses.pauses],
        words=[(w.text, w.start, w.end) for w in words.words],
        approved_shimmer=shimmer["beauty"]["parameters"],
    )  # fmt: skip
    result = verdict(checks)
    width = max(len(c.name) for c in checks)
    for c in checks:
        print(f"{c.status:8}  {c.name:{width}}  {c.detail}")
    print(f"fresh-video validation for {video} / {run}: {result}")
    print("next: verify-cut (narration never clipped, on the original's audio)")
    report = {
        "video": video, "run": run, "manifest": manifest_uri(a, 0, Phase.ASSETS), "result": result,
        "checks": [c.__dict__ for c in checks], "checked_at": datetime.now(UTC).isoformat(),
    }  # fmt: skip
    path = out_dir / f"fresh-validation-{video}-{run}.json"
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"report: {path.resolve()}")
    return 0 if result != "FAIL" else 1


def verify_cut(storage: Storage, video: str, run: str, out_dir: Path = Path()) -> int:
    """Every join of the run's cut against the run's own audio and words (shree_jobs.cutcheck)."""
    from shree_contracts import Words
    from shree_jobs.cutcheck import check_joins, room_tone
    from shree_media.audio import load_wav

    a = job_args(JobName.ASSETS, video, run)

    def outputs(phase: Phase) -> dict[str, str]:
        m = PhaseManifest.model_validate_json(storage.read_bytes(manifest_uri(a, 0, phase)))
        return {o.uri.rsplit("/", 1)[-1]: o.uri for o in m.outputs if "/assets/" not in o.uri}

    plan = json.loads(storage.read_bytes(outputs(Phase.ASSETS)["plan.json"]))
    keeps = [(k["start"], k["end"]) for k in plan["keepRanges"]]
    words = Words.model_validate_json(storage.read_bytes(outputs(Phase.ANALYSIS)["words.json"]))
    work = Path(f".diagnose-{video}-{run}")
    work.mkdir(exist_ok=True)
    wav = work / "audio_plain_original.wav"
    if not wav.exists():
        storage.download_file(outputs(Phase.INTAKE)["audio_plain.wav"], wav)
    x, sr = load_wav(wav)
    joins = check_joins(keeps, x, sr, [(w.text, w.start, w.end) for w in words.words])
    floor, speech = room_tone(x, sr)
    print(f"room tone {floor:.1f} dB RMS; speech energy above {speech:.1f} dB")
    for j in joins:
        words_note = f"  CLIPPED {j.clipped_words}" if j.clipped_words else ""
        if j.timestamp_overlaps:
            words_note += f"  timestamps overlap (audio is room tone): {j.timestamp_overlaps}"
        print(
            f"{j.status:4} join {j.index:2} {j.out_point:9.3f} -> {j.in_point:9.3f}"
            f"  removed {j.removed_max_rms_db:6.1f} dB"
            f"  peaks {j.out_peak_dbfs:6.1f}/{j.in_peak_dbfs:6.1f} dBFS"
            f"  speech margins {j.margin_out_s}/{j.margin_in_s} s"
            f" (words {j.word_margin_out_s}/{j.word_margin_in_s})"
            f"  heard {j.heard_pause_s} s  {j.reason}{words_note}"
        )
    statuses = {j.status for j in joins}
    result = "FAIL" if "FAIL" in statuses else "WARN" if "WARN" in statuses else "PASS"
    print(f"cut check for {video} / {run}: {result} ({len(joins)} joins)")
    path = out_dir / f"verify-cut-{video}-{run}.json"
    report = {"video": video, "run": run, "result": result, "keep_ranges": keeps,
              "room_tone_db": round(floor, 1), "speech_threshold_db": round(speech, 1),
              "joins": [j.as_dict() for j in joins]}  # fmt: skip
    path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"report: {path.resolve()}")
    return 1 if result == "FAIL" else 0


def status(storage: Storage, video: str, run: str) -> None:
    args = job_args(JobName.ASSETS, video, run)
    for phase in (Phase.INTAKE, Phase.ANALYSIS, Phase.DECISIONS, Phase.ASSETS, Phase.RENDER):
        if phase is Phase.RENDER:
            for stage in ("shimmer", "pro"):
                n = sum(1 for u in storage.list(f"{args.work_prefix}/{phase.value}/{stage}/")
                        if u.rsplit("/", 1)[-1].startswith("manifest"))  # fmt: skip
                print(f"{phase.value + '/' + stage:16} {n} task manifest(s)")
        uri = manifest_uri(args, 0, phase)
        if storage.stat(uri) is None:
            print(f"{phase.value:16} -")
            continue
        m = PhaseManifest.model_validate_json(storage.read_bytes(uri))
        names = ", ".join(o.uri.rsplit("/", 1)[-1] for o in m.outputs[:8])
        print(f"{phase.value:16} done (attempt {m.attempt}, {m.seconds:.0f} s, ${m.cost_usd:.2f}): {names}")
    from google.cloud import firestore

    snap = firestore.Client(project=PROJECT).collection("runs").document(run).get()
    print(json.dumps(snap.to_dict(), indent=2, default=str) if snap.exists else f"runs/{run}: missing")


def _utf8_output() -> None:
    """Reports print Hindi words and '•'. Redirected to a file on Windows (``*> out.txt``), Python
    writes cp1252 and stops with UnicodeEncodeError; write UTF-8 instead."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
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
    p.add_argument(
        "--cloud",
        action="store_true",
        help="the run will be handed to the cloud flow (new cloud runs: card drawing unverified unless "
        "confirmed); implied when orchestrations/RUN is already marked cloud",
    )
    p = sub.add_parser("execute")
    p.add_argument("job", choices=[j.value for j in PHASES])
    p.add_argument("video")
    p.add_argument("run")
    p.add_argument("--tasks", type=int, default=1, help="parallel tasks (render chunks)")
    p.add_argument("--stage", choices=["shimmer", "pro"], help="render stage (none = the final step)")
    p = sub.add_parser("render")
    p.add_argument("video")
    p.add_argument("run")
    p.add_argument("--tasks", type=int, default=RENDER_TASKS)
    for name in ("validate-assets", "validate-fresh"):
        p = sub.add_parser(name)
        p.add_argument("video")
        p.add_argument("run")
    p = sub.add_parser("fork-run")
    p.add_argument("video")
    p.add_argument("src_run", metavar="FROM")
    p.add_argument("dst_run", metavar="TO")
    p.add_argument("--through", choices=["intake", "analysis"], default="analysis")
    p = sub.add_parser("verify-cut")
    p.add_argument("video")
    p.add_argument("run")
    p = sub.add_parser("diagnose-cut")
    p.add_argument("video")
    p.add_argument("run")
    # delivery (scripts/dev/delivery.py)
    p = sub.add_parser("prepare-raw")
    p.add_argument("recording", type=Path)
    p.add_argument("--workshop", type=Path, required=True)
    p = sub.add_parser("download-analysis")
    p.add_argument("video")
    p.add_argument("run")
    p.add_argument("--to", type=Path, required=True)
    p = sub.add_parser("download-final")
    p.add_argument("video")
    p.add_argument("run")
    p.add_argument("--as", dest="name", required=True)
    p.add_argument("--to", type=Path, default=Path())
    p = sub.add_parser("qc")
    p.add_argument("video")
    p.add_argument("run")
    p.add_argument("--original", type=Path, required=True)
    p.add_argument("--final", type=Path, required=True)
    p.add_argument(
        "--face-model",
        type=Path,
        default=delivery.FACE_MODEL,
        help="MediaPipe face landmarker (skin/eye regions)",
    )
    p.add_argument("--out", type=Path, default=Path(), help="where the report goes")
    p = sub.add_parser("report")
    p.add_argument("video")
    p.add_argument("run")
    a = ap.parse_args(argv)

    if a.cmd == "upload-raw":
        upload_raw(GcsStorage(), a.video, a.workshop)
    elif a.cmd == "create-run":
        create_run(a.video, a.run)
    elif a.cmd == "seed-decisions":
        from shree_orchestrator.state import FirestoreMirror

        cloud = a.cloud or FirestoreMirror(project=PROJECT).is_cloud(a.run)
        seed_decisions(GcsStorage(), a.video, a.run, a.file or DECISIONS_DIR / f"{a.video}.json",
                       FirestoreCardDrawingReviews(project=PROJECT), cloud=cloud)  # fmt: skip
    elif a.cmd == "execute":
        return execute(JobName(a.job), a.video, a.run, tasks=a.tasks, stage=a.stage)
    elif a.cmd == "render":
        return render_all(GcsStorage(), a.video, a.run, a.tasks)
    elif a.cmd == "fork-run":
        through = Phase.INTAKE if a.through == "intake" else Phase.ANALYSIS
        fork_run(GcsStorage(), a.video, a.src_run, a.dst_run, through)
        create_run(a.video, a.dst_run)
    elif a.cmd == "verify-cut":
        return verify_cut(GcsStorage(), a.video, a.run)
    elif a.cmd == "diagnose-cut":
        diagnose_cut(GcsStorage(), a.video, a.run, Path(f".diagnose-{a.video}-{a.run}"))
    elif a.cmd == "validate-assets":
        return validate_assets(GcsStorage(), a.video, a.run)
    elif a.cmd == "validate-fresh":
        return validate_fresh(GcsStorage(), a.video, a.run)
    elif a.cmd == "status":
        status(GcsStorage(), a.video, a.run)
    elif a.cmd == "prepare-raw":
        print(delivery.prepare_raw(a.recording, a.workshop))
    elif a.cmd == "download-analysis":
        delivery.download_analysis(GcsStorage(), a.video, a.run, a.to)
    elif a.cmd == "download-final":
        delivery.download_final(GcsStorage(), a.video, a.run, a.name, a.to)
    elif a.cmd == "qc":
        return delivery.qc(GcsStorage(), a.video, a.run, a.original, a.final, a.out, a.face_model)
    elif a.cmd == "report":
        r = delivery.report(GcsStorage(), a.video, a.run)
        Path(f"report-{a.video}-{a.run}.json").write_text(json.dumps(r, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
