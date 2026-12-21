"""Speech audio for analysis: 16 kHz mono WAV on the video clock.

Two variants, both from the ORIGINAL recording's audio stream:

* ``plain``      - only resampled/downmixed; silencedetect runs on this so pause edges keep
                   their real loudness. On the Gemini recording every cut gap of the approved
                   plan sits inside a pause found here with >= 0.28 s to spare (0.22 s on the
                   normalised audio, whose gain lifts the quiet edges of pauses).
* ``normalised`` - the laptop's speech chain for ASR/Whisper: high-pass 90 Hz, FFT denoise
                   (nf -30) and dynamic normalisation; the recordings are quiet, and Whisper
                   finds noticeably more words on this.
"""

from enum import StrEnum
from pathlib import Path

import numpy as np

from shree_media.ffmpeg import audio_align_filter, run_tool

ANALYSIS_RATE = 16_000
SPEECH_CHAIN = "highpass=f=90,afftdn=nf=-30,dynaudnorm=f=150:g=15"


class Variant(StrEnum):
    PLAIN = "plain"
    NORMALISED = "normalised"


def extract_speech(
    src: str | Path,
    out: str | Path,
    *,
    variant: Variant = Variant.PLAIN,
    audio_offset: float = 0.0,
    audio_index: int | None = None,
) -> Path:
    """Write 16 kHz mono s16 WAV, shifted onto the video clock; never overwrites ``out``."""
    out = Path(out)
    if out.exists():
        raise FileExistsError(out)
    # resample first, so the offset shift counts 16 kHz samples
    chain = f"aresample={ANALYSIS_RATE},asetpts=N/SR/TB," + audio_align_filter(audio_offset, ANALYSIS_RATE)
    chain = chain.rstrip(",")
    if variant is Variant.NORMALISED:
        chain = f"{chain},{SPEECH_CHAIN}"
    stream = f"0:a:{audio_index}" if audio_index is not None else "0:a:0"
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-n", "-i", str(src), "-map", stream, "-vn", "-ac", "1",
           "-ar", str(ANALYSIS_RATE)]  # fmt: skip
    cmd += ["-af", chain, "-c:a", "pcm_s16le", str(out)]
    run_tool(cmd)
    return out


def load_wav(path: str | Path) -> tuple[np.ndarray, int]:
    """Mono float32 samples in [-1, 1] and the sample rate (16-bit PCM WAV only)."""
    import wave

    with wave.open(str(path)) as w:
        if w.getsampwidth() != 2 or w.getnchannels() != 1:
            raise ValueError(f"{path}: expected 16-bit mono WAV")
        sr = w.getframerate()
        x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
    return x, sr
