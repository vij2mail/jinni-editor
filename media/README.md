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
| `beauty` | Shimmer engine (unchanged port of tools/beauty) + chunked, resumable runner; presets and face model from shree-library; needs the `beauty` extra |
| `plan` | plan builder + director: keep ranges, narration-synced B-roll, card/panel/button placement, virtual cameras, keyword text, subtitles -> `plan.json`, effects-plan (v3 + `pro`), EDL, SRT |
| `render` | renderer + verify: Shimmer -> pro pass (grade + virtual cameras) -> one ffmpeg pass (overlays + frame/sample-exact trim) -> verify report; publishes only a passing render, never overwrites |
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

## Plan builder (M1-09)

`build(Inputs(...))` -> `Edit(plan, effects, edl, srt, skipped)`. Inputs are the analysis contracts
(sections, pauses, words), `decisions.json` (what the LLM nodes decide: retakes, card-drawing spans,
card text, B-roll moments, sign panel, subscribe moment) and the presets. Every timing rule is code:

| rule | from the approved edits |
| --- | --- |
| pause trim | silencedetect -38 dB; pauses >= 0.9 s shortened, 0.3 s kept each side; nothing cut in intro/welcome/DISCLAIMER/THANK YOU or card drawing; retakes removed (last take kept); snapped to frames |
| B-roll | starts at the phrase; ends at the pause where the sentence the model marked ends (or that word boundary), never past it, never across a cut, never longer than the clip; skipped under 2 s or with no clear end; 0.5 s fades |
| cards / panel / button | cards 10 s (9 s for 2 lines) unless the node gives a length, bottom-right at (1910 - w, 1010 - h); sun-sign panel 8.5 s at (1420, 200); subscribe 9.5 s at (30, 900) |
| beauty, branding, logo | reading start to one frame before the THANK YOU card |
| director (`plan/director.py`) | laptop `tools/pro/director.py` copied unchanged: shots from phrases between 0.25 s pauses, cameras A/B/C by loudness + emphasis words, first 25 s and card drawing wide, a jump cut forces a camera change, push-ins, keyword text for spoken months/years (never over a card or B-roll), chapters, dissolves, grade and voice chain from `data/preset_pro.json` |
| subtitles | one line, <= 9 words and <= 48 characters, on the edit timeline |

Checked on Gemini (`test_plan_golden.py`, needs `SHREE_GOLDEN_DIR`): 19/19 keep ranges within one
frame of the approved plan; 8/8 B-roll clips start exactly and end within 4 frames of the
hand-rounded approved ends; camera share A 0.566 / B 0.290 / C 0.144 (approved 0.564 / 0.289 / 0.147);
the same three keyword texts. On identical inputs the port gives a byte-identical `pro` block and EDL
to the laptop script.

## Renderer + verify (M1-10)

`render(plan_path, source, out, asset_root=..., opts=Options(beauty_cfg, face_model))` is the laptop
`render_edit_pro.py`; `render.graph`, `render.pro_pass`, `render.verify` and `render.audio` are its
functions ported unchanged (only paths, logging and exceptions differ). Safety rules kept: SHA-256 of
the ORIGINAL (a proxy only in reference mode, output name must contain "reference"), plan validated
against the effect-free sections, a fresh work folder per run, output never overwritten and never in
`Completed`, and the render is published only if verify passes (frame count, A/V length, audio sync
<= 1 frame at several cut points, picture on the planned frame by frame index).

New for the cloud: Shimmer runs through the chunked beauty runner, and the pro pass can run on any
frame range (`pro_pass.run(..., frames=FrameRange(a, b))`) with the grade measured once
(`pro_pass.prepare`), so M2 can split long videos into parallel tasks under 1 h.

| check | result |
| --- | --- |
| filter graph, Gemini v3 plan (no pro section) | identical to `render_edit_v3.py` (inputs, frame ranges, every filter line) |
| filter graph, Gemini pro plan | identical to `render_edit_pro.py` |
| first 60 s of Gemini (proxy, reference mode), port vs laptop script | identical graph, pro intermediate frame-for-frame identical, audio identical (MD5), same verify report (A/V lag 0 ms) |
| final video, port vs laptop | 44.25 dB PSNR - the same as two runs of the laptop script against each other (x264 with VBV is not bit-reproducible run to run) |
| synthetic render in CI | passes verify; a one-frame slip is caught; wrong SHA-256 / existing output / `Completed` / non-"reference" proxy output refused |
