# shree-jobs

Cloud Run Job entry points: intake, analyze, assets, render, qc (M2).

## Runtime (`shree_jobs.runtime`, M2-02)

Every job writes only a work function; the runtime does the rest:

```python
from shree_jobs.runtime import JobContext, run


def work(ctx: JobContext) -> None:
    (wav,) = ctx.phase_manifest(Phase.INTAKE).outputs
    audio = ctx.fetch(wav)  # downloaded, SHA-256 checked, recorded as an input
    (ctx.out_dir / "pauses.json").write_text(...)
    ctx.cost_usd += 0.0


raise SystemExit(run(sys.argv[1:], work))  # JobArgs from --args-json or SHREE_JOB_ARGS
```

1. `runs/{run_id}.phases.<phase>`: attempts + 1, started_at (single-task phases only).
2. If `<work_prefix>/<phase>/manifest.json` exists and its outputs match: **skipped**, same outputs announced.
3. Otherwise `work(ctx)`; every file in `out_dir` goes to `<phase>/attempt-<a>.<t>/...`, create-only
   (`if_generation_match=0`), SHA-256 in the object's metadata.
4. The phase manifest (`PhaseManifest` contract) is written last, create-only. If another run wrote it
   first, that run's result is used.
5. Status `succeeded` / `skipped` / `failed`, run cost, and a `JobEvent` on Pub/Sub `job-events`.
   A failure is recorded and announced, then the task exits non-zero so Cloud Run can retry it.

Multi-task executions (render chunks) write `manifest.task-NNN.json` and `task-NNN/` folders, and leave
Firestore status to the orchestrator, which follows their events.

## intake-job and analyze-job (M2-03)

| Job | Phase | Reads | Writes |
| --- | --- | --- | --- |
| `intake` | `1-intake` | `JobArgs.manifest_uri` in shree-raw, the original and proxy next to it | `probe.json`, `audio_plain.wav`, `audio_normalised.wav`, `sections.json`, `proxy.mp4` |
| `analyze` | `2-analysis` | intake's outputs | `pauses.json`, `asr.json`, `whisper.json`, `words.json`, `sentences.json` |

- intake checks the original's size and SHA-256 against the manifest before anything else. It makes
  a proxy (every frame kept, count checked) only if Jinni sent none. Originals up to 5 GiB (the job's
  disk is memory).
- analyze reuses an earlier transcribe.so transcript of the same recording (never pays twice; spend
  cap $1 per video). The key comes from `TRANSCRIBE_SO_API_KEY` or Secret Manager
  `transcribe-so-api-key`. Whisper chunks are saved to `2-analysis/whisper-cache/`, so a retry resumes.

## assets-job (M2-04)

Phase `5-assets`. Reads intake + analysis outputs, the orchestrator's `4-decisions/decisions.json`
(EditDecisions) and shree-library (layout in `shree_jobs/library.py`: `presets/`, `channel/reference.md`,
`branding/logo.png`, `horoscope/<sign>.<gif|png|webp>`, `broll/...`). Writes `plan.json`,
`effects-plan.json`, `EDL.csv`, `subtitles.srt`, `validation.json` and `assets/` (card/panel/subscribe
WebMs, keyword PNGs, static branding + logo, B-roll clips trimmed, muted, at most 1080p, at the video's
frame rate). Contact details come only from `channel/reference.md`. The job fails if any file the
effects-plan names is missing or an overlay is shorter than its time on screen.

## render-job (M2-05)

Phase `6-render`, in three executions (the orchestrator, or `scripts\dev\dev_run.cmd render`, starts them in order):

| Execution | Tasks | Does |
| --- | --- | --- |
| `stage=shimmer` | N | Shimmer on the reading only, 60 s chunks of the ORIGINAL; task i does chunks i, i+N, ... |
| `stage=pro` | N | joins all Shimmer chunks, measures the grade once (identical in every task), pro pass on its chunks (only when the plan has a grade or cameras) |
| final | 1 | joins the last stage's chunks (exact frame count) and runs `shree_media.render` with them: SHA-256, plan validation, voice chain, overlays + frame/sample-exact trim, verify. Writes `<video>_edited.mp4` and `render_report.json` only if verify passes |

Stage files live in `6-render/<stage>/`, one manifest per task. A retried task redoes only its own
chunks, and a finished stage is skipped. render-job has 8 vCPU for the final encode, so every task stays under 1 h.
