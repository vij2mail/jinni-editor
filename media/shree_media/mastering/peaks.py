# ruff: noqa: E501
"""Peak handling for delivered audio: a 4x-oversampled look-ahead limiter, fast for the reading (each peak
treated alone) and smooth for the protected sections (held loud material). Values chosen on the real
batch recordings (Dec 2026, PRs #142-#143).
"""

from __future__ import annotations

OVERSAMPLE = 4


#: peak-only limiting, chosen on the real originals (Dec 2026; whole files, real AAC encode, the three check
#: windows): their recorder keeps table knocks / card taps up to +5.5 dBFS, 10 dB above the speech. A 0.1 ms
#: look-ahead and a 1 ms release treat each peak alone: closest to the minimum possible change to the
#: waveform without the true-peak overshoot a hard clip gives after the AAC encode (0.5 ms / 3 ms changed
#: 2 dB more; a 4x clip then this limiter 2-4 dB less, but peaked at -0.1 to +0.6 dBTP after the encode).
LIMITER_ATTACK_MS = 0.1
LIMITER_RELEASE_MS = 1
LIMITER_HEADROOM_DB = 0.5  # first try: ceiling this far below --tp (lowered by 0.5 dB if the AAC overshoots)


#: the protected sections (from the edit: intro music, end card) can hold loud material: a smooth limiter
#: (1 ms look-ahead, 50 ms release) brings them under the ceiling first, so the fast one finds nothing to shape
PROTECTED_ATTACK_MS = 1
PROTECTED_RELEASE_MS = 50


def peak_limiter(limit_dbfs: float, sr: int, attack_ms: float = LIMITER_ATTACK_MS,
                 release_ms: float = LIMITER_RELEASE_MS) -> str:  # fmt: skip
    lim = 10 ** (limit_dbfs / 20)
    return (f"aresample={sr * OVERSAMPLE}:resampler=soxr,alimiter=limit={lim:.6f}:level=false:"
            f"attack={attack_ms}:release={release_ms}:asc=1:latency=1,aresample={sr}:resampler=soxr")  # fmt: skip
