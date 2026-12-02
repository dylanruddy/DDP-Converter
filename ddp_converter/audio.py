"""Audio preparation: any WAV -> 16-bit / 44.1 kHz stereo PCM, frame-aligned."""
from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

SAMPLE_RATE = 44100
FPS = 75
SAMPLES_PER_FRAME = SAMPLE_RATE // FPS  # 588
BYTES_PER_FRAME = SAMPLES_PER_FRAME * 4  # 2352
MAX_MINUTES = 80


class AudioError(Exception):
    pass


@dataclass
class WavInfo:
    samplerate: int
    channels: int
    samples: int

    @property
    def frames(self) -> int:
        """Frame count after conversion to 44.1 kHz, padded up to whole frames."""
        out = math.ceil(self.samples * SAMPLE_RATE / self.samplerate)
        return math.ceil(out / SAMPLES_PER_FRAME)


def probe(path: str) -> WavInfo:
    try:
        info = sf.info(path)
    except Exception as exc:  # soundfile raises RuntimeError / LibsndfileError
        raise AudioError(f"Cannot read {path}: {exc}") from exc
    if info.format != "WAV" and info.format != "WAVEX":
        raise AudioError(f"{path} is not a WAV file")
    if info.channels not in (1, 2):
        raise AudioError(f"{path}: only mono or stereo files are supported")
    if info.frames == 0:
        raise AudioError(f"{path} is empty")
    return WavInfo(info.samplerate, info.channels, info.frames)


def prepare(path: str, seed: int = 0) -> np.ndarray:
    """Return an int16 (N, 2) array at 44.1 kHz with N a multiple of 588.

    Native 16-bit/44.1 kHz files are passed through untouched; anything else is
    resampled (polyphase) and reduced to 16 bits with TPDF dither.
    """
    info = probe(path)
    native = sf.info(path).subtype == "PCM_16" and info.samplerate == SAMPLE_RATE
    if native:
        data = sf.read(path, dtype="int16", always_2d=True)[0]
        if data.shape[1] == 1:
            data = np.repeat(data, 2, axis=1)
    else:
        data = sf.read(path, dtype="float64", always_2d=True)[0]
        if data.shape[1] == 1:
            data = np.repeat(data, 2, axis=1)
        if info.samplerate != SAMPLE_RATE:
            ratio = Fraction(SAMPLE_RATE, info.samplerate)
            data = resample_poly(data, ratio.numerator, ratio.denominator, axis=0)
        rng = np.random.default_rng(seed)
        scaled = data * 32767.0
        tpdf = rng.random(scaled.shape) - rng.random(scaled.shape)
        data = np.clip(np.rint(scaled + tpdf), -32768, 32767).astype(np.int16)

    pad = (-len(data)) % SAMPLES_PER_FRAME
    if pad:
        data = np.concatenate([data, np.zeros((pad, 2), dtype=np.int16)])
    return np.ascontiguousarray(data)
