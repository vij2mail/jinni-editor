# ruff: noqa: E501
"""DEV only: finish the urgent batch unattended, one video at a time, through ``orchestrate.py resume``.

    uv run python scripts/dev/urgent_batch.py [--max-resumes 3] [--resume-timeout-min 300] [--max-cost 6]

Order: Aquarius, Libra, Sagittarius, Pisces, Scorpio, then Capricorn. Capricorn is left to its own
``orchestrate.py`` window while that window runs (it is in its final render); once the window has exited,
Capricorn is resumed like the others, which finishes it or, if it already finished, only confirms it (a
resume repeats nothing that is done: finished stages, render tasks and passed checks are read from the
bucket).

Every resume uses the default 8 render tasks, so every finished stage and render chunk is reused: finished
tasks find their manifest and skip. Every video stops at awaiting approval (final render, QC against the
original, the HQ_1080 file in ``videos\\HQ1080``). Nothing is published anywhere.

Safety:

- Never two drivers for one run. Earlier ``orchestrate.py resume`` windows of the five queued runs are
  stopped before their video starts: they run code from before the cancelled-execution fix (#138) and can
  wait for ever on a cancelled execution. Stopping one only ends a laptop process; cloud executions and
  their create-only claims are untouched, so the new resume finds a running execution and waits for it
  instead of starting a duplicate. Capricorn's window is never stopped: the runner waits for it.
- One runner at a time (a lock file), and the laptop is kept awake while it runs.
- Bounded: at most ``--max-resumes`` resume calls per video, each stopped after ``--resume-timeout-min``,
  with ``--retry-delay-min`` between them. Each call has the spend cap ``--max-cost`` (USD per run, the
  estimated compute + paid APIs of what the run has done; the orchestrator stops before a step past it).
- Retries only what is safe to retry: a failed render/assets/intake job, a cancelled attempt, a timeout or
  a crash. A failed preflight or QC check, a permanent failure, the spend cap, a retired run, used-up
  attempts or a run waiting on a person are recorded and the batch goes on to the next video.
- Refuses to start without the cancelled-execution fix (#138) in this checkout.

Logs (``--log-dir``): ``urgent-batch-<time>.log`` (progress), ``urgent-batch-<time>.json`` (one record per
resume call, kept up to date) and ``<video>-<time>-resume<N>.out.log`` / ``.err.log`` (each call's output).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

REPO = Path(__file__).resolve().parents[2]
VIDEOS_DIR = Path(r"C:\SRC\SEEMA VIJAY\videos")
LOG_DIR = Path(r"C:\SRC\SEEMA VIJAY\Jinni-Editor-DEV-Intake\batch-logs")
DECISIONS_DIR = REPO / "scripts" / "dev" / "decisions"


@dataclass(frozen=True)
class Video:
    name: str
    video: str
    run: str
    file: str
    own_window: bool = False  # driven by its own orchestrate.py window: wait for it, never stop it


BATCH = (
    Video("Aquarius", "63ef1f3e55ac7c1130f812b74ff90fb7", "auto-63ef1f3e-63ef1f3e", "Aquarius.mov"),
    Video("Libra", "0d39838fbe4d42961c6892aee9a20356", "fix-libra-0d39838f-full", "Libra.mov"),
    Video("Sagittarius", "d3e0e15e208f155c0eadd6e1cb28426c", "auto-d3e0e15e-d3e0e15e", "Sagittarius.mov"),
    Video("Pisces", "db245d22dd00ca3e3fa16c413b43b061", "auto-db245d22-db245d22", "Pisces.mov"),
    Video("Scorpio", "61033a0ae76afb7a1437df9bedb8d29f", "auto-61033a0a-61033a0a", "Scorpio.mov"),
    Video(
        "Capricorn",
        "51c48aa8edac565bf347feb1a8b48e66",
        "auto-51c48aa8-51c48aa8",
        "capricorn.mov",
        own_window=True,
    ),
)

#: orchestrate.py outcomes a person has to act on: resuming again would not help or would bypass a check
PERSON_OUTCOMES = {"waiting", "spend_cap", "retired", "stopped"}
PERSON_STEPS = {"preflight", "qc", "decisions"}
PERSON_ERRORS = re.compile(r"permanent failure|used all \d+ attempts|fork a new run")


@dataclass
class Record:
    video: str
    video_id: str
    run: str
    resume: int
    started: str
    finished: str = ""
    outcome: str = ""  # orchestrate.py's outcome, or timeout / no-report / skipped
    failed_step: str | None = None
    error: str | None = None
    cost_usd: float | None = None
    timed_out: bool = False
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    note: str = ""


def needs_person(r: Record) -> bool:
    if r.outcome in PERSON_OUTCOMES:
        return True
    if r.outcome == "failed":
        return r.failed_step in PERSON_STEPS or bool(PERSON_ERRORS.search(r.error or ""))
    return False


class Host(Protocol):
    """The operating-system side (processes, time), replaced by a fake in the tests."""

    def drivers(self) -> list[tuple[int, str]]:
        """(pid, command line) of running ``orchestrate.py resume`` processes, this runner's excluded."""
        ...

    def stop_tree(self, pid: int) -> None: ...

    def run(
        self, args: list[str], cwd: Path, out: Path, err: Path, timeout_s: float
    ) -> tuple[int | None, bool]:
        """Run to the end or the timeout (then stop the process tree): (exit code, timed out)."""
        ...

    def sleep(self, seconds: float) -> None: ...


class WindowsHost:
    def drivers(self) -> list[tuple[int, str]]:
        ps = ("Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='uv.exe'\" | "
              "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress")  # fmt: skip
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],  # noqa: S603,S607 - fixed command
                                 capture_output=True, text=True, check=True, timeout=120).stdout.strip()  # fmt: skip
        except (OSError, subprocess.SubprocessError) as e:
            # cannot see other windows: carry on (claims still prevent duplicate executions), but say so
            print(
                f"warning: could not list orchestrate.py processes ({e}); earlier windows are not checked",
                flush=True,
            )
            return []
        rows: Any = json.loads(out) if out else []
        rows = [rows] if isinstance(rows, dict) else rows
        mine = {os.getpid(), os.getppid()}
        return [(int(r["ProcessId"]), str(r.get("CommandLine") or "")) for r in rows
                if int(r["ProcessId"]) not in mine and is_resume(str(r.get("CommandLine") or ""))]  # fmt: skip

    def stop_tree(self, pid: int) -> None:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False)  # noqa: S603,S607 - fixed command

    def run(
        self, args: list[str], cwd: Path, out: Path, err: Path, timeout_s: float
    ) -> tuple[int | None, bool]:
        with out.open("wb") as o, err.open("wb") as e:
            p = subprocess.Popen(args, cwd=cwd, stdout=o, stderr=e)  # noqa: S603 - this repo's orchestrate.py
            try:
                return p.wait(timeout=timeout_s), False
            except subprocess.TimeoutExpired:
                self.stop_tree(p.pid)  # the laptop process only: the cloud execution keeps running
                with contextlib.suppress(subprocess.TimeoutExpired):
                    p.wait(timeout=60)
                return None, True

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


def is_resume(cmdline: str) -> bool:
    return bool(re.search(r"orchestrate\.py[\"']?\s+resume\s", cmdline))


@dataclass
class Batch:
    host: Host
    log_dir: Path
    videos: tuple[Video, ...] = BATCH
    repo: Path = REPO
    videos_dir: Path = VIDEOS_DIR
    python: str = sys.executable
    max_resumes: int = 3
    resume_timeout_s: float = 300 * 60
    retry_delay_s: float = 10 * 60
    own_window_wait_s: float = 6 * 3600
    poll_s: float = 60
    max_cost_usd: float = 6.0
    now: Callable[[], datetime] = datetime.now
    records: list[Record] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        stamp = self.now().strftime("%Y%m%d-%H%M%S")
        self.log_path = self.log_dir / f"urgent-batch-{stamp}.log"
        self.json_path = self.log_dir / f"urgent-batch-{stamp}.json"

    # ---- logging ------------------------------------------------------------------------------------
    def log(self, msg: str) -> None:
        line = f"{self.now():%Y-%m-%d %H:%M:%S}  {msg}"
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        print(line, flush=True)

    def save(self, r: Record) -> None:
        self.records.append(r)
        self.json_path.write_text(json.dumps([asdict(x) for x in self.records], indent=2), encoding="utf-8")

    # ---- one resume call ----------------------------------------------------------------------------
    def resume(self, v: Video, n: int) -> Record:
        t = self.now()
        out = self.log_dir / f"{v.name}-{t:%Y%m%d-%H%M%S}-resume{n}.out.log"
        err = out.with_name(out.name.replace(".out.log", ".err.log"))
        args = [self.python, str(Path("scripts") / "dev" / "orchestrate.py"), "resume", v.video, v.run,
                "--original", str(self.videos_dir / v.file), "--name", v.name, "--max-cost", f"{self.max_cost_usd:g}"]  # fmt: skip
        self.log(f"{v.name}: resume {n}/{self.max_resumes} started ({v.run})")
        rec = Record(
            v.name, v.video, v.run, n, t.isoformat(timespec="seconds"), stdout=str(out), stderr=str(err)
        )
        code, rec.timed_out = self.host.run(args, self.repo, out, err, self.resume_timeout_s)
        rec.exit_code = code
        rec.finished = self.now().isoformat(timespec="seconds")
        report = self.repo / f"orchestrator-{v.video}-{v.run}.json"
        fresh = report.exists() and report.stat().st_mtime >= t.timestamp() - 1
        if fresh:
            r = json.loads(report.read_text(encoding="utf-8"))
            rec.outcome, rec.failed_step, rec.error = (
                r.get("outcome", ""),
                r.get("failed_step"),
                r.get("error"),
            )
            rec.cost_usd = r.get("cost_usd")
        else:
            rec.outcome = "timeout" if rec.timed_out else "no-report"
        self.save(rec)
        where = f" at {rec.failed_step}" if rec.failed_step else ""
        self.log(f"{v.name}: resume {n} -> {rec.outcome}{where}" + (f": {rec.error}" if rec.error else ""))
        return rec

    # ---- drivers that are not ours ------------------------------------------------------------------
    def others(self, v: Video) -> list[tuple[int, str]]:
        return [(pid, cmd) for pid, cmd in self.host.drivers() if v.run in cmd]

    def clear_old_drivers(self, v: Video) -> None:
        for pid, cmd in self.others(v):
            self.log(f"{v.name}: stopping an earlier orchestrate.py window (PID {pid}, laptop process only; "
                     f"the cloud execution and its claim are untouched): {cmd}")  # fmt: skip
            self.host.stop_tree(pid)

    def wait_for_own_window(self, v: Video) -> bool:
        waited = 0.0
        while self.others(v):
            if waited == 0:
                self.log(
                    f"{v.name}: its own orchestrate.py window is still running; waiting for it to finish"
                )
            if waited >= self.own_window_wait_s:
                return False
            self.host.sleep(self.poll_s)
            waited += self.poll_s
        if waited:
            self.log(
                f"{v.name}: its own window has finished (after {waited / 60:.0f} min); resuming to confirm/finish"
            )
        return True

    # ---- the batch ----------------------------------------------------------------------------------
    def preflight(self) -> list[str]:
        problems = []
        try:
            from shree_orchestrator import jobs

            if not hasattr(jobs, "CANCEL_REASONS"):
                problems.append(
                    "this checkout lacks the cancelled-execution fix (#138): merge it and run 'git pull'"
                )
        except ImportError as e:
            problems.append(f"cannot import the orchestrator: {e}")
        for v in self.videos:
            if not (self.videos_dir / v.file).exists():
                problems.append(f"{v.name}: original missing: {self.videos_dir / v.file}")
            if not (self.repo / "scripts" / "dev" / "decisions" / f"{v.video}.json").exists():
                problems.append(f"{v.name}: decisions file missing")
        return problems

    def process(self, v: Video) -> Record:
        if v.own_window:
            if not self.wait_for_own_window(v):
                r = Record(v.name, v.video, v.run, 0, self.now().isoformat(timespec="seconds"), outcome="skipped",
                           note=f"its own window was still running after {self.own_window_wait_s / 3600:.1f} h; not touched")  # fmt: skip
                self.save(r)
                self.log(f"{v.name}: {r.note}")
                return r
        else:
            self.clear_old_drivers(v)
        last: Record | None = None
        for n in range(1, self.max_resumes + 1):
            last = self.resume(v, n)
            if last.outcome == "awaiting_approval":
                break
            if needs_person(last):
                self.log(
                    f"{v.name}: needs a person ({last.outcome}); not retrying, going on to the next video"
                )
                break
            if n < self.max_resumes:
                self.log(f"{v.name}: retryable ({last.outcome}); next resume in {self.retry_delay_s / 60:.0f} min "
                         "(finished stages and render tasks are reused)")  # fmt: skip
                self.host.sleep(self.retry_delay_s)
        assert last is not None
        return last

    def run(self) -> int:
        self.log(
            f"urgent batch started: {', '.join(v.name for v in self.videos)} (log {self.log_path}, records {self.json_path})"
        )
        self.log(f"settings: max resumes {self.max_resumes}, timeout {self.resume_timeout_s / 60:.0f} min per resume, "
                 f"retry delay {self.retry_delay_s / 60:.0f} min, spend cap ${self.max_cost_usd:g} per run, 8 render tasks (default)")  # fmt: skip
        problems = self.preflight()
        if problems:
            for p in problems:
                self.log(f"ABORT: {p}")
            return 3
        results: dict[str, Record] = {}
        for v in self.videos:
            try:
                results[v.name] = self.process(v)
            except Exception as e:  # one video's trouble never stops the others
                r = Record(v.name, v.video, v.run, 0, self.now().isoformat(timespec="seconds"), outcome="runner-error",
                           error=f"{type(e).__name__}: {e}"[:500])  # fmt: skip
                self.save(r)
                self.log(f"{v.name}: runner error, going on: {r.error}")
                results[v.name] = r
            r = results[v.name]
            if r.outcome == "awaiting_approval":
                self.log(f"{v.name}: DONE, awaiting approval (estimated cost ${r.cost_usd}); final file in "
                         f"{self.videos_dir / 'HQ1080'}; QC report in the repo folder. Nothing was published.")  # fmt: skip
            else:
                self.log(f"{v.name}: NOT finished ({r.outcome}); details in {r.stdout or self.json_path}")
        self.log("summary:")
        for name, r in results.items():
            self.log(f"  {name:<12} {r.outcome:<18} {r.error or r.note}")
        done = sum(r.outcome == "awaiting_approval" for r in results.values())
        self.log(f"urgent batch finished: {done} of {len(results)} awaiting approval")
        return 0 if done == len(results) else 1


class Lock:
    """One runner at a time; the OS releases the lock if the process dies."""

    def __init__(self, path: Path) -> None:
        self.f = path.open("a+")
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.f.close()
            raise


def keep_awake(on: bool) -> None:
    if sys.platform == "win32":
        import ctypes

        es_continuous, es_system_required = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(es_continuous | (es_system_required if on else 0))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--log-dir", type=Path, default=LOG_DIR)
    ap.add_argument("--max-resumes", type=int, default=3)
    ap.add_argument("--resume-timeout-min", type=float, default=300)
    ap.add_argument("--retry-delay-min", type=float, default=10)
    ap.add_argument("--own-window-wait-h", type=float, default=6)
    ap.add_argument(
        "--max-cost", type=float, default=6.0, help="spend cap per run (USD, estimated compute + paid APIs)"
    )
    a = ap.parse_args(argv)
    a.log_dir.mkdir(parents=True, exist_ok=True)
    try:
        lock = Lock(a.log_dir / "urgent-batch.lock")
    except OSError:
        print(f"another urgent_batch.py is already running (lock in {a.log_dir}); not starting a second one")
        return 2
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    keep_awake(True)
    try:
        batch = Batch(WindowsHost(), a.log_dir, max_resumes=a.max_resumes, resume_timeout_s=a.resume_timeout_min * 60,
                      retry_delay_s=a.retry_delay_min * 60, own_window_wait_s=a.own_window_wait_h * 3600,
                      max_cost_usd=a.max_cost)  # fmt: skip
        return batch.run()
    finally:
        keep_awake(False)
        lock.f.close()


if __name__ == "__main__":
    sys.exit(main())
