# ruff: noqa: E501
"""The unattended urgent-batch runner: order, reuse, bounded retries, no second driver, records."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dev"))
import urgent_batch as ub

ORDER = ["Aquarius", "Libra", "Sagittarius", "Pisces", "Scorpio", "Capricorn"]


@dataclass
class FakeHost:
    """Plays orchestrate.py: each resume of a run takes the next scripted result (default: done)."""

    repo: Path
    script: dict[str, list[str | dict[str, str]]] = field(default_factory=dict)
    windows: dict[int, str] = field(default_factory=dict)  # pid -> command line of other drivers
    window_polls: dict[int, int] = field(default_factory=dict)  # pid -> polls until that window exits
    runs: list[list[str]] = field(default_factory=list)
    stopped: list[int] = field(default_factory=list)
    slept: list[float] = field(default_factory=list)
    crash_on: str | None = None

    def drivers(self) -> list[tuple[int, str]]:
        for pid in list(self.window_polls):
            if self.window_polls[pid] <= 0:
                self.windows.pop(pid, None)
        return sorted(self.windows.items())

    def stop_tree(self, pid: int) -> None:
        self.stopped.append(pid)
        self.windows.pop(pid, None)

    def run(
        self, args: list[str], cwd: Path, out: Path, err: Path, timeout_s: float
    ) -> tuple[int | None, bool]:
        assert cwd == self.repo
        self.runs.append(args)
        video, run = args[3], args[4]
        if run == self.crash_on:
            raise RuntimeError("cannot start python")
        steps = self.script.get(run, [])
        result = steps.pop(0) if steps else "awaiting_approval"
        out.write_text(f"orchestrate {run}\n")
        err.write_text("")
        if result == "timeout":
            return None, True
        if result == "no-report":
            return 1, False
        r = result if isinstance(result, dict) else {"outcome": result}
        report = {"video_id": video, "run_id": run, "outcome": r["outcome"], "failed_step": r.get("step"),
                  "error": r.get("error"), "cost_usd": 2.5, "steps": []}  # fmt: skip
        (self.repo / f"orchestrator-{video}-{run}.json").write_text(json.dumps(report))
        return (0 if r["outcome"] == "awaiting_approval" else 1), False

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        for pid in self.window_polls:
            self.window_polls[pid] -= 1


def make(tmp: Path, **kw: object) -> tuple[ub.Batch, FakeHost]:
    repo, videos = tmp / "repo", tmp / "videos"
    (repo / "scripts" / "dev" / "decisions").mkdir(parents=True)
    videos.mkdir()
    for v in ub.BATCH:
        (repo / "scripts" / "dev" / "decisions" / f"{v.video}.json").write_text("{}")
        (videos / v.file).write_bytes(b"mov")
    host = kw.pop("host", None) or FakeHost(repo)
    batch = ub.Batch(host, tmp / "logs", repo=repo, videos_dir=videos, python="python", **kw)  # type: ignore[arg-type]
    return batch, host


def by_run(host: FakeHost) -> list[str]:
    names = {v.run: v.name for v in ub.BATCH}
    return [names[a[4]] for a in host.runs]


def test_all_six_in_order_with_reuse_and_the_spend_cap(tmp_path: Path) -> None:
    batch, host = make(tmp_path)
    assert batch.run() == 0
    assert by_run(host) == ORDER
    for args in host.runs:
        # the default 8 render tasks (never --tasks), the spend cap, the original and the run id
        assert args[1:3] == [str(Path("scripts") / "dev" / "orchestrate.py"), "resume"]
        assert "--tasks" not in args and args[args.index("--max-cost") + 1] == "6"
        assert args[args.index("--original") + 1].endswith(".mov")
    recs = json.loads(batch.json_path.read_text())
    assert [r["outcome"] for r in recs] == ["awaiting_approval"] * 6
    log = batch.log_path.read_text()
    assert "6 of 6 awaiting approval" in log and "Nothing was published" in log


def test_retryable_failures_are_resumed_with_a_delay_and_bounded(tmp_path: Path) -> None:
    host = FakeHost(tmp_path / "repo", script={
        "auto-63ef1f3e-63ef1f3e": [{"outcome": "failed", "step": "render:pro",
                                    "error": "attempt 2 was cancelled (cancelled: 3 of 8 ...); not retried automatically"},
                                   "awaiting_approval"],
        "fix-libra-0d39838f-full": ["timeout", "no-report", "awaiting_approval"],
        "auto-d3e0e15e-d3e0e15e": [{"outcome": "failed", "step": "render:shimmer", "error": "2 attempt(s) failed"}] * 5,
    })  # fmt: skip
    batch, _ = make(tmp_path, host=host, max_resumes=3, retry_delay_s=600)
    assert batch.run() == 1  # Sagittarius did not finish
    assert by_run(host) == ["Aquarius", "Aquarius", "Libra", "Libra", "Libra",
                            "Sagittarius", "Sagittarius", "Sagittarius", "Pisces", "Scorpio", "Capricorn"]  # fmt: skip
    assert host.slept == [600] * 5  # between resumes only, never after the last one
    recs = json.loads(batch.json_path.read_text())
    assert [r["outcome"] for r in recs if r["video"] == "Libra"] == [
        "timeout",
        "no-report",
        "awaiting_approval",
    ]
    assert recs[2]["timed_out"] is True
    log = batch.log_path.read_text()
    assert "Sagittarius: NOT finished (failed)" in log and "5 of 6 awaiting approval" in log


@pytest.mark.parametrize("result", [
    {"outcome": "failed", "step": "qc", "error": "qc: FAIL"},
    {"outcome": "failed", "step": "preflight", "error": "cut: FAIL"},
    {"outcome": "failed", "step": "intake", "error": "permanent failure, not retried: SectionError"},
    {"outcome": "failed", "step": "render:pro", "error": "used all 10 attempts; fork a new run"},
    {"outcome": "spend_cap", "step": "render", "error": "recorded spend $6.10 >= cap $6.00"},
    {"outcome": "waiting", "step": "decisions"},
    {"outcome": "retired"},
])  # fmt: skip
def test_what_needs_a_person_is_not_retried_and_the_batch_goes_on(
    tmp_path: Path, result: dict[str, str]
) -> None:
    host = FakeHost(tmp_path / "repo", script={"auto-63ef1f3e-63ef1f3e": [result, "awaiting_approval"]})
    batch, _ = make(tmp_path, host=host)
    assert batch.run() == 1
    assert by_run(host) == ORDER  # one resume for Aquarius, then the others
    assert host.slept == []
    assert "needs a person" in batch.log_path.read_text()


def test_earlier_windows_are_stopped_and_capricorns_is_waited_for(tmp_path: Path) -> None:
    host = FakeHost(tmp_path / "repo", windows={
        101: 'python scripts\\dev\\orchestrate.py resume 63ef1f3e55ac7c1130f812b74ff90fb7 auto-63ef1f3e-63ef1f3e --name Aquarius',
        202: 'python scripts\\dev\\orchestrate.py resume 51c48aa8edac565bf347feb1a8b48e66 auto-51c48aa8-51c48aa8 --name Capricorn',
    }, window_polls={202: 3})  # fmt: skip
    batch, _ = make(tmp_path, host=host, poll_s=60)
    assert batch.run() == 0
    assert host.stopped == [101]  # the old Aquarius window; Capricorn's window is never stopped
    assert host.slept == [60, 60, 60]  # waited for Capricorn's window, then resumed it
    assert by_run(host)[-1] == "Capricorn"
    log = batch.log_path.read_text()
    assert "stopping an earlier orchestrate.py window (PID 101" in log
    assert "Capricorn: its own window has finished" in log


def test_capricorns_window_still_running_after_the_wait_is_left_alone(tmp_path: Path) -> None:
    host = FakeHost(tmp_path / "repo", windows={
        202: "python scripts/dev/orchestrate.py resume 51c48aa8edac565bf347feb1a8b48e66 auto-51c48aa8-51c48aa8",
    })  # fmt: skip
    batch, _ = make(tmp_path, host=host, own_window_wait_s=180, poll_s=60)
    assert batch.run() == 1
    assert "Capricorn" not in by_run(host) and host.stopped == []
    recs = json.loads(batch.json_path.read_text())
    assert recs[-1]["video"] == "Capricorn" and recs[-1]["outcome"] == "skipped"


def test_a_runner_error_on_one_video_does_not_stop_the_others(tmp_path: Path) -> None:
    host = FakeHost(tmp_path / "repo", crash_on="fix-libra-0d39838f-full")
    batch, _ = make(tmp_path, host=host)
    assert batch.run() == 1
    assert by_run(host) == ORDER
    recs = json.loads(batch.json_path.read_text())
    assert next(r for r in recs if r["video"] == "Libra")["outcome"] == "runner-error"


def test_refuses_to_start_without_its_inputs(tmp_path: Path) -> None:
    batch, host = make(tmp_path)
    (batch.videos_dir / "Pisces.mov").unlink()
    assert batch.run() == 3
    assert host.runs == [] and "ABORT: Pisces: original missing" in batch.log_path.read_text()


def test_the_cancelled_execution_fix_is_present() -> None:
    # the runner refuses to start without it (preflight checks for jobs.CANCEL_REASONS)
    from shree_orchestrator import jobs

    assert "CANCELLED" in jobs.CANCEL_REASONS


def test_resume_command_lines_are_recognised() -> None:
    assert ub.is_resume('"C:\\...\\python.exe" scripts\\dev\\orchestrate.py resume 63ef auto-63ef --name A')
    assert ub.is_resume("python scripts/dev/orchestrate.py resume x y")
    assert not ub.is_resume("python scripts/dev/orchestrate.py status x y")
    assert not ub.is_resume("python scripts/dev/urgent_batch.py")


def test_one_runner_at_a_time(tmp_path: Path) -> None:
    first = ub.Lock(tmp_path / "urgent-batch.lock")
    with pytest.raises(OSError):
        ub.Lock(tmp_path / "urgent-batch.lock")
    first.f.close()
    ub.Lock(tmp_path / "urgent-batch.lock").f.close()
