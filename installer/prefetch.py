#!/usr/bin/env python3
"""Pre-download the speech, wake, OCR, and browser assets Jarvis uses.

The models are normally fetched on first use; doing it during install keeps
the first "Hey Jarvis" fast. Any failure is a warning, not a failed install.
"""

from __future__ import annotations

import argparse
import subprocess
import sys


def attempt(label: str, function) -> bool:
    print(f"[prefetch] {label} ...", flush=True)
    try:
        function()
    except Exception as exc:  # noqa: BLE001 - best effort by design
        print(f"[prefetch] {label}: skipped ({exc})", flush=True)
        return False
    print(f"[prefetch] {label}: ok", flush=True)
    return True


def whisper(model: str) -> None:
    from faster_whisper import WhisperModel

    WhisperModel(model, device="cpu", compute_type="int8")


def wake_word() -> None:
    from openwakeword.model import Model
    from openwakeword.utils import download_models

    download_models(model_names=["hey_jarvis"])
    Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")


def kokoro(voice: str) -> None:
    from kokoro import KPipeline

    language = voice[0] if voice else "b"
    pipeline = KPipeline(lang_code=language, repo_id="hexgrad/Kokoro-82M")
    for _ in pipeline("Hello from Jarvis.", voice=voice):
        pass


def ocr() -> None:
    from rapidocr_onnxruntime import RapidOCR

    RapidOCR()


def browser() -> None:
    kwargs: dict = {"check": True, "timeout": 1800}
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    subprocess.run(
        [sys.executable, "-m", "playwright", "install", "chromium"],
        **kwargs,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Pre-download Jarvis assets.")
    parser.add_argument("--whisper-model", default="base")
    parser.add_argument("--voice", default="bm_george")
    parser.add_argument("--skip-whisper", action="store_true")
    parser.add_argument("--skip-wake", action="store_true")
    parser.add_argument("--skip-kokoro", action="store_true")
    parser.add_argument("--skip-ocr", action="store_true")
    parser.add_argument("--skip-browser", action="store_true")
    args = parser.parse_args()

    results: list[bool] = []
    if not args.skip_whisper:
        results.append(attempt("Whisper speech-to-text", lambda: whisper(args.whisper_model)))
    if not args.skip_wake:
        results.append(attempt("openWakeWord hey_jarvis", wake_word))
    if not args.skip_kokoro:
        results.append(attempt("Kokoro text-to-speech", lambda: kokoro(args.voice)))
    if not args.skip_ocr:
        results.append(attempt("RapidOCR screen text", ocr))
    if not args.skip_browser:
        results.append(attempt("Playwright Chromium", browser))
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
