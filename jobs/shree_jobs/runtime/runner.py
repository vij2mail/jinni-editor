"""Run one job task: status -> work -> outputs -> phase manifest -> status -> job event.

Layout under ``JobArgs.work_prefix`` (the video's folder in the work bucket)::

    <phase>/manifest.json                      written last, once: the phase is complete
    <phase>/manifest.task-NNN.json             instead, one per task when task_count > 1
    <phase>/attempt-<a>.<t>/[task-NNN/]<file>  outputs of orchestrator attempt a, Cloud Run attempt t
    <phase>/<stage>/...                        the same, for a parallel step inside a phase (JobArgs.stage)

Every write is create-only. A retry writes into its own attempt folder, so it never meets a half-
written file from the attempt that failed; the manifest decides which attempt counts. If the manifest
already exists (the job ran before, or a parallel run won) and its outputs check out, the task is
SKIPPED and announces the same outputs again.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError
from shree_contracts import JobArgs, JobEvent, JobStatus, OutputFile, Phase, PhaseManifest

from shree_jobs.runtime.events import EventPublisher
from shree_jobs.runtime.status import RunDocMissingError, StatusStore
from shree_jobs.runtime.storage import (
    AlreadyExistsError,
    IntegrityError,
    Storage,
    download_verified,
    join,
    sha256_bytes,
    sha256_file,
)

ERROR_MAX = 2000
ARGS_ENV = "SHREE_JOB_ARGS"


def phase_dir(args: JobArgs, phase: Phase | None = None, stage: str | None = None) -> str:
    """``<work_prefix>/<phase>[/<stage>]``; without ``phase``, this execution's own phase and stage."""
    if phase is None:
        phase, stage = args.phase, args.stage
    base = join(args.work_prefix, phase.value)
    return join(base, stage) if stage else base


def manifest_uri(args: JobArgs, task_index: int, phase: Phase | None = None, stage: str | None = None) -> str:
    name = "manifest.json" if args.task_count == 1 else f"manifest.task-{task_index:03d}.json"
    return join(phase_dir(args, phase, stage), name)


@dataclass
class TaskEnv:
    """Cloud Run's per-task variables (all 0 when run by hand)."""

    index: int = 0
    attempt: int = 0
    count: int = 1

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> TaskEnv:
        env = os.environ if env is None else env
        return cls(
            index=int(env.get("CLOUD_RUN_TASK_INDEX", "0")),
            attempt=int(env.get("CLOUD_RUN_TASK_ATTEMPT", "0")),
            count=int(env.get("CLOUD_RUN_TASK_COUNT", "1")),
        )


@dataclass
class JobContext:
    """What a job's work function gets. Put every output file under ``out_dir``."""

    args: JobArgs
    task: TaskEnv
    storage: Storage
    work_dir: Path
    inputs: list[OutputFile] = field(default_factory=list)
    cost_usd: float = 0.0

    @property
    def out_dir(self) -> Path:
        return self.work_dir / "out"

    @property
    def in_dir(self) -> Path:
        return self.work_dir / "in"

    def phase_manifest(self, phase: Phase, task_index: int = 0, task_count: int = 1) -> PhaseManifest:
        """The manifest of an earlier phase of this video (it must exist)."""
        args = self.args.model_copy(update={"task_count": task_count})
        data = self.storage.read_bytes(manifest_uri(args, task_index, phase))
        return PhaseManifest.model_validate_json(data)

    def stage_manifests(self, phase: Phase, stage: str) -> list[PhaseManifest]:
        """Every task manifest of a parallel stage (``<phase>/<stage>/manifest[.task-NNN].json``),
        in task order; all tasks of one execution must agree on the task count and all be there."""
        prefix = phase_dir(self.args, phase, stage) + "/"
        uris = [u for u in self.storage.list(prefix) if u.rsplit("/", 1)[-1].startswith("manifest")
                and "/" not in u[len(prefix):]]  # fmt: skip
        found = sorted(
            (PhaseManifest.model_validate_json(self.storage.read_bytes(u)) for u in uris),
            key=lambda m: m.task_index,
        )
        if not found:
            raise FileNotFoundError(f"no manifests under {prefix}")
        count = found[0].task_count
        if [m.task_index for m in found] != list(range(count)) or any(m.task_count != count for m in found):
            raise RuntimeError(f"{prefix}: tasks {[m.task_index for m in found]} of {count} are not complete")
        return found

    def fetch(self, f: OutputFile, name: str | None = None) -> Path:
        """Download an earlier output into ``in_dir``, check its SHA-256 and record it as an input."""
        dest = self.in_dir / (name or f.uri.rsplit("/", 1)[-1])
        download_verified(self.storage, f.uri, dest, f.sha256)
        self.inputs.append(f)
        return dest

    def fetch_uri(self, uri: str, sha256: str | None = None, name: str | None = None) -> Path:
        """Download any object (e.g. the raw upload) into ``in_dir`` and record it as an input. With
        ``sha256`` the copy must match it; without, its hash is computed and recorded."""
        dest = self.in_dir / (name or uri.rsplit("/", 1)[-1])
        if sha256 is not None:
            download_verified(self.storage, uri, dest, sha256)
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            self.storage.download_file(uri, dest)
            sha256 = sha256_file(dest)
        self.inputs.append(OutputFile(uri=uri, sha256=sha256, bytes=dest.stat().st_size))
        return dest

    def read_input(self, uri: str) -> bytes:
        """Read a small object and record it (with its computed hash) as an input."""
        data = self.storage.read_bytes(uri)
        self.inputs.append(OutputFile(uri=uri, sha256=sha256_bytes(data), bytes=len(data)))
        return data


Work = Callable[[JobContext], None]


def _now() -> datetime:
    return datetime.now(UTC)


def _check_outputs(storage: Storage, manifest: PhaseManifest) -> None:
    for f in manifest.outputs:
        info = storage.stat(f.uri)
        if info is None:
            raise IntegrityError(f"manifest lists {f.uri} but it does not exist")
        if info.bytes != f.bytes or info.sha256 != f.sha256:
            raise IntegrityError(f"{f.uri} does not match the manifest (bytes/SHA-256)")


def _existing_manifest(storage: Storage, uri: str) -> PhaseManifest | None:
    if storage.stat(uri) is None:
        return None
    manifest = PhaseManifest.model_validate_json(storage.read_bytes(uri))
    _check_outputs(storage, manifest)
    return manifest


def _upload_outputs(ctx: JobContext, attempt: str) -> list[OutputFile]:
    base = join(phase_dir(ctx.args), f"attempt-{attempt}")
    if ctx.args.task_count > 1:
        base = join(base, f"task-{ctx.task.index:03d}")
    outputs = []
    for local in sorted(p for p in ctx.out_dir.rglob("*") if p.is_file()):
        rel = local.relative_to(ctx.out_dir).as_posix()
        info = ctx.storage.upload_file(local, join(base, rel))
        assert info.sha256 is not None
        outputs.append(OutputFile(uri=info.uri, sha256=info.sha256, bytes=info.bytes))
    return outputs


def run_task(
    args: JobArgs,
    work: Work,
    *,
    storage: Storage,
    status: StatusStore,
    events: EventPublisher,
    task: TaskEnv | None = None,
    scratch: Path | None = None,
) -> JobStatus:
    """Run ``work`` for one task. Returns SUCCEEDED/SKIPPED; on failure records it, announces it and
    re-raises (so the process exits non-zero and Cloud Run may retry)."""
    task = task or TaskEnv()
    if task.count != args.task_count:
        raise ValueError(f"Cloud Run started {task.count} task(s) but JobArgs.task_count={args.task_count}")
    attempt = f"{args.attempt}.{task.attempt}"
    # parallel stages and multi-task executions are tracked by the orchestrator from their events
    track = args.task_count == 1 and args.stage is None
    started = time.monotonic()
    m_uri = manifest_uri(args, task.index)
    outputs: list[OutputFile] = []
    cost = 0.0

    def announce(result: JobStatus, error: str | None = None, permanent: bool = False,
                 run_doc: bool = True) -> None:  # fmt: skip
        at = _now()
        if track and run_doc:
            status.finish(args.run_id, args.phase, result, at, cost)
        events.publish(
            JobEvent(
                video_id=args.video_id,
                run_id=args.run_id,
                phase=args.phase,
                job=args.job,
                status=result,
                outputs=outputs,
                seconds=round(time.monotonic() - started, 3),
                cost_usd=cost,
                error=error,
                permanent=permanent,
                finished_at=at,
                task_index=task.index,
                task_attempt=task.attempt,
                stage=args.stage,
            )
        )

    try:
        if track:
            status.start(args.run_id, args.phase, _now())
        done = _existing_manifest(storage, m_uri)
        if done is None:
            with tempfile.TemporaryDirectory(prefix=f"{args.job.value}-", dir=scratch) as tmp:
                ctx = JobContext(args=args, task=task, storage=storage, work_dir=Path(tmp))
                ctx.out_dir.mkdir()
                ctx.in_dir.mkdir()
                work(ctx)
                outputs = _upload_outputs(ctx, attempt)
                cost = ctx.cost_usd
                manifest = PhaseManifest(
                    video_id=args.video_id,
                    run_id=args.run_id,
                    phase=args.phase,
                    job=args.job,
                    task_index=task.index,
                    task_count=args.task_count,
                    stage=args.stage,
                    attempt=attempt,
                    inputs=ctx.inputs,
                    outputs=outputs,
                    seconds=round(time.monotonic() - started, 3),
                    cost_usd=cost,
                    finished_at=_now(),
                )
            try:
                storage.write_bytes(m_uri, manifest.model_dump_json(indent=2).encode(), "application/json")
            except AlreadyExistsError:
                done = _existing_manifest(storage, m_uri)  # a parallel run finished first: use its result
        if done is not None:
            outputs, cost = done.outputs, 0.0
            announce(JobStatus.SKIPPED)
            return JobStatus.SKIPPED
        announce(JobStatus.SUCCEEDED)
        return JobStatus.SUCCEEDED
    except BaseException as exc:
        error = f"{type(exc).__name__}: {exc}"[:ERROR_MAX]
        permanent = getattr(exc, "permanent", False) is True
        _record_spent(storage, args, task, round(time.monotonic() - started, 3), error, permanent)
        try:
            if permanent:  # recorded first, so the orchestrator never retries it, whatever happens next
                _record_permanent_failure(storage, args, task, error)
            announce(JobStatus.FAILED, error, permanent, run_doc=not isinstance(exc, RunDocMissingError))
        except Exception as report_exc:
            print(f"could not record the failure: {report_exc!r}", file=sys.stderr)
            raise exc from report_exc
        if permanent:
            # Deterministic (invalid media, wrong upload, integrity): the task ends without an error exit,
            # so Cloud Run does not retry it, and the orchestrator reads the record and stops the run.
            print(f"PERMANENT FAILURE (not retried): {error}", file=sys.stderr)
            return JobStatus.FAILED
        raise


def failure_uri(args: JobArgs, task_index: int) -> str:
    """``<phase>[/<stage>]/attempt-<n>.failed-task-<i>.json``: a deterministic failure of one task."""
    folder = manifest_uri(args.model_copy(update={"task_count": 1}), 0).rsplit("/", 1)[0]
    return f"{folder}/attempt-{args.attempt}.failed-task-{task_index:03d}.json"


def spent_uri(args: JobArgs, task: TaskEnv) -> str:
    """``<phase>[/<stage>]/attempt-<n>.spent-task-<i>.<task attempt>.json``: the seconds a failed task
    attempt ran. No manifest is written for it, so without this record its compute is invisible to the
    cost model (Dec 2026: a failed parity analysis reported $0)."""
    folder = manifest_uri(args.model_copy(update={"task_count": 1}), 0).rsplit("/", 1)[0]
    return f"{folder}/attempt-{args.attempt}.spent-task-{task.index:03d}.{task.attempt}.json"


def _record_spent(storage: Storage, args: JobArgs, task: TaskEnv, seconds: float, error: str,
                  permanent: bool) -> None:  # fmt: skip
    """Best effort (create-only): a failure to record never hides the task's own error. A task killed
    from outside (timeout, out of memory) cannot record itself: the bill still has it."""
    record = {"job": args.job.value, "task_index": task.index, "task_attempt": task.attempt,
              "seconds": seconds, "error": error, "permanent": permanent,
              "at": _now().isoformat()}  # fmt: skip
    try:
        storage.write_bytes(spent_uri(args, task), json.dumps(record, indent=2).encode(), "application/json")
    except Exception as e:
        print(f"could not record the failed attempt's seconds: {e!r}", file=sys.stderr)


def _record_permanent_failure(storage: Storage, args: JobArgs, task: TaskEnv, error: str) -> None:
    record = {"error": error, "permanent": True, "job": args.job.value, "task_index": task.index,
              "task_attempt": task.attempt, "at": _now().isoformat()}  # fmt: skip
    with contextlib.suppress(AlreadyExistsError):  # this task's failure is already on record
        storage.write_bytes(
            failure_uri(args, task.index), json.dumps(record, indent=2).encode(), "application/json"
        )


def load_args(argv: list[str], env: Mapping[str, str] | None = None) -> JobArgs:
    """JobArgs from ``--args-json '<json>'`` or the SHREE_JOB_ARGS variable (the orchestrator sets one
    per execution through Cloud Run's overrides)."""
    env = os.environ if env is None else env
    raw = None
    if "--args-json" in argv:
        i = argv.index("--args-json")
        if i + 1 >= len(argv):
            raise SystemExit("--args-json needs a value")
        raw = argv[i + 1]
    elif env.get(ARGS_ENV):
        raw = env[ARGS_ENV]
    if raw is None:
        raise SystemExit(f"job arguments missing: pass --args-json '<json>' or set {ARGS_ENV}")
    try:
        return JobArgs.model_validate(json.loads(raw))
    except (json.JSONDecodeError, ValidationError) as e:
        raise SystemExit(f"invalid job arguments: {e}") from e
