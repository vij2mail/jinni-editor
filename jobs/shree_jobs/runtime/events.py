"""Publish a JobEvent to Pub/Sub ``job-events`` (the orchestrator resumes on it).

The message body is the JobEvent JSON; attributes repeat the routing fields so subscribers can filter
without parsing. ``publish`` waits for the server's acknowledgement: a job that cannot announce its
result fails, Cloud Run retries it, and the retry finds the phase manifest and re-announces (skipped).
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Protocol

from shree_contracts import JobEvent

if TYPE_CHECKING:
    import google.cloud.pubsub_v1 as pubsub_v1

TOPIC = "job-events"
PUBLISH_TIMEOUT_S = 60.0


class EventPublisher(Protocol):
    def publish(self, event: JobEvent) -> str:
        """Returns the message id."""
        ...


def attributes(event: JobEvent) -> dict[str, str]:
    return {
        "video_id": event.video_id,
        "run_id": event.run_id,
        "phase": event.phase.value,
        "job": event.job.value,
        "status": event.status.value,
        "task_index": str(event.task_index),
    }


class PubSubEvents:
    def __init__(
        self,
        project: str | None = None,
        topic: str = TOPIC,
        publisher: pubsub_v1.PublisherClient | None = None,
    ) -> None:
        if publisher is None:
            import google.cloud.pubsub_v1 as pubsub_v1

            publisher = pubsub_v1.PublisherClient()
        project = project or os.environ["GOOGLE_CLOUD_PROJECT"]
        self._publisher = publisher
        self._topic = publisher.topic_path(project, topic)

    def publish(self, event: JobEvent) -> str:
        future = self._publisher.publish(
            self._topic, event.model_dump_json().encode("utf-8"), **attributes(event)
        )
        return str(future.result(timeout=PUBLISH_TIMEOUT_S))


class MemoryEvents:
    def __init__(self) -> None:
        self.events: list[JobEvent] = []

    def publish(self, event: JobEvent) -> str:
        self.events.append(event)
        return str(len(self.events))
