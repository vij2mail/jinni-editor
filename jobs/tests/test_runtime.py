"""Job runtime (M2-02): create-only storage, phase manifest, status and events."""

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import pytest
from shree_contracts import JobArgs, JobEvent, JobName, JobStatus, OutputFile, Phase, PhaseManifest
from shree_jobs.runtime import (
    AlreadyExistsError,
    FirestoreStatus,
    GcsStorage,
    IntegrityError,
    JobContext,
    LocalStorage,
    MemoryEvents,
    MemoryStatus,
    PubSubEvents,
    TaskEnv,
    load_args,
    manifest_uri,
    run_task,
)
from shree_jobs.runtime.storage import download_verified, sha256_bytes, split_uri

VIDEO = "806f84b81b9a403ba2d08a430cd56f2c"
RUN = "run-0001"
PREFIX = f"gs://p-shree-work/{VIDEO}"


def make_args(**kw: object) -> JobArgs:
    base: dict[str, object] = {
        "job": JobName.ANALYZE,
        "video_id": VIDEO,
        "run_id": RUN,
        "phase": Phase.ANALYSIS,
        "work_prefix": PREFIX,
    }
    base.update(kw)
    return JobArgs.model_validate(base)


@pytest.fixture
def env(tmp_path: Path) -> tuple[LocalStorage, MemoryStatus, MemoryEvents]:
    return LocalStorage(tmp_path / "gcs"), MemoryStatus([RUN]), MemoryEvents()


def write_two(ctx: JobContext) -> None:
    (ctx.out_dir / "pauses.json").write_text('{"pauses": []}', encoding="utf-8")
    (ctx.out_dir / "sub").mkdir()
    (ctx.out_dir / "sub" / "words.json").write_bytes(b"[]")
    ctx.cost_usd = 0.25


# ---- storage -----------------------------------------------------------------------------------


def test_split_uri() -> None:
    assert split_uri("gs://b/a/c.json") == ("b", "a/c.json")
    for bad in ("s3://b/x", "gs://b", "gs://b/", "gs:///x"):
        with pytest.raises(ValueError):
            split_uri(bad)


def test_local_storage_is_create_only(tmp_path: Path) -> None:
    s = LocalStorage(tmp_path)
    info = s.write_bytes("gs://b/x.txt", b"one")
    assert info.sha256 == sha256_bytes(b"one") and info.bytes == 3
    with pytest.raises(AlreadyExistsError):
        s.write_bytes("gs://b/x.txt", b"two")
    src = tmp_path / "src.bin"
    src.write_bytes(b"other")
    with pytest.raises(AlreadyExistsError):
        s.upload_file(src, "gs://b/x.txt")
    assert s.read_bytes("gs://b/x.txt") == b"one"  # never replaced
    assert not list((tmp_path / "b").glob(".tmp-*"))  # no temp files left behind


def test_local_storage_refuses_escaping_names(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        LocalStorage(tmp_path / "root").write_bytes("gs://b/../../evil", b"x")


def test_download_verified_rejects_wrong_hash(tmp_path: Path) -> None:
    s = LocalStorage(tmp_path / "gcs")
    s.write_bytes("gs://b/f", b"data")
    dest = tmp_path / "copy"
    with pytest.raises(IntegrityError):
        download_verified(s, "gs://b/f", dest, "0" * 64)
    assert not dest.exists()
    assert download_verified(s, "gs://b/f", dest, sha256_bytes(b"data")).read_bytes() == b"data"


def test_gcs_writes_use_generation_match_zero(tmp_path: Path) -> None:
    from google.api_core.exceptions import PreconditionFailed

    client = mock.MagicMock()
    blob = client.bucket.return_value.blob.return_value
    s = GcsStorage(client)
    info = s.write_bytes("gs://b/o.json", b"{}", "application/json")
    blob.upload_from_string.assert_called_once_with(
        b"{}", content_type="application/json", if_generation_match=0, checksum="crc32c"
    )
    assert blob.metadata == {"sha256": sha256_bytes(b"{}")} and info.sha256 == sha256_bytes(b"{}")

    f = tmp_path / "f.bin"
    f.write_bytes(b"abc")
    s.upload_file(f, "gs://b/f.bin")
    assert blob.upload_from_filename.call_args.kwargs["if_generation_match"] == 0
    assert blob.metadata == {"sha256": sha256_bytes(b"abc")}

    blob.upload_from_string.side_effect = PreconditionFailed("exists")
    with pytest.raises(AlreadyExistsError):
        s.write_bytes("gs://b/o.json", b"{}")


def test_gcs_stat_reads_sha_from_metadata() -> None:
    client = mock.MagicMock()
    bucket = client.bucket.return_value
    bucket.get_blob.return_value = None
    assert GcsStorage(client).stat("gs://b/missing") is None
    bucket.get_blob.return_value = mock.Mock(size=5, metadata={"sha256": "ab" * 32})
    info = GcsStorage(client).stat("gs://b/o")
    assert info is not None and info.bytes == 5 and info.sha256 == "ab" * 32


# ---- runner ------------------------------------------------------------------------------------


def test_success_writes_outputs_then_manifest_status_and_event(env) -> None:  # type: ignore[no-untyped-def]
    storage, status, events = env
    args = make_args()
    assert run_task(args, write_two, storage=storage, status=status, events=events) is JobStatus.SUCCEEDED

    manifest = PhaseManifest.model_validate_json(storage.read_bytes(f"{PREFIX}/2-analysis/manifest.json"))
    uris = [o.uri for o in manifest.outputs]
    assert uris == [
        f"{PREFIX}/2-analysis/attempt-1.0/pauses.json",
        f"{PREFIX}/2-analysis/attempt-1.0/sub/words.json",
    ]
    for o in manifest.outputs:
        assert sha256_bytes(storage.read_bytes(o.uri)) == o.sha256
    assert manifest.attempt == "1.0" and manifest.cost_usd == 0.25

    phase = status.runs[RUN]["phases"]["2-analysis"]
    assert phase["attempts"] == 1 and phase["status"] == "succeeded" and phase["finished_at"]
    assert status.runs[RUN]["cost_usd"] == 0.25

    (ev,) = events.events
    assert ev.status is JobStatus.SUCCEEDED and ev.outputs == manifest.outputs and ev.cost_usd == 0.25


def test_rerun_is_skipped_and_reannounces_same_outputs(env) -> None:  # type: ignore[no-untyped-def]
    storage, status, events = env
    args = make_args()
    run_task(args, write_two, storage=storage, status=status, events=events)
    called = []
    result = run_task(
        args.model_copy(update={"attempt": 2}),
        lambda ctx: called.append(1),
        storage=storage,
        status=status,
        events=events,
    )
    assert result is JobStatus.SKIPPED and not called
    assert events.events[1].outputs == events.events[0].outputs and events.events[1].cost_usd == 0
    assert status.runs[RUN]["phases"]["2-analysis"]["attempts"] == 2
    assert status.runs[RUN]["cost_usd"] == 0.25  # cost not counted twice


def test_failure_is_recorded_announced_and_reraised(env) -> None:  # type: ignore[no-untyped-def]
    storage, status, events = env

    def boom(ctx: JobContext) -> None:
        (ctx.out_dir / "partial.json").write_text("{}")
        raise RuntimeError("ffmpeg exited 1")

    with pytest.raises(RuntimeError):
        run_task(make_args(), boom, storage=storage, status=status, events=events, task=TaskEnv(attempt=0))
    assert status.runs[RUN]["phases"]["2-analysis"]["status"] == "failed"
    (ev,) = events.events
    assert ev.status is JobStatus.FAILED and ev.error == "RuntimeError: ffmpeg exited 1" and ev.outputs == []
    assert storage.stat(f"{PREFIX}/2-analysis/manifest.json") is None  # nothing committed

    # Cloud Run's retry (task attempt 1) succeeds in its own folder.
    run_task(make_args(), write_two, storage=storage, status=status, events=events, task=TaskEnv(attempt=1))
    assert events.events[-1].status is JobStatus.SUCCEEDED and events.events[-1].task_attempt == 1
    assert "attempt-1.1/" in events.events[-1].outputs[0].uri


def test_tampered_output_fails_instead_of_skipping(env) -> None:  # type: ignore[no-untyped-def]
    storage, status, events = env
    run_task(make_args(), write_two, storage=storage, status=status, events=events)
    storage.path(f"{PREFIX}/2-analysis/attempt-1.0/pauses.json").write_text("changed")
    # an integrity mismatch is deterministic: recorded, announced as permanent, never treated as done
    assert run_task(make_args(), write_two, storage=storage, status=status, events=events) is JobStatus.FAILED
    assert events.events[-1].status is JobStatus.FAILED and events.events[-1].permanent
    assert (
        IntegrityError.__name__
        in json.loads(storage.read_bytes(f"{PREFIX}/2-analysis/attempt-1.failed-task-000.json"))["error"]
    )


def test_lost_race_uses_winners_manifest(env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    storage, status, events = env
    args = make_args()

    def work(ctx: JobContext) -> None:
        write_two(ctx)
        # A parallel execution commits its manifest while this one is still working.
        run_task(
            args, write_two, storage=storage, status=status, events=MemoryEvents(), task=TaskEnv(attempt=5)
        )

    assert run_task(args, work, storage=storage, status=status, events=events) is JobStatus.SKIPPED
    assert "attempt-1.5/" in events.events[0].outputs[0].uri


def test_multi_task_writes_one_manifest_per_task_and_no_status(env) -> None:  # type: ignore[no-untyped-def]
    storage, status, events = env
    args = make_args(job=JobName.RENDER, phase=Phase.RENDER, task_count=3)
    for i in range(3):
        run_task(
            args, write_two, storage=storage, status=status, events=events, task=TaskEnv(index=i, count=3)
        )
    assert manifest_uri(args, 2) == f"{PREFIX}/6-render/manifest.task-002.json"
    m = PhaseManifest.model_validate_json(storage.read_bytes(manifest_uri(args, 2)))
    assert m.task_index == 2 and "/attempt-1.0/task-002/" in m.outputs[0].uri
    assert [e.task_index for e in events.events] == [0, 1, 2]
    assert status.runs[RUN]["phases"] == {}


def test_task_count_mismatch_is_refused(env) -> None:  # type: ignore[no-untyped-def]
    storage, status, events = env
    with pytest.raises(ValueError, match="task_count"):
        run_task(make_args(), write_two, storage=storage, status=status, events=events, task=TaskEnv(count=2))


def test_fetch_verifies_and_records_inputs(env) -> None:  # type: ignore[no-untyped-def]
    storage, status, events = env
    intake = make_args(
        job=JobName.INTAKE, phase=Phase.INTAKE, manifest_uri=f"gs://p-shree-raw/{VIDEO}/manifest.json"
    )
    run_task(
        intake,
        lambda c: (c.out_dir / "audio.wav").write_bytes(b"RIFF"),
        storage=storage,
        status=status,
        events=events,
    )

    def analyze(ctx: JobContext) -> None:
        (wav,) = ctx.phase_manifest(Phase.INTAKE).outputs
        assert ctx.fetch(wav).read_bytes() == b"RIFF"
        (ctx.out_dir / "pauses.json").write_text("{}")

    run_task(make_args(), analyze, storage=storage, status=status, events=events)
    m = PhaseManifest.model_validate_json(storage.read_bytes(manifest_uri(make_args(), 0)))
    assert [i.uri for i in m.inputs] == [f"{PREFIX}/1-intake/attempt-1.0/audio.wav"]


def test_missing_run_doc_fails(tmp_path: Path) -> None:
    events = MemoryEvents()
    status = run_task(
        make_args(), write_two, storage=LocalStorage(tmp_path), status=MemoryStatus(), events=events
    )
    assert status is JobStatus.FAILED and events.events[-1].permanent  # not retried (see below)


def test_load_args_from_flag_or_env() -> None:
    raw = make_args().model_dump_json()
    assert load_args(["--args-json", raw], env={}).run_id == RUN
    assert load_args([], env={"SHREE_JOB_ARGS": raw}).phase is Phase.ANALYSIS
    for argv, e in (([], {}), (["--args-json"], {}), (["--args-json", "{}"], {})):
        with pytest.raises(SystemExit):
            load_args(argv, env=e)


def test_task_env_from_cloud_run_variables() -> None:
    t = TaskEnv.from_env(
        {"CLOUD_RUN_TASK_INDEX": "2", "CLOUD_RUN_TASK_ATTEMPT": "1", "CLOUD_RUN_TASK_COUNT": "4"}
    )
    assert (t.index, t.attempt, t.count) == (2, 1, 4)
    assert TaskEnv.from_env({}) == TaskEnv()


# ---- Firestore + Pub/Sub adapters --------------------------------------------------------------


def test_firestore_status_quotes_phase_paths() -> None:
    client = mock.MagicMock()
    doc = client.collection.return_value.document.return_value
    at = datetime(2026, 12, 22, tzinfo=UTC)
    FirestoreStatus(client).start(RUN, Phase.ANALYSIS, at)
    client.collection.assert_called_with("runs")
    client.collection.return_value.document.assert_called_with(RUN)
    update = doc.update.call_args.args[0]
    assert update["phases.`2-analysis`.started_at"] == at
    assert update["phases.`2-analysis`.status"] is None
    assert "phases.`2-analysis`.attempts" in update

    FirestoreStatus(client).finish(RUN, Phase.ANALYSIS, JobStatus.SUCCEEDED, at, 0.5)
    update = doc.update.call_args.args[0]
    assert update["phases.`2-analysis`.status"] == "succeeded" and "cost_usd" in update
    FirestoreStatus(client).finish(RUN, Phase.ANALYSIS, JobStatus.SKIPPED, at, 0)
    assert "cost_usd" not in doc.update.call_args.args[0]


def test_pubsub_publishes_event_json_with_attributes() -> None:
    publisher = mock.MagicMock()
    publisher.topic_path.return_value = "projects/p/topics/job-events"
    publisher.publish.return_value.result.return_value = "42"
    ev = JobEvent(
        video_id=VIDEO,
        run_id=RUN,
        phase=Phase.QC,
        job=JobName.QC,
        status=JobStatus.SUCCEEDED,
        outputs=[OutputFile(uri=f"{PREFIX}/7-qc/x", sha256="a" * 64, bytes=1)],
        seconds=1.0,
        finished_at=datetime(2026, 12, 22, tzinfo=UTC),
    )
    assert PubSubEvents("p", publisher=publisher).publish(ev) == "42"
    publisher.topic_path.assert_called_once_with("p", "job-events")
    topic, data = publisher.publish.call_args.args
    attrs = publisher.publish.call_args.kwargs
    assert topic == "projects/p/topics/job-events"
    assert JobEvent.model_validate(json.loads(data)) == ev
    assert attrs == {
        "video_id": VIDEO,
        "run_id": RUN,
        "phase": "7-qc",
        "job": "qc",
        "status": "succeeded",
        "task_index": "0",
    }


def test_a_permanent_failure_is_recorded_announced_and_not_raised(env) -> None:  # type: ignore[no-untyped-def]
    """Deterministic failures (here the real SectionError) end the task without an error exit, so Cloud Run
    does not retry them; the record tells the orchestrator not to retry either."""
    from shree_jobs.runtime.runner import failure_uri
    from shree_media.sections import SectionError

    storage, status, events = env

    def not_a_recording(ctx: JobContext) -> None:
        raise SectionError("the last frame does not look like the THANK YOU card (distance 109.5)")

    args = make_args()
    assert run_task(args, not_a_recording, storage=storage, status=status, events=events) is JobStatus.FAILED
    record = json.loads(storage.read_bytes(failure_uri(args, 0)))
    assert record["permanent"] and "THANK YOU" in record["error"] and record["job"] == args.job.value
    assert events.events[-1].status is JobStatus.FAILED and events.events[-1].permanent
    assert failure_uri(args, 0) == f"{PREFIX}/2-analysis/attempt-1.failed-task-000.json"


def test_a_transient_failure_still_raises_and_leaves_no_record(env) -> None:  # type: ignore[no-untyped-def]
    storage, status, events = env

    def flaky(ctx: JobContext) -> None:
        raise ConnectionError("storage unavailable")

    with pytest.raises(ConnectionError):
        run_task(make_args(), flaky, storage=storage, status=status, events=events)
    assert not [u for u in storage.list(f"{PREFIX}/2-analysis/") if ".failed-task-" in u]
    assert events.events[-1].status is JobStatus.FAILED and not events.events[-1].permanent


def test_deterministic_errors_are_marked_permanent() -> None:
    from shree_jobs.intake import IntakeError
    from shree_media.sections import SectionError

    assert SectionError.permanent and IntakeError.permanent and IntegrityError.permanent
    assert getattr(RuntimeError("x"), "permanent", False) is False


def test_a_missing_run_document_is_permanent_and_not_retried(env) -> None:  # type: ignore[no-untyped-def]
    """Dec 2026 (Whisper parity): runs/<run> was never created. Retrying cannot create it, so the task
    ends at once as a permanent failure (no Cloud Run or orchestrator retry) and does no work."""
    from shree_jobs.runtime.runner import failure_uri

    storage, status, events = env
    calls = []
    args = make_args().model_copy(update={"run_id": "never-created"})
    assert run_task(args, calls.append, storage=storage, status=status, events=events) is JobStatus.FAILED
    assert calls == []  # no work done
    record = json.loads(storage.read_bytes(failure_uri(args, 0)))
    assert record["permanent"] and "runs/never-created does not exist" in record["error"]
    assert events.events[-1].status is JobStatus.FAILED and events.events[-1].permanent


def test_a_failed_attempt_records_its_seconds(env) -> None:  # type: ignore[no-untyped-def]
    """No manifest for a failed attempt: the spent-task record is what the cost model counts."""
    from shree_jobs.runtime.runner import spent_uri

    storage, status, events = env

    def flaky(ctx: JobContext) -> None:
        raise ConnectionError("storage unavailable")

    with pytest.raises(ConnectionError):
        run_task(make_args(), flaky, storage=storage, status=status, events=events)
    rec = json.loads(storage.read_bytes(spent_uri(make_args(), TaskEnv())))
    assert rec["job"] == "analyze" and rec["seconds"] >= 0 and not rec["permanent"]
    assert spent_uri(make_args(), TaskEnv()) == f"{PREFIX}/2-analysis/attempt-1.spent-task-000.0.json"
