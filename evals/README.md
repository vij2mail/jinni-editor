# shree-evals

Golden-video and LLM-node evaluations (M1, M3).

## Golden videos (M1-11)

The approved Gemini (`fd8bc9bd…`) and Cancer (`806f84b8…`) edits are the reference every media
change is checked against. Their recordings, transcripts and licensed B-roll are private, so the
package lives in the dev bucket `gs://jinni-editor-dev-shree-golden/v1/` (never in this public repo);
the approved plans themselves are in `contracts/tests/fixtures/`.

| variant | what | when |
| --- | --- | --- |
| `60s` (~300 MB) | first 60 s of each proxy + transcripts, analysis audio, approved assets, the laptop beauty engine | every PR that touches media/contracts/evals (`media golden checks` in `ci.yml`, part of `ci-ok`); fetched from the private bucket on each run, never stored in the Actions cache |
| `full` (~1 GB) | + the whole proxies | Mondays and on demand (`golden-full.yml`) |

What runs (`pytest -m golden`, both videos unless noted):

| test | 60s | full |
| --- | --- | --- |
| `test_sections.py` | opening boundaries frame-exact (264 / 340 / 475) | + THANK YOU card (Gemini 25591, Cancer 26023) |
| `test_align_golden.py` | word times vs the approved subtitles | same |
| `test_plan_golden.py` | keep ranges within 1 frame, B-roll within 5 frames and never past the sentence, card placement, beauty range; Gemini director vs the approved pro plan | same |
| `test_graphics.py` | CAREER card vs the approved WebM (Gemini) | same |
| `test_beauty.py` | Shimmer port byte-identical to the laptop engine on 30 frames (Gemini) | same |
| `test_render_golden.py` | 58-s reference render (Gemini pro plan, Cancer v3 plan) passes verify | whole video |

Run locally: `uv run python -m shree_evals.golden fetch --bucket jinni-editor-dev-shree-golden --variant 60s --dest .golden`
(needs `gcloud auth login`), then `SHREE_GOLDEN_ROOT=.golden SHREE_GOLDEN_VARIANT=60s uv run pytest -m golden`.

Updating the package: `scripts\golden\upload.cmd` on Vijay's laptop builds it from the Workshop
folders (`python -m shree_evals.golden build`), checks every SHA-256 and rsyncs it to the bucket.
Bump `VERSION` in `shree_evals/golden.py` for a new package instead of changing `v1` in place.
