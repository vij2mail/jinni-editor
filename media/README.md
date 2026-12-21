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
| `sections` | frame-exact intro / welcome / DISCLAIMER / reading / THANK YOU boundaries from 64x36 thumbnails -> `sections.json` |
| `graphics` | info cards, sun-sign panel, subscribe button (VP9-alpha WebM), keyword text (PNG), branding/logo layers, from contract inputs |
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

## Section boundaries

`detect_sections(path, video_id=..., source_sha256=..., fps=...)` -> `Sections`. Every Jinni recording
opens with the same template and ends with a transition into the THANK YOU card; these parts are
effect-free and never cut. Thumbnails of the welcome and DISCLAIMER cards (`data/section_signatures.json`,
numbers only) find the opening; each video's own last frame is the THANK YOU reference, because that
card has changed between template versions. Exact on the golden videos:

| video | welcome | DISCLAIMER | reading | THANK YOU |
| --- | --- | --- | --- | --- |
| Gemini | 264 | 340 | 475 (15.833 s) | 25591 (853.033 s) |
| Cancer | 264 | 340 | 475 | 26023 (867.433 s) |

A recording without the template raises `SectionError` instead of being edited wrongly. Takes 5-10 s.
`test_sections.py::test_golden_boundaries` re-checks this when `SHREE_PROXIES_DIR` points at
`<videoId>/proxy.mp4` folders.

## Graphics

`render_graphic(graphic, out, emblem=...)` writes one effects-plan graphic as a VP9 WebM with alpha;
`render_keyword(item, style, out)` writes a keyword PNG; `branding_layer(...)` / `logo_layer(...)` give
the full-frame static layers. Fonts (Playfair Display, Cinzel, Poppins; SIL OFL) are packaged in
`data/fonts`, so every render uses the same glyphs.

The laptop kept only the keyword-text code (`tools/pro/textfx.py`, ported as is); the cards, panel and
button were rebuilt from the approved Gemini v3 assets, with layout, fonts and timing measured on them:

| check against the approved assets | result |
| --- | --- |
| card widths (from the longest line / title) | Gemini 12/13 and Cancer 10/10 within 1 px; heights exact |
| CAREER card, mean pixel difference (0-255) | 3.5 entering, about 10.5 fully shown (anti-aliasing at text edges) |
| card timing | fade 0.3 s; slide +120 px ease-out-back (overshoot -12 px at 0.3 s); lines at 0.70 / 1.17 / 1.57 s; title shimmer 0.85-1.15 s; exit 0.43 s |
| subscribe pulse | 1 +/- 6 %, period 1.2 s (fit error 0.28 px) |
| keyword PNG sizes | heights exact, widths within 7 px (the laptop had another Poppins build) |
