from datetime import UTC, datetime

from shree_contracts import JobEvent, JobName, JobStatus, Phase


def test_job_event_roundtrip() -> None:
    ev = JobEvent(
        video_id="806f84b81b9a403ba2d08a430cd56f2c",
        run_id="run-0001",
        phase=Phase.RENDER,
        job=JobName.RENDER,
        status=JobStatus.SUCCEEDED,
        seconds=12.5,
        finished_at=datetime(2026, 12, 20, tzinfo=UTC),
    )
    assert JobEvent.model_validate_json(ev.model_dump_json()) == ev
