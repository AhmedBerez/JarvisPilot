"""Shared helpers for the always-on Jarvis wake listener.

Importing this module must stay cheap: the idle listener must not pull in
OpenJarvis, Whisper, torch, or Kokoro. Only the short-lived worker imports
those heavy stacks.
"""

from __future__ import annotations

import array
import ctypes
import io
import json
import logging
import math
import os
import re
import sys
import wave
from logging.handlers import RotatingFileHandler
from pathlib import Path

WAKE_DIR = Path(__file__).resolve().parent
SAMPLE_RATE = 16000
WAKE_CHUNK = 1280
RECORD_CHUNK = 1024
SILENCE_RMS = 500.0
MAX_SPEECH_CHARS = 700

# Wake-word tunables.  Overridable from the user environment or the
# Jarvis Pilot Settings app; values outside the range are clamped.
WAKE_THRESHOLD_DEFAULT = 0.35
WAKE_THRESHOLD_RANGE = (0.10, 0.90)
MIC_GAIN_DEFAULT = 2.0
MIC_GAIN_RANGE = (1.0, 4.0)


def env_float(name: str, default: float, low: float, high: float) -> float:
    """Read a clamped float from ``name``; missing or bad values use ``default``."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if value != value:  # NaN
        return default
    return max(low, min(high, value))


def wake_threshold() -> float:
    """Wake-word detection threshold (``JARVIS_WAKE_THRESHOLD``, default 0.35)."""
    return env_float(
        "JARVIS_WAKE_THRESHOLD", WAKE_THRESHOLD_DEFAULT, *WAKE_THRESHOLD_RANGE
    )


def mic_gain() -> float:
    """Software pre-amp applied before wake detection (``JARVIS_MIC_GAIN``)."""
    return env_float("JARVIS_MIC_GAIN", MIC_GAIN_DEFAULT, *MIC_GAIN_RANGE)


# Wake-word model selection.  ``JARVIS_WAKE_MODEL`` picks a built-in
# openWakeWord preset (default ``hey_jarvis``) or ``custom``.  A custom
# openWakeWord .onnx/.tflite model is read from ``JARVIS_WAKE_MODEL_PATH``
# and its spoken phrase label from ``JARVIS_WAKE_PHRASE``.
DEFAULT_WAKE_MODEL = "hey_jarvis"
CUSTOM_WAKE_MODEL = "custom"
WAKE_PRESET_PHRASES: dict[str, str] = {
    "hey_jarvis": "Hey Jarvis",
    "alexa": "Alexa",
    "hey_mycroft": "Hey Mycroft",
    "hey_rhasspy": "Hey Rhasspy",
}
WAKE_PRESET_LABELS: dict[str, str] = {
    "hey_jarvis": "Hey Jarvis (default)",
    "alexa": "Alexa",
    "hey_mycroft": "Hey Mycroft",
    "hey_rhasspy": "Hey Rhasspy",
}


def _clean_phrase(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def wake_selection(environ=None) -> dict:
    """Resolve the configured wake model, phrase, and launch target.

    Returns a dict with keys ``mode`` ("preset" or "custom"), ``model``,
    ``phrase``, ``label``, and ``path`` (empty for presets).  Invalid
    values fall back to Hey Jarvis so the listener always starts.
    """
    env = os.environ if environ is None else environ
    model = str(env.get("JARVIS_WAKE_MODEL", "") or "").strip().lower()
    path = str(env.get("JARVIS_WAKE_MODEL_PATH", "") or "").strip()
    custom_phrase = _clean_phrase(env.get("JARVIS_WAKE_PHRASE", ""))
    if model == CUSTOM_WAKE_MODEL and path:
        label = Path(path).stem or "Custom wake word"
        return {
            "mode": "custom",
            "model": CUSTOM_WAKE_MODEL,
            "path": path,
            "phrase": custom_phrase[:48] or "Custom wake word",
            "label": label,
        }
    if model not in WAKE_PRESET_PHRASES:
        model = DEFAULT_WAKE_MODEL
    return {
        "mode": "preset",
        "model": model,
        "path": "",
        "phrase": WAKE_PRESET_PHRASES[model],
        "label": WAKE_PRESET_LABELS[model],
    }


def _phrase_pattern(phrase: str) -> str:
    words = re.findall(r"[A-Za-z0-9']+", str(phrase or ""))
    if not words:
        return ""
    return r"[\s,.:;!-]+".join(re.escape(word) for word in words)


def strip_wake_prefix(text: str, phrase: str | None = None) -> str:
    """Remove the active wake phrase (and legacy 'Hey Jarvis') from the start."""
    if phrase is None:
        phrase = wake_selection()["phrase"]
    patterns = []
    custom = _phrase_pattern(phrase)
    if custom:
        patterns.append(custom)
    patterns.append(r"(?:hey\s+)?jarvis")
    regex = r"^\s*(?:" + "|".join(patterns) + r")[\s,.:;!-]+"
    cleaned = re.sub(regex, "", str(text or ""), count=1, flags=re.IGNORECASE).strip()
    return cleaned or text


def mentions_wake_phrase(text: str, phrase: str | None = None) -> bool:
    """True if the text explicitly says the active wake phrase or 'Jarvis'."""
    if phrase is None:
        phrase = wake_selection()["phrase"]
    value = str(text or "")
    if re.search(r"\b(?:hey\s+)?jarvis\b", value, re.IGNORECASE):
        return True
    custom = _phrase_pattern(phrase)
    if custom and re.search(r"(?<![A-Za-z0-9])" + custom + r"(?![A-Za-z0-9])", value, re.IGNORECASE):
        return True
    return False


def assistant_name() -> str:
    """Display name configured in Settings (default Jarvis)."""
    raw = _clean_phrase(os.environ.get("JARVIS_ASSISTANT_NAME", ""))
    return raw[:32] or "Jarvis"


_TONES = {
    "ready": ((880, 70), (1175, 70)),
    "wake": ((1175, 80),),
    "captured": ((1568, 60),),
    "none": ((392, 100),),
    "error": ((294, 160),),
}

_THINK_RE = re.compile(r"<think\b[^>]*>.*?</think\s*>", re.IGNORECASE | re.DOTALL)
_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_URL_RE = re.compile(r"https?://\S+")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s*", re.MULTILINE)
_BULLET_RE = re.compile(r"^\s*[-+*]\s+", re.MULTILINE)
_MARK_RE = re.compile(r"[*_~>|]+")


def setup_logging(name: str) -> logging.Logger:
    """Create one rotating log per process role (single writer per file)."""
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    logger.propagate = False
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)s [pid %(process)d] %(name)s: %(message)s"
    )
    try:
        WAKE_DIR.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)
        handler = RotatingFileHandler(
            WAKE_DIR / f"{safe}.log",
            maxBytes=1_000_000,
            backupCount=2,
            encoding="utf-8",
        )
        handler.setFormatter(fmt)
        logger.addHandler(handler)
    except Exception:
        pass
    if sys.stderr is not None:
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(fmt)
        logger.addHandler(stream)
    return logger


def acquire_single_instance(name: str = r"Local\OpenJarvisWakeListener"):
    """Return a held mutex handle, or None if another listener owns it."""
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except Exception:
        return 1
    kernel32.CreateMutexW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_bool,
        ctypes.c_wchar_p,
    ]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        return 1
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return None
    return handle


def lower_priority() -> None:
    """Keep the listener below normal so games always win the CPU."""
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.SetPriorityClass(
            kernel32.GetCurrentProcess(), 0x00004000  # BELOW_NORMAL
        )
    except Exception:
        pass


def input_device():
    """Pick a microphone: explicit ``JARVIS_INPUT_DEVICE`` override, else default.

    Jarvis Pilot Settings (Voice & Mic) writes ``JARVIS_INPUT_DEVICE=<index or
    name>`` when the user picks a microphone.  Returning ``None`` lets
    sounddevice use the Windows default input device.
    """
    raw = os.environ.get("JARVIS_INPUT_DEVICE", "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            return raw
    return None


def beep(kind: str = "wake") -> None:
    """Short audible cue; never let audio problems break the loop."""
    try:
        import winsound

        for frequency, duration in _TONES.get(kind, _TONES["wake"]):
            winsound.Beep(frequency, duration)
    except Exception:
        pass


def rms(raw: bytes) -> float:
    """RMS amplitude of 16-bit little-endian PCM."""
    if not raw:
        return 0.0
    if len(raw) % 2:
        raw = raw[:-1]
    samples = array.array("h")
    samples.frombytes(raw)
    if not samples:
        return 0.0
    return math.sqrt(sum(value * value for value in samples) / len(samples))


def frames_to_wav(frames: list[bytes], sample_rate: int = SAMPLE_RATE) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(b"".join(frames))
    return buffer.getvalue()


def record_until_silence(
    *,
    sample_rate: int = SAMPLE_RATE,
    silence_threshold: float = SILENCE_RMS,
    silence_seconds: float = 1.5,
    startup_silence_seconds: float = 8.0,
    max_seconds: float = 20.0,
    on_speech=None,
    timing: dict | None = None,
) -> bytes | None:
    """Record one utterance and return WAV bytes, or None if nobody spoke.

    ``on_speech`` fires once on the first voiced chunk so the caller can start
    the heavy worker while the user is still talking.
    """
    import sounddevice as sd

    frames: list[bytes] = []
    has_speech = False
    silence_chunks = 0
    chunk = RECORD_CHUNK
    chunks_per_second = sample_rate / chunk
    silence_needed = max(1, int(silence_seconds * chunks_per_second))
    startup_chunks = max(1, int(startup_silence_seconds * chunks_per_second))
    max_chunks = max(1, int(max_seconds * chunks_per_second))

    with sd.RawInputStream(
        samplerate=sample_rate,
        channels=1,
        dtype="int16",
        blocksize=chunk,
        device=input_device(),
    ) as stream:
        for _ in range(max_chunks):
            raw, _overflowed = stream.read(chunk)
            data = bytes(raw)
            frames.append(data)
            amplitude = rms(data)
            if amplitude > silence_threshold:
                if not has_speech:
                    has_speech = True
                    if timing is not None:
                        timing["speech_onset_seconds"] = (len(frames) - 1) / chunks_per_second
                    if on_speech is not None:
                        try:
                            on_speech()
                        except Exception:
                            pass
                silence_chunks = 0
            elif not has_speech and len(frames) >= startup_chunks:
                return None
            elif has_speech:
                silence_chunks += 1
                if silence_chunks >= silence_needed:
                    break

    if not has_speech:
        return None
    return frames_to_wav(frames, sample_rate)


def write_wav_atomic(path: Path, data: bytes) -> None:
    """Write via rename so the worker never reads a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)


def write_json_atomic(path: Path, payload: dict) -> None:
    """Write JSON via rename for the same worker-safety guarantee."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def describe_confirmation(prompt: str) -> str:
    """Turn the tool executor's verbose prompt into something speakable."""
    match = re.search(r"tool '([^']+)' with args (.+?)\?$", prompt)
    if not match:
        return "I need your permission for an action. Say yes or no."
    tool, args = match.group(1), match.group(2)
    labels = {
        "shell_exec": "run a system command",
        "file_write": "write a file",
        "file_read": "read a file",
        "code_interpreter": "run code",
    }
    label = labels.get(tool, f"use the {tool.replace('_', ' ')} tool")
    detail = re.sub(r"[{}\[\]\"']", " ", args)
    detail = re.sub(r"\s+", " ", detail).strip(" ,")
    if len(detail) > 120:
        detail = detail[:117].rstrip() + "..."
    return f"I need permission to {label}. {detail} Say yes or no."


_APP_COMMAND_RE = re.compile(
    r"^\s*(?:please\s+)?"
    r"(?:open|launch|start|run|close|quit|exit|kill|stop)\b",
    re.IGNORECASE,
)
_APP_WORD_FIXES = (
    (re.compile(r"\bwhats\s*app\b", re.IGNORECASE), "WhatsApp"),
    (re.compile(r"\bwhat'?s\s*app\b", re.IGNORECASE), "WhatsApp"),
    (re.compile(r"\bwats\s*up\b", re.IGNORECASE), "WhatsApp"),
    (re.compile(r"\bvisual\s+studio\s+code\b", re.IGNORECASE), "Visual Studio Code"),
    (re.compile(r"\bvs\s*code\b", re.IGNORECASE), "Visual Studio Code"),
    (re.compile(r"\bnotepad\s+plus\s*plus\b", re.IGNORECASE), "Notepad++"),
    (re.compile(r"\byou\s*tube\b", re.IGNORECASE), "YouTube"),
    (re.compile(r"\bg\s*mail\b", re.IGNORECASE), "Gmail"),
    (re.compile(r"\bgit\s*hub\b", re.IGNORECASE), "GitHub"),
    (re.compile(r"\bchat\s*gpt\b", re.IGNORECASE), "ChatGPT"),
    (re.compile(r"\bface\s*book\b", re.IGNORECASE), "Facebook"),
    (re.compile(r"\binsta\s*gram\b", re.IGNORECASE), "Instagram"),
    (re.compile(r"\btele\s*gram\b", re.IGNORECASE), "Telegram"),
)
_APP_ALIAS_FIXES = (
    (re.compile(r"\bdis\b", re.IGNORECASE), "Discord"),
    (re.compile(r"\bdc\b", re.IGNORECASE), "Discord"),
    (re.compile(r"\bwa\b", re.IGNORECASE), "WhatsApp"),
    (re.compile(r"\bspot\b", re.IGNORECASE), "Spotify"),
    (re.compile(r"\bgx\b", re.IGNORECASE), "Opera GX"),
    (re.compile(r"\bnpp\b", re.IGNORECASE), "Notepad++"),
    (re.compile(r"\bcalc\b", re.IGNORECASE), "Calculator"),
    (re.compile(r"\bfiles\b", re.IGNORECASE), "File Explorer"),
    (re.compile(r"\bexplorer\b", re.IGNORECASE), "File Explorer"),
    (re.compile(r"\bwt\b", re.IGNORECASE), "Terminal"),
    (re.compile(r"\bbrowser\b", re.IGNORECASE), "Opera GX"),
    (re.compile(r"\bmusic\b", re.IGNORECASE), "Spotify"),
)

# Whisper frequently hears Discord's "Deafen" button as "death and"/"defen".
_CLICK_MISHEAR_FIXES = (
    (re.compile(r"\bdeath\s+and\b", re.IGNORECASE), "deafen"),
    (re.compile(r"\bdefen\b", re.IGNORECASE), "deafen"),
    (re.compile(r"\bdeaf\s+in\b", re.IGNORECASE), "deafen"),
    (re.compile(r"\bdeefen\b", re.IGNORECASE), "deafen"),
    (re.compile(r"\bdeafened\b", re.IGNORECASE), "deafen"),
)


def normalize_app_names(text: str) -> str:
    """Fix common speech-to-text splits of app names.

    "Open what's up" is almost always WhatsApp, but a bare "what's up"
    greeting must stay a greeting. Short aliases such as "dis" are only
    expanded after an open/launch/close command.
    """
    value = str(text or "").strip()
    if not value:
        return value
    for pattern, replacement in _APP_WORD_FIXES:
        value = pattern.sub(replacement, value)
    if re.search(r"\b(click|tap|press|hit|push)\b", value, re.IGNORECASE):
        for pattern, replacement in _CLICK_MISHEAR_FIXES:
            value = pattern.sub(replacement, value)
    # "Hoping Spotify" / "Plus Steam" after the wake word means "open ...".
    value = re.sub(
        r"^\s*(?:hoping|plus)\s+(?=(?:discord|spotify|steam|opera|whatsapp|youtube|chrome|edge|firefox|vs\s+code|code)\b)",
        "Open ",
        value,
        flags=re.IGNORECASE,
    )
    if _APP_COMMAND_RE.match(value):
        for pattern, replacement in _APP_ALIAS_FIXES:
            value = pattern.sub(replacement, value)
        if re.fullmatch(
            r"\s*(?:please\s+)?"
            r"(?:open|launch|start|run|close|quit|exit|kill|stop)"
            r"\s+(?:the\s+)?code\s*[.!]?\s*",
            value,
            re.IGNORECASE,
        ):
            value = re.sub(
                r"\bcode\b", "Visual Studio Code", value, count=1,
                flags=re.IGNORECASE,
            )
        value = re.sub(
            r"\bwhat'?s\s*up\b", "WhatsApp", value, flags=re.IGNORECASE
        )
        value = re.sub(r"\bwhats\s*up\b", "WhatsApp", value, flags=re.IGNORECASE)
    return value


def is_yes(text: str) -> bool:
    """Strict approval check; anything ambiguous counts as no."""
    low = f" {text.lower()} "
    low = re.sub(r"[^a-z' ]+", " ", low)
    low = re.sub(r"\s+", " ", low)
    words = set(low.split())
    if words & {
        "no",
        "nope",
        "nah",
        "cancel",
        "stop",
        "deny",
        "dont",
        "negative",
    }:
        return False
    if "do not" in low:
        return False
    if words & {
        "yes",
        "yeah",
        "yep",
        "yup",
        "approve",
        "confirm",
        "allow",
        "affirmative",
    }:
        return True
    return "go ahead" in low or "do it" in low


def clean_for_speech(text: str) -> str:
    """Strip Markdown/URLs and cap length so replies stay listenable."""
    value = str(text or "")
    value = _THINK_RE.sub(" ", value)
    value = _FENCE_RE.sub(" ", value)
    value = re.sub(r"`([^`]*)`", r"\1", value)
    value = _IMAGE_RE.sub(" ", value)
    value = _LINK_RE.sub(r"\1", value)
    value = _URL_RE.sub(" ", value)
    value = _HEADING_RE.sub("", value)
    value = _MARK_RE.sub(" ", value)
    value = _BULLET_RE.sub("", value)
    value = re.sub(r"\s*\n\s*", ". ", value)
    value = re.sub(r"\.{2,}", ".", value)
    value = re.sub(r"\s+", " ", value).strip()
    if len(value) > MAX_SPEECH_CHARS:
        cut = value[:MAX_SPEECH_CHARS]
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0]
        value = cut.rstrip(".,;:") + "."
    return value


__all__ = [
    "WAKE_DIR",
    "SAMPLE_RATE",
    "WAKE_CHUNK",
    "SILENCE_RMS",
    "setup_logging",
    "acquire_single_instance",
    "lower_priority",
    "beep",
    "rms",
    "record_until_silence",
    "write_wav_atomic",
    "describe_confirmation",
    "is_yes",
    "normalize_app_names",
    "clean_for_speech",
]
