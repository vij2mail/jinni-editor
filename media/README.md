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
| `ffmpeg` | `run_tool` with readable errors, and `cut`: frame- and sample-exact trimming |

Timing rule (from the approved edits): video is clocked by frame index (`setpts=N/(fps*TB)`) and
audio by sample count, never by PTS. `cut` never overwrites an existing file.

Tests in `media/tests/test_cut_exact.py` build a clip whose every frame and audio sample carries its
frame number, cut it, and check that each output frame and 1600-sample block came from the right
source frame (0 ms A/V lag). They need `ffmpeg` on PATH.
