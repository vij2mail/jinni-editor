"""intake-job (phase 1-intake): everything that needs the ORIGINAL recording, done once.

Reads Jinni's ``manifest.json`` and the original from shree-raw (``JobArgs.manifest_uri``), checks the
original's size and SHA-256 against the manifest, then writes (all on the original's clock):

* ``probe.json``            MediaProbe: size, exact frame count, frame rate, audio offset, colour
* ``audio_plain.wav``       16 kHz mono, only resampled: pauses are detected on this
* ``audio_normalised.wav``  16 kHz mono through the speech chain: ASR and Whisper listen to this
* ``sections.json``         frame-exact intro / welcome / disclaimer / reading / end card
* ``proxy.mp4``             Jinni's proxy (hash checked) or, if it sent none, one made here

The original is never modified; the local copy is deleted before the outputs are uploaded so the
in-memory disk holds at most the original plus the proxy.
"""

from __future__ import annotations

import shutil

from shree_contracts import Manifest
from shree_media.audio import Variant, extract_speech
from shree_media.probe import count_frames, run_ffprobe
from shree_media.probe import to_contract as probe_contract
from shree_media.proxy import make_proxy
from shree_media.sections import detect as detect_sections

from shree_jobs.runtime import JobContext
from shree_jobs.runtime.storage import join

#: Cloud Run's disk is memory (intake-job: 8 GiB). Larger originals need a bucket mount instead.
MAX_SOURCE_BYTES = 5 * 1024**3


class IntakeError(ValueError):
    """The upload itself is wrong (other video, missing or wrong-sized original, no audio, frame size):
    retrying cannot fix it."""

    permanent = True


def work(ctx: JobContext) -> None:
    args = ctx.args
    assert args.manifest_uri is not None  # JobArgs enforces it for intake
    manifest = Manifest.model_validate_json(ctx.read_input(args.manifest_uri))
    if manifest.videoId != args.video_id:
        raise IntakeError(f"manifest is for video {manifest.videoId}, the job for {args.video_id}")
    folder = args.manifest_uri.rsplit("/", 1)[0]

    src_uri = join(folder, manifest.sourceFile)
    info = ctx.storage.stat(src_uri)
    if info is None:
        raise IntakeError(f"original not found: {src_uri}")
    if info.bytes != manifest.sourceBytes:
        raise IntakeError(f"{src_uri} has {info.bytes} bytes, the manifest says {manifest.sourceBytes}")
    if info.bytes > MAX_SOURCE_BYTES:
        raise IntakeError(f"original is {info.bytes / 1024**3:.1f} GiB; intake handles up to 5 GiB")
    suffix = "." + manifest.sourceFile.rsplit(".", 1)[-1] if "." in manifest.sourceFile else ""
    src = ctx.fetch_uri(src_uri, manifest.sourceSha256, name=f"source{suffix}")

    media = run_ffprobe(src)
    if not media.has_audio:
        raise IntakeError("the original has no audio stream")
    if (media.width, media.height) != (manifest.source.width, manifest.source.height):
        raise IntakeError(
            f"original is {media.width}x{media.height}, the manifest says "
            f"{manifest.source.width}x{manifest.source.height}"
        )
    frames = count_frames(src)
    ids = {"video_id": args.video_id, "source_sha256": manifest.sourceSha256}
    probe = probe_contract(media, total_frames=frames, **ids)
    out = ctx.out_dir
    (out / "probe.json").write_text(probe.model_dump_json(indent=2), encoding="utf-8")

    for variant in Variant:
        extract_speech(
            src, out / f"audio_{variant.value}.wav", variant=variant, audio_offset=media.audio_offset
        )

    sections = detect_sections(src, fps=media.fps, **ids)
    (out / "sections.json").write_text(sections.model_dump_json(indent=2), encoding="utf-8")

    if manifest.proxyFile and manifest.proxySha256:
        proxy = ctx.fetch_uri(join(folder, manifest.proxyFile), manifest.proxySha256, name="proxy.mp4")
        shutil.move(proxy, out / "proxy.mp4")
    else:
        make_proxy(src, out / "proxy.mp4", has_audio=True, frames=frames)
    src.unlink()
