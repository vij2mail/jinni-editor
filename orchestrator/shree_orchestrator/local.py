"""Run the workflow on a laptop folder with stub jobs (no cloud, no media).

``LocalJobs`` drives the jobs' real runtime (``shree_jobs.runtime.run_task``: attempt folders, create-
only writes, manifests written last, finished tasks skipped) with stub work functions, so the
orchestrator is exercised against the same on-disk contract as on Cloud Run. It needs the workspace
dev environment (``uv sync --all-packages``); the deployed orchestrator never imports it.

    uv run python -m shree_orchestrator demo
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from shree_contracts import EditDecisions, JobArgs, JobName, Phase

from shree_orchestrator.jobs import ExecState

DEMO_VIDEO = "0123456789abcdef0123456789abcdef"


class StubPermanentError(ValueError):
    """Like shree_media.sections.SectionError: the same input always fails the same way."""

    permanent = True


@dataclass
class LocalJobs:
    storage: Any  # shree_jobs.runtime.LocalStorage
    pro: bool = False  # the stub assets' effects-plan asks for a pro (grade/camera) stage
    asr_cost_usd: float = 0.15
    #: (job, stage) -> how many times its first task fails (after writing a partial output)
    fail: dict[tuple[JobName, str | None], int] = field(default_factory=dict)
    #: (job, stage) whose first task fails deterministically (like a recording without its THANK YOU card)
    permanent: set[tuple[JobName, str | None]] = field(default_factory=set)
    calls: list[JobArgs] = field(default_factory=list)
    #: execution name -> its state; ``hold`` keeps new executions running until ``finish_all``
    executions: dict[str, ExecState] = field(default_factory=dict)
    hold: bool = False
    #: what the stub qc-job preflight reports per check
    preflight: dict[str, str] = field(default_factory=lambda: {"rules": "PASS", "cut": "PASS"})
    final_qc: str = "PASS"  # what the stub qc-job final stage reports
    #: where the tasks publish their JobEvents (e.g. one shared ``MemoryEvents`` that a test pushes through
    #: callback-api); None = a fresh MemoryEvents per task, as before
    events: Any = None
    _held: dict[str, JobArgs] = field(default_factory=dict)

    def start(self, args: JobArgs) -> str:
        self.calls.append(args)
        name = (
            f"projects/local/locations/here/jobs/{args.job.value}-job/executions/local-{len(self.calls):03d}"
        )
        if self.hold:
            self._held[name] = args
            self.executions[name] = ExecState(False)
        else:
            self.executions[name] = self._execute(args)
        return name

    def status(self, execution: str) -> ExecState:
        return self.executions[execution]

    def finish_all(self) -> None:
        for name, args in list(self._held.items()):
            self.executions[name] = self._execute(args)
            del self._held[name]

    def _execute(self, args: JobArgs) -> ExecState:
        from shree_jobs.runtime import MemoryEvents, MemoryStatus, TaskEnv, run_task

        status = MemoryStatus([args.run_id])
        ok = failed = 0
        for index in range(args.task_count):
            try:
                run_task(args, self._work(args), storage=self.storage, status=status,
                         events=self.events if self.events is not None else MemoryEvents(),
                         task=TaskEnv(index=index, attempt=0, count=args.task_count))  # fmt: skip
                ok += 1
            except Exception:
                failed += 1
        return ExecState(True, failed == 0, None if failed == 0 else f"{failed} task(s) failed", ok, failed)

    def _work(self, args: JobArgs) -> Callable[[Any], None]:
        key = (args.job, args.stage)

        def work(ctx: Any) -> None:
            out: Path = ctx.out_dir
            if key in self.permanent and ctx.task.index == 0:
                raise StubPermanentError(
                    f"stub {args.job.value}: the last frame does not look like the THANK YOU card"
                )
            if self.fail.get(key, 0) > 0 and ctx.task.index == 0:
                self.fail[key] -= 1
                (out / "partial.bin").write_bytes(b"partial")
                raise RuntimeError(f"stub {args.job.value} failure")
            if args.job is JobName.INTAKE:
                (out / "probe.json").write_text('{"fps": 30}')
            elif args.job is JobName.ANALYZE and args.stage == "whisper":
                (out / "timings.json").write_text('{"steps": []}')
                if ctx.task.index == 0:  # task 0 asks transcribe.so while the tasks decode
                    (out / "asr.json").write_text("{}")
                    ctx.cost_usd = self.asr_cost_usd
            elif args.job is JobName.ANALYZE:
                for name in ("whisper.json", "words.json", "sentences.json", "pauses.json", "asr.json"):
                    (out / name).write_text("[]")  # the same bytes however Whisper was split
                try:  # after a whisper stage its transcript is reused: nothing paid again
                    ctx.stage_manifests(Phase.ANALYSIS, "whisper")
                except FileNotFoundError:
                    ctx.cost_usd = self.asr_cost_usd
            elif args.job is JobName.ASSETS:
                plan = {"pro": {"grade": {"enabled": self.pro}, "camera": {"enabled": False}}}
                (out / "effects-plan.json").write_text(json.dumps(plan))
            elif args.job is JobName.QC and args.stage is None:
                fmt = {
                    "name": "format and colour tags",
                    "status": "PASS",
                    "detail": "1920x1080 yuv420p bt709/bt709/bt709/tv",
                }
                # a valid QcReport (review-ui reads it); render: what it judged
                render = f"{args.work_prefix}/{Phase.RENDER.value}/manifest.json"
                report = {"video": args.video_id, "run": args.run_id, "render": render,
                          "result": self.final_qc, "checks": [fmt]}  # fmt: skip
                (out / "qc_report.json").write_text(json.dumps(report))
            elif args.job is JobName.QC:
                for name, result in self.preflight.items():
                    (out / f"{name}.json").write_text(json.dumps({"result": result}))
                worst = "FAIL" if "FAIL" in self.preflight.values() else "PASS"
                (out / "preflight.json").write_text(json.dumps({"result": worst, "checks": self.preflight}))
            elif args.stage:
                (out / f"{args.stage}-chunk.mp4").write_bytes(b"chunk")
            else:
                (out / f"{args.video_id}_edited.mp4").write_bytes(b"final")
                report = {
                    "passed": True,
                    "reference_mode": False,
                    "resolution": "1920x1080",
                    "nb_frames": 27293,
                }
                (out / "render_report.json").write_text(json.dumps(report))

        return work


@dataclass
class StaticDecisions:
    decisions: EditDecisions | None
    calls: int = 0

    def decide(self, ctx: Any) -> Any:
        from shree_orchestrator.decisions import Decided

        self.calls += 1
        return None if self.decisions is None else Decided(self.decisions, "static")


def demo_decisions(video: str = DEMO_VIDEO) -> EditDecisions:
    return EditDecisions.model_validate(
        {
            "schemaVersion": 1,
            "videoId": video,
            "sourceSha256": "0" * 64,
            "reading": "demo",
            "retakes": [],
            "card_drawing": [],
            "cards": [],
            "broll": [],
            "subscribe_at": None,
        }
    )
