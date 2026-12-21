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
| `whisper` | faster-whisper medium, unprompted, chunked at pauses and resumable (per-chunk cache), words in long silences dropped -> `whisper.json`; needs the `whisper` extra |
| `align` | transcript text (transcribe.so) on Whisper times: coarse map, monotonic weighted chain of anchors, pause-aware spreading -> `words.json` |
| `beauty` | Shimmer engine (unchanged port of tools/beauty) + chunked, resumable runner; presets and face model from shree-library; needs the `beauty` extra |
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

## Whisper (word-time anchor)

`pip install shree-media[whisper]` (faster-whisper + CTranslate2). The medium int8 model (~1.5 GB)
is downloaded on first use; on Cloud Run it will come from `shree-library` (M2). Measured on the
Gemini reading: ~3 GB peak RAM on CPU. Settings are fixed on purpose: never prompted, VAD off,
no conditioning on previous text, beam 5.

## Alignment (audio-anchored word timeline)

`align(asr, whisper, pauses, duration=..., forced=[...])` -> `Words`. transcribe.so has the better
words, Whisper the reliable times. Confident pairs (identical words of 4+ letters, within 70 s) give
a coarse map of the drift, which jumps at silences (up to 47 s on the Gemini reading); then every
word is matched near either neighbour's offset, the heaviest monotonic chain of pairs becomes the
anchors, and the words between anchors are spread by length over the speech, skipping pauses.

On the Gemini reading, against the approved v3 subtitles (cue starts):

| | median | p90 | max |
| --- | --- | --- | --- |
| raw transcribe.so | 6.0 s | 30.5 s | 54 s |
| aligned | 0.09 s | 0.90 s | 4.1 s |

`media/tests/test_align_golden.py` repeats this check when `SHREE_GOLDEN_DIR` holds the transcripts.

## Beauty (Shimmer)

`shree_media.beauty`: the laptop's `tools/beauty/beauty_engine_v2.py` (face tracking, colour grade,
face effects) ported **unchanged** - on the Gemini reading it gives byte-identical frames (0 difference
on 390 frames checked) - plus a runner for the cloud:

- `load_preset("Shimmer", preset_dir, overrides)`: presets (with `extends`) from `shree-library`.
- `Job(src, work_dir, cfg, model_path, ..., only=frame_ranges)`: Shimmer only inside `only`
  (the reading); effect-free sections pass through untouched.
- `run(job)` / `run_chunk(job, chunk)`: 60 s frame-exact chunks; each finished chunk is renamed into
  place with a sidecar (preset hash, range, source), so a stopped job redoes only missing chunks and
  chunks can run as parallel Cloud Run tasks. Frames are picked by frame number from the last keyframe
  before the chunk (keyframe positions from the packet list), never by timestamp spacing.
- `concat(chunks, out, expected_frames=...)`: joins without re-encoding, checks the frame count.

Measured on the Gemini proxy (2 CPUs): ~9 frames/s, 330 MB peak; a 60 s chunk takes ~3.5 min.
