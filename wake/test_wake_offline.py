"""Offline wake-model check: feed a WAV through the same model the listener uses."""

from __future__ import annotations

import sys
import wave
from pathlib import Path

import numpy as np

CHUNK = 1280
TARGET_RATE = 16000


def load_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as wav:
        rate = wav.getframerate()
        channels = wav.getnchannels()
        width = wav.getsampwidth()
        raw = wav.readframes(wav.getnframes())
    if width != 2:
        raise ValueError(f"expected 16-bit PCM, got {width * 8}-bit")
    audio = np.frombuffer(raw, dtype=np.int16)
    if channels > 1:
        audio = audio.reshape(-1, channels)[:, 0]
    if rate != TARGET_RATE:
        from math import gcd

        from scipy.signal import resample_poly

        factor = gcd(rate, TARGET_RATE)
        audio = resample_poly(
            audio.astype(np.float32),
            TARGET_RATE // factor,
            rate // factor,
        ).astype(np.int16)
    return audio


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: test_wake_offline.py <wav> [more.wav ...]")
        return 2

    from openwakeword.model import Model

    model = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")
    for name in sys.argv[1:]:
        audio = load_wav(Path(name))
        model.reset()
        scores = []
        for start in range(0, max(0, len(audio) - CHUNK + 1), CHUNK):
            chunk = audio[start : start + CHUNK]
            prediction = model.predict(chunk)
            scores.append(max(prediction.values(), default=0.0))
        peak = max(scores, default=0.0)
        print(
            f"{Path(name).name}: samples={len(audio)} chunks={len(scores)} "
            f"peak={peak:.3f}"
        )
        top = sorted(scores, reverse=True)[:5]
        print("  top:", ", ".join(f"{value:.3f}" for value in top))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
