# shree_media

The editing engine, ported from the laptop scripts (M1). Pure functions and ffmpeg calls only:
no cloud SDKs, so every step runs the same on a laptop, in CI and inside a Cloud Run Job.

| Module | What it does |
| --- | --- |
| `hashing` | streamed SHA-256 of multi-GB originals |
| `probe` | ffprobe -> `MediaInfo` (fps as an exact fraction, frame count, A/V start offset, colour, rotation) |
| `timebase` | frame/sample maths: keep ranges snapped to frames, 1600 samples per frame at 30 fps / 48 kHz |
| `audio` | 16 kHz mono analysis WAV on the video clock: `plain` (for pauses) or `normalised` (laptop speech chain, for ASR) |
| `pauses` | silencedetect -35 dB, >= 0.18 s, touching splits merged -> `pauses.json` contract |
| `asr` | `AsrProvider` interface + `TranscribeSo` client: reuses an earlier transcript of the same recording, per-video spend cap, raw words -> `asr.json` contract |
| `ffmpeg` | `run_tool` with readable errors, and `cut`: frame- and sample-exact trimming |

Timing rule (from the approved edits): video is clocked by frame index (`setpts=N/(fps*TB)`) and
audio by sample count, never by PTS. `cut` never overwrites an existing file.

Tests in `media/tests/test_cut_exact.py` build a clip whose every frame and audio sample carries its
frame number, cut it, and check that each output frame and 1600-sample block came from the right
source frame (0 ms A/V lag). They need `ffmpeg` on PATH.

## ASR (transcribe.so)

`TranscribeSo(api_key).transcribe(AsrRequest(...))`:

1. looks for an earlier job of the same recording, tagged `jinni:<sha256 of the original>` or with
   the laptop's older tags (`<first 8 of videoId>`, `op1-/op2-` + those 8), same language: a completed
   one is reused at no cost, one still running is waited on;
2. otherwise uploads the analysis WAV, gets a free quote and refuses if it is above the per-video cap
   (default $1.00; a 15-minute reading costs about $0.25), then creates the job with
   `max_charge_usd` = cap so the server enforces it too, and an `Idempotency-Key`;
3. long-polls until done and pages the word timings.

The key comes from Secret Manager secret `transcribe-so-api-key`: Cloud Run Jobs get it as the env var
`TRANSCRIBE_SO_API_KEY` (secret reference, M2). It is never written to a file or a log.
