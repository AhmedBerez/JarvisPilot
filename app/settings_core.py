"""Settings model and persistence for the Jarvis Pilot desktop app.

Standard-library only, so the Tkinter settings app works inside the install
virtualenv with no extra dependencies and every rule here can be unit-tested
without touching the real registry, shortcuts, or config files.

What the settings app controls:

* user environment variables (``HKCU\\Environment``) read by the wake
  listener, the speech worker, and the LLM router
  (``JARVIS_INPUT_DEVICE``, ``JARVIS_WAKE_THRESHOLD``, ``JARVIS_MIC_GAIN``,
  ``JARVIS_LIGHT_MODEL``, ``JARVIS_BIG_MODEL``, ``JARVIS_VISION_MODEL``,
  ``JARVIS_CLOUD_TIERS``, ``JARVIS_GOODNIGHT_DRYRUN``,
  ``JARVIS_WORKER_IDLE_SECONDS``)
* ``config.toml`` keys ``intelligence.default_model`` and
  ``[speech] voice_id`` / ``voice_speed`` (comments and every other section
  are preserved; the previous file is backed up before each change)
* ``router_state.json`` (``local_only``, used by the voice commands
  "go local" / "go online")
* the Startup shortcut ``Jarvis.lnk`` (Start with Windows)

The values are only read by Jarvis when the wake listener (re)starts, so the
GUI offers "Save & Restart Jarvis".
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

_APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

import persona as persona_mod  # noqa: E402

APP_NAME = "Jarvis Pilot"
APP_VERSION = "1.0.0"

# ---------------------------------------------------------------------------
# defaults (kept in sync with the wake listener, installer, and router)
# ---------------------------------------------------------------------------

DEFAULT_LIGHT_MODEL = "qwen3.5:2b"
DEFAULT_BIG_MODEL = "qwen3.5:9b"
DEFAULT_VISION_MODEL = "qwen3.5:2b"
DEFAULT_VOICE_ID = "bm_george"
DEFAULT_VOICE_SPEED = 1.0
DEFAULT_WAKE_THRESHOLD = 0.35
DEFAULT_MIC_GAIN = 2.0
DEFAULT_IDLE_MINUTES = 5
DEFAULT_WAKE_MODEL = "hey_jarvis"
DEFAULT_WAKE_PHRASE = "Hey Jarvis"
CUSTOM_WAKE_MODEL = "custom"
DEFAULT_ASSISTANT_NAME = persona_mod.DEFAULT_NAME
DEFAULT_PERSONALITY = persona_mod.DEFAULT_PERSONALITY
DEFAULT_SPOTIFY_REDIRECT_URI = "http://127.0.0.1:8888/callback"
DEFAULT_IDE = "auto"
DEFAULT_DISCORD_MUTE_HOTKEY = "ctrl+shift+m"
DEFAULT_DISCORD_DEAFEN_HOTKEY = "ctrl+shift+d"

#: Built-in openWakeWord models.  The ONNX file is downloaded on first use.
WAKE_MODELS: list[tuple[str, str, str]] = [
    ("hey_jarvis", "Hey Jarvis (default)", "Hey Jarvis"),
    ("alexa", "Alexa", "Alexa"),
    ("hey_mycroft", "Hey Mycroft", "Hey Mycroft"),
    ("hey_rhasspy", "Hey Rhasspy", "Hey Rhasspy"),
]
WAKE_MODEL_IDS = [model_id for model_id, _label, _phrase in WAKE_MODELS]

#: IDE ids, kept in sync with ``ide_integration.IDE_CATALOG``.
IDE_CHOICES: list[tuple[str, str]] = [
    ("auto", "Auto (first installed)"),
    ("vscode", "Visual Studio Code"),
    ("cursor", "Cursor"),
    ("intellij", "IntelliJ IDEA"),
    ("pycharm", "PyCharm"),
    ("android_studio", "Android Studio"),
    ("notepadpp", "Notepad++"),
    ("custom", "Custom IDE"),
]
IDE_IDS = [ide_id for ide_id, _label in IDE_CHOICES]

WAKE_THRESHOLD_RANGE = (0.10, 0.90)
MIC_GAIN_RANGE = (1.0, 4.0)
VOICE_SPEED_RANGE = (0.5, 2.0)
IDLE_MINUTES_RANGE = (1, 30)
NAME_MAX = persona_mod.MAX_NAME_LENGTH
INSTRUCTIONS_MAX = persona_mod.MAX_INSTRUCTIONS_LENGTH

ENV_INPUT_DEVICE = "JARVIS_INPUT_DEVICE"
ENV_WAKE_THRESHOLD = "JARVIS_WAKE_THRESHOLD"
ENV_MIC_GAIN = "JARVIS_MIC_GAIN"
ENV_LIGHT_MODEL = "JARVIS_LIGHT_MODEL"
ENV_BIG_MODEL = "JARVIS_BIG_MODEL"
ENV_VISION_MODEL = "JARVIS_VISION_MODEL"
ENV_CLOUD_TIERS = "JARVIS_CLOUD_TIERS"
ENV_GOODNIGHT_DRYRUN = "JARVIS_GOODNIGHT_DRYRUN"
ENV_WORKER_IDLE_SECONDS = "JARVIS_WORKER_IDLE_SECONDS"
ENV_WAKE_MODEL = "JARVIS_WAKE_MODEL"
ENV_WAKE_PHRASE = "JARVIS_WAKE_PHRASE"
ENV_WAKE_MODEL_PATH = "JARVIS_WAKE_MODEL_PATH"
ENV_ASSISTANT_NAME = persona_mod.ENV_ASSISTANT_NAME
ENV_PERSONALITY = persona_mod.ENV_PERSONALITY
ENV_CUSTOM_INSTRUCTIONS = persona_mod.ENV_CUSTOM_INSTRUCTIONS
ENV_ACCESS_SHELL = "JARVIS_ACCESS_SHELL"
ENV_ACCESS_FILES = "JARVIS_ACCESS_FILES"
ENV_ACCESS_APPS = "JARVIS_ACCESS_APPS"
ENV_ACCESS_SCREEN = "JARVIS_ACCESS_SCREEN"
ENV_ACCESS_WEB = "JARVIS_ACCESS_WEB"
ENV_ACCESS_POWER = "JARVIS_ACCESS_POWER"
ENV_ACCESS_INTEGRATIONS = "JARVIS_ACCESS_INTEGRATIONS"
ENV_ROUTER_PORT = "JARVIS_ROUTER_PORT"
ENV_OLLAMA_HOST = "OLLAMA_HOST"
ENV_WORKSPACE = "JARVIS_WORKSPACE"
ENV_DISCORD_MUTE_HOTKEY = "JARVIS_DISCORD_MUTE_HOTKEY"
ENV_DISCORD_DEAFEN_HOTKEY = "JARVIS_DISCORD_DEAFEN_HOTKEY"
ENV_CUSTOM_API_ENABLED = "JARVIS_CUSTOM_API_ENABLED"
ENV_CUSTOM_API_BASE_URL = "JARVIS_CUSTOM_API_BASE_URL"
ENV_CUSTOM_API_MODEL = "JARVIS_CUSTOM_API_MODEL"
ENV_CUSTOM_API_KEY = "JARVIS_CUSTOM_API_KEY"

# Settings field -> user environment variable.  ``big_model`` is listed here
# too, but its target value is always the chosen model (never "unset"), and
# it is also mirrored into config.toml.  Integration settings live in
# ``integrations.json`` instead.
ENV_FIELDS: dict[str, str] = {
    "input_device": ENV_INPUT_DEVICE,
    "wake_threshold": ENV_WAKE_THRESHOLD,
    "mic_gain": ENV_MIC_GAIN,
    "wake_model": ENV_WAKE_MODEL,
    "wake_phrase": ENV_WAKE_PHRASE,
    "wake_model_path": ENV_WAKE_MODEL_PATH,
    "light_model": ENV_LIGHT_MODEL,
    "big_model": ENV_BIG_MODEL,
    "vision_model": ENV_VISION_MODEL,
    "assistant_name": ENV_ASSISTANT_NAME,
    "personality": ENV_PERSONALITY,
    "custom_instructions": ENV_CUSTOM_INSTRUCTIONS,
    "cloud_tiers": ENV_CLOUD_TIERS,
    "goodnight_dryrun": ENV_GOODNIGHT_DRYRUN,
    "worker_idle_minutes": ENV_WORKER_IDLE_SECONDS,
    "access_shell": ENV_ACCESS_SHELL,
    "access_files": ENV_ACCESS_FILES,
    "access_apps": ENV_ACCESS_APPS,
    "access_screen": ENV_ACCESS_SCREEN,
    "access_web": ENV_ACCESS_WEB,
    "access_power": ENV_ACCESS_POWER,
    "access_integrations": ENV_ACCESS_INTEGRATIONS,
    "discord_mute_hotkey": ENV_DISCORD_MUTE_HOTKEY,
    "discord_deafen_hotkey": ENV_DISCORD_DEAFEN_HOTKEY,
}

#: Fields persisted in ``~/.openjarvis/integrations.json`` (no secrets/tokens).
INTEGRATION_FIELDS: tuple[str, ...] = (
    "spotify_enabled",
    "spotify_client_id",
    "spotify_redirect_uri",
    "discord_enabled",
    "discord_rpc_enabled",
    "discord_client_id",
    "discord_bot_enabled",
    "discord_default_guild",
    "ide_enabled",
    "default_ide",
    "custom_ide_name",
    "custom_ide_path",
    "projects_dir",
    "custom_api_enabled",
    "custom_api_base_url",
    "custom_api_model",
)

INTEGRATION_DEFAULTS: dict[str, Any] = {
    "spotify_enabled": False,
    "spotify_client_id": "",
    "spotify_redirect_uri": DEFAULT_SPOTIFY_REDIRECT_URI,
    "discord_enabled": True,
    "discord_rpc_enabled": False,
    "discord_client_id": "",
    "discord_bot_enabled": False,
    "discord_default_guild": "",
    "ide_enabled": True,
    "default_ide": DEFAULT_IDE,
    "custom_ide_name": "",
    "custom_ide_path": "",
    "projects_dir": "",
    "custom_api_enabled": False,
    "custom_api_base_url": "",
    "custom_api_model": "",
}

TRUTHY = {"1", "true", "yes"}
DEFAULT_ROUTER_PORT = 11435
DEFAULT_OLLAMA_HOST = "http://127.0.0.1:11434"
MUTEX_NAME = r"Local\OpenJarvisWakeListener"
CREATE_NO_WINDOW = 0x08000000
_WRITE_LOCK = threading.RLock()
_BACKUP_KEEP = 5

#: Kokoro voices offered in the app (curated upstream list, default first).
KOKORO_VOICES: list[tuple[str, str]] = [
    ("bm_george", "British male · default"),
    ("bm_lewis", "British male"),
    ("bf_emma", "British female"),
    ("bf_isabella", "British female"),
    ("af_heart", "American female"),
    ("af_bella", "American female"),
    ("af_nicole", "American female"),
    ("af_sarah", "American female"),
    ("af_sky", "American female"),
    ("am_adam", "American male"),
    ("am_michael", "American male"),
    ("zf_xiaobei", "Mandarin female"),
    ("zf_xiaoni", "Mandarin female"),
    ("zf_xiaoxiao", "Mandarin female"),
    ("zf_xiaoyi", "Mandarin female"),
    ("zm_yunjian", "Mandarin male"),
    ("zm_yunxi", "Mandarin male"),
    ("zm_yunxia", "Mandarin male"),
    ("zm_yunyang", "Mandarin male"),
    ("jf_alpha", "Japanese female"),
    ("jf_gongitsune", "Japanese female"),
    ("jm_kumo", "Japanese male"),
]
VOICE_IDS = [voice for voice, _label in KOKORO_VOICES]
#: Voice id -> "male" / "female", derived from the curated Kokoro labels.
VOICE_GENDER: dict[str, str] = {
    voice: ("female" if "female" in label.lower() else "male")
    for voice, label in KOKORO_VOICES
}

_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}$")
_CUSTOM_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,119}$")
_VOICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_DISCORD_CLIENT_ID_RE = re.compile(r"^\d{15,25}$")
_FALSE_VALUES = {"0", "false", "no", "off", "disabled"}


def wake_label(model_id: str) -> str:
    for candidate, label, _phrase in WAKE_MODELS:
        if candidate == model_id:
            return label
    if model_id == CUSTOM_WAKE_MODEL:
        return "Custom openWakeWord model"
    return model_id or DEFAULT_WAKE_MODEL


def wake_phrase_for_model(
    model_id: str, model_path: str = "", custom_phrase: str = ""
) -> str:
    """Canonical spoken phrase for a built-in model, or the custom phrase."""
    chosen = str(model_id or "").strip()
    if chosen == CUSTOM_WAKE_MODEL:
        cleaned = re.sub(r"\s+", " ", str(custom_phrase or "")).strip()
        return cleaned or "Custom wake word"
    for candidate, _label, phrase in WAKE_MODELS:
        if candidate == chosen:
            return phrase
    return DEFAULT_WAKE_PHRASE


def ide_label(ide_id: str) -> str:
    for candidate, label in IDE_CHOICES:
        if candidate == ide_id:
            return label
    return ide_id


def _parse_access(value: Any) -> bool:
    if value is None:
        return True
    raw = str(value).strip().lower()
    if not raw:
        return True
    return raw not in _FALSE_VALUES


# ---------------------------------------------------------------------------
# small value helpers
# ---------------------------------------------------------------------------


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def parse_float(value: Any, default: float) -> float:
    """Parse a float from env/config text; missing, bad, NaN and inf -> default."""
    if value is None:
        return default
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return default
    if number != number or number in (float("inf"), float("-inf")):
        return default
    return number


def parse_bool_flag(value: Any) -> bool:
    return str(value or "").strip().lower() in TRUTHY


# ---------------------------------------------------------------------------
# environment stores
# ---------------------------------------------------------------------------


class EnvStore:
    """Minimal interface over persistent user environment variables."""

    def get(self, name: str) -> str | None:
        raise NotImplementedError

    def set(self, name: str, value: str) -> None:
        raise NotImplementedError

    def delete(self, name: str) -> None:
        raise NotImplementedError


class MemoryEnvStore(EnvStore):
    """In-memory store used by tests and dry runs."""

    def __init__(self, values: dict[str, str] | None = None) -> None:
        self.values: dict[str, str] = dict(values or {})
        self.writes: dict[str, str | None] = {}

    def get(self, name: str) -> str | None:
        return self.values.get(name)

    def set(self, name: str, value: str) -> None:
        self.values[name] = str(value)
        self.writes[name] = str(value)

    def delete(self, name: str) -> None:
        self.values.pop(name, None)
        self.writes[name] = None


class RegistryEnvStore(EnvStore):
    """Windows user environment variables (``HKCU\\Environment``).

    New processes receive changes after Explorer picks up the
    ``WM_SETTINGCHANGE`` broadcast; already running processes (like the wake
    listener) need a restart, which the settings app offers.
    """

    KEY = r"Environment"

    def __init__(self, *, notify: bool = True) -> None:
        self.notify = notify
        self._batch_depth = 0
        self._batch_dirty = False

    def batch(self):
        """Defer WM_SETTINGCHANGE broadcasts until the block exits."""
        store = self

        class _Batch:
            def __enter__(self):
                store._batch_depth += 1
                return store

            def __exit__(self, exc_type, exc, tb):
                store._batch_depth = max(0, store._batch_depth - 1)
                if store._batch_depth == 0 and store._batch_dirty:
                    store._batch_dirty = False
                    store._broadcast()
                return False

        return _Batch()

    @staticmethod
    def _winreg():
        import winreg

        return winreg

    def get(self, name: str) -> str | None:
        winreg = self._winreg()
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, self.KEY, 0, winreg.KEY_READ
            ) as key:
                value, _kind = winreg.QueryValueEx(key, name)
                return str(value) if value is not None else None
        except OSError:
            return None

    def set(self, name: str, value: str) -> None:
        winreg = self._winreg()
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, self.KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, str(value))
        if self._batch_depth:
            self._batch_dirty = True
        else:
            self._broadcast()

    def delete(self, name: str) -> None:
        winreg = self._winreg()
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, self.KEY, 0, winreg.KEY_SET_VALUE
            ) as key:
                winreg.DeleteValue(key, name)
        except FileNotFoundError:
            return
        if self._batch_depth:
            self._batch_dirty = True
        else:
            self._broadcast()

    def _broadcast(self) -> None:
        if not self.notify or os.name != "nt":
            return
        try:
            HWND_BROADCAST = 0xFFFF
            WM_SETTINGCHANGE = 0x001A
            SMTO_ABORTIFHUNG = 0x0002
            result = ctypes.c_ulong()
            ctypes.windll.user32.SendMessageTimeoutW(
                HWND_BROADCAST,
                WM_SETTINGCHANGE,
                0,
                ctypes.c_wchar_p("Environment"),
                SMTO_ABORTIFHUNG,
                1500,
                ctypes.byref(result),
            )
        except Exception:
            pass


# ---------------------------------------------------------------------------
# paths
# ---------------------------------------------------------------------------


def read_marker(root: Path) -> dict[str, Any]:
    try:
        payload = json.loads((root / ".jarvis-install.json").read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def default_config_home(root: Path | None = None) -> Path:
    """Config folder: env override, then the installer marker, then ~/.openjarvis."""
    home = os.environ.get("OPENJARVIS_HOME", "").strip()
    if home:
        return Path(home).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "openjarvis"
    if root is not None:
        recorded = str(read_marker(root).get("config_home") or "").strip()
        if recorded:
            return Path(recorded)
    return Path.home() / ".openjarvis"


@dataclass(frozen=True)
class AppPaths:
    root: Path
    app_dir: Path
    wake_dir: Path
    config_home: Path
    startup_shortcut: Path
    start_menu_dir: Path

    @property
    def config_file(self) -> Path:
        return self.config_home / "config.toml"

    @property
    def router_state_file(self) -> Path:
        return self.config_home / "router_state.json"

    @property
    def env_file(self) -> Path:
        return self.config_home / ".env"

    @property
    def integrations_file(self) -> Path:
        return self.config_home / "integrations.json"

    @property
    def spotify_token_file(self) -> Path:
        return self.config_home / "spotify_token.json"

    @property
    def discord_state_file(self) -> Path:
        return self.config_home / "discord_state.json"

    @property
    def discord_token_file(self) -> Path:
        return self.config_home / "discord_token.json"

    @property
    def discord_bot_token_file(self) -> Path:
        return self.config_home / "discord_bot_token.json"

    @property
    def custom_api_key_file(self) -> Path:
        return self.config_home / "custom_api_key.json"

    @property
    def launcher_cmd(self) -> Path:
        return self.wake_dir / "start-jarvis-wake.cmd"

    @property
    def icon_file(self) -> Path:
        return self.app_dir / "assets" / "jarvis.ico"

    @property
    def wake_log(self) -> Path:
        return self.wake_dir / "jarvis-wake.log"

    @property
    def worker_log(self) -> Path:
        return self.wake_dir / "jarvis-worker.log"


def resolve_paths(
    root: str | Path | None = None,
    config_home: str | Path | None = None,
    *,
    appdata: str | Path | None = None,
) -> AppPaths:
    """Resolve install/config/Startup paths for a normal or custom install."""
    resolved_root = (
        Path(root).expanduser().resolve()
        if root
        else Path(__file__).resolve().parent.parent
    )
    resolved_config = (
        Path(config_home).expanduser().resolve()
        if config_home
        else default_config_home(resolved_root)
    )
    appdata_dir = (
        Path(appdata)
        if appdata
        else Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    )
    programs = appdata_dir / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    return AppPaths(
        root=resolved_root,
        app_dir=resolved_root / "app",
        wake_dir=resolved_root / "wake",
        config_home=resolved_config,
        startup_shortcut=programs / "Startup" / "Jarvis.lnk",
        start_menu_dir=programs / "Jarvis Pilot",
    )


# ---------------------------------------------------------------------------
# settings model
# ---------------------------------------------------------------------------


@dataclass
class Settings:
    input_device: str = ""  # "" = Automatic
    wake_threshold: float = DEFAULT_WAKE_THRESHOLD
    mic_gain: float = DEFAULT_MIC_GAIN
    light_model: str = DEFAULT_LIGHT_MODEL
    big_model: str = DEFAULT_BIG_MODEL
    vision_model: str = ""  # "" = Auto (Jarvis chooses)
    voice_id: str = DEFAULT_VOICE_ID
    voice_speed: float = DEFAULT_VOICE_SPEED
    cloud_tiers: bool = False
    local_only: bool = False
    goodnight_dryrun: bool = False
    worker_idle_minutes: int = DEFAULT_IDLE_MINUTES
    start_with_windows: bool = False
    # Wake word (openWakeWord model + phrase) and assistant identity
    wake_model: str = DEFAULT_WAKE_MODEL
    wake_phrase: str = DEFAULT_WAKE_PHRASE
    wake_model_path: str = ""
    assistant_name: str = DEFAULT_ASSISTANT_NAME
    personality: str = DEFAULT_PERSONALITY
    custom_instructions: str = ""
    # Access switches (defaults preserve the full stock capability set)
    access_shell: bool = True
    access_files: bool = True
    access_apps: bool = True
    access_screen: bool = True
    access_web: bool = True
    access_power: bool = True
    access_integrations: bool = True
    # Integrations (stored in integrations.json; OAuth tokens live separately)
    spotify_enabled: bool = False
    spotify_client_id: str = ""
    spotify_redirect_uri: str = DEFAULT_SPOTIFY_REDIRECT_URI
    discord_enabled: bool = True
    ide_enabled: bool = True
    default_ide: str = DEFAULT_IDE
    custom_ide_name: str = ""
    custom_ide_path: str = ""
    projects_dir: str = ""
    # Discord hotkeys (env overrides; defaults match Discord's own keybinds)
    discord_mute_hotkey: str = DEFAULT_DISCORD_MUTE_HOTKEY
    discord_deafen_hotkey: str = DEFAULT_DISCORD_DEAFEN_HOTKEY
    # Full Discord control: RPC bridge + bot REST (non-secret fields only;
    # OAuth and bot tokens live in separate private files)
    discord_rpc_enabled: bool = False
    discord_client_id: str = ""
    discord_bot_enabled: bool = False
    discord_default_guild: str = ""
    # User-supplied OpenAI-compatible API/model (non-secret fields live in
    # integrations.json; the API key lives in a write-only private file)
    custom_api_enabled: bool = False
    custom_api_base_url: str = ""
    custom_api_model: str = ""


def _valid_http_loopback_uri(uri: str) -> bool:
    try:
        parsed = urlparse(uri)
    except Exception:
        return False
    if parsed.scheme != "http":
        return False
    if (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost"}:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port is None or not (1 <= port <= 65535):
        return False
    return parsed.path.startswith("/") and not parsed.fragment


def _path_problem(label: str, value: str, *, require_absolute: bool = True) -> str | None:
    text = str(value or "").strip()
    if not text:
        return f"{label} is required."
    if len(text) > 260 or any(ord(ch) < 32 for ch in text):
        return f"{label} is not a valid path."
    if require_absolute:
        try:
            if not Path(text).expanduser().is_absolute():
                return f"{label} must be a full path (for example C:\\Projects)."
        except Exception:
            return f"{label} is not a valid path."
    return None


def spotify_field_errors(client_id: str, redirect_uri: str) -> list[str]:
    """Validate only the Spotify fields (used by the Connect flow)."""
    errors: list[str] = []
    redirect = str(redirect_uri or "").strip()
    if not _valid_http_loopback_uri(redirect):
        errors.append(
            "Spotify redirect URI must be a local HTTP address such as "
            f"{DEFAULT_SPOTIFY_REDIRECT_URI}."
        )
    cid = str(client_id or "").strip()
    if not cid:
        errors.append("Enter your Spotify Client ID before connecting.")
    elif not _CLIENT_ID_RE.match(cid):
        errors.append("Spotify Client ID should be the 32-character ID from your Spotify app.")
    return errors


_HOTKEY_MODIFIERS = ("ctrl", "alt", "shift", "win")
_HOTKEY_MODIFIER_ALIASES = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "alt",
    "shift": "shift",
    "win": "win",
    "windows": "win",
}


def normalize_hotkey(value: str) -> str:
    """Normalise a hotkey like ``Ctrl + Shift + M`` to ``ctrl+shift+m``.

    Returns an empty string unless the spec has at least one modifier
    (ctrl, alt, shift, win) followed by one letter or digit key.
    """
    parts = [part.strip().lower() for part in str(value or "").split("+") if part.strip()]
    if len(parts) < 2:
        return ""
    key = parts[-1]
    if not re.fullmatch(r"[a-z0-9]", key):
        return ""
    mods: list[str] = []
    for part in parts[:-1]:
        name = _HOTKEY_MODIFIER_ALIASES.get(part)
        if not name:
            return ""
        if name not in mods:
            mods.append(name)
    mods.sort(key=_HOTKEY_MODIFIERS.index)
    return "+".join([*mods, key])


def hotkey_error(label: str, value: str) -> str | None:
    """Human-readable problem with a Discord hotkey, or None."""
    if not str(value or "").strip():
        return f"{label} is required."
    if not normalize_hotkey(value):
        return (
            f"{label} must be modifiers plus one letter or number, "
            "for example Ctrl+Shift+M."
        )
    return None


def custom_api_url_error(value: Any) -> str | None:
    """Validate a user-supplied OpenAI-compatible API base URL."""
    text = str(value or "").strip()
    if not text:
        return "Enter the custom API base URL."
    if len(text) > 400 or any(ch.isspace() or ord(ch) < 32 for ch in text):
        return "Custom API base URL must be a single web address of 400 characters or fewer."
    try:
        parsed = urlparse(text)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return "Custom API base URL is not valid."
    if parsed.scheme not in {"http", "https"} or not host:
        return "Custom API base URL must start with https:// (or http:// for localhost)."
    if parsed.username is not None or parsed.password is not None:
        return "Custom API base URL must not include a username or password."
    if parsed.query or parsed.fragment:
        return "Custom API base URL must not include a query string or #fragment."
    if parsed.scheme == "http" and host not in {"127.0.0.1", "localhost", "::1"}:
        return "Custom API base URL must use https:// (http:// is allowed only for localhost)."
    if port is not None and not (1 <= port <= 65535):
        return "Custom API base URL has an invalid port."
    return None


def custom_api_model_error(value: Any) -> str | None:
    """Validate a user-supplied model ID/name for a custom API."""
    text = str(value or "").strip()
    if not text:
        return "Enter the custom API model name."
    if not _CUSTOM_MODEL_RE.match(text):
        return (
            "Custom API model name must be 1-120 characters and start with a letter "
            "or digit; use letters, digits, or . _ : / @ + -"
        )
    return None


def custom_api_key_validation_error(key: Any) -> str | None:
    """Validate a typed custom API key (blank means keep the saved key)."""
    text = str(key or "").strip()
    if not text:
        return None
    if len(text) > 1024 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return "Custom API key must be a single line of 1024 characters or fewer."
    return None


def validate_settings(settings: Settings) -> list[str]:
    """Human-readable problems with ``settings`` (empty list = valid)."""
    errors: list[str] = []
    if not WAKE_THRESHOLD_RANGE[0] <= settings.wake_threshold <= WAKE_THRESHOLD_RANGE[1]:
        errors.append(
            f"Wake sensitivity must be between {WAKE_THRESHOLD_RANGE[0]:.2f} "
            f"and {WAKE_THRESHOLD_RANGE[1]:.2f}."
        )
    if not MIC_GAIN_RANGE[0] <= settings.mic_gain <= MIC_GAIN_RANGE[1]:
        errors.append(
            f"Microphone gain must be between {MIC_GAIN_RANGE[0]:.1f}× and "
            f"{MIC_GAIN_RANGE[1]:.1f}×."
        )
    if not VOICE_SPEED_RANGE[0] <= settings.voice_speed <= VOICE_SPEED_RANGE[1]:
        errors.append(
            f"Voice speed must be between {VOICE_SPEED_RANGE[0]:.2f}× and "
            f"{VOICE_SPEED_RANGE[1]:.2f}×."
        )
    if not (
        isinstance(settings.worker_idle_minutes, int)
        and IDLE_MINUTES_RANGE[0] <= settings.worker_idle_minutes <= IDLE_MINUTES_RANGE[1]
    ):
        errors.append(
            f"Worker idle timeout must be between {IDLE_MINUTES_RANGE[0]} and "
            f"{IDLE_MINUTES_RANGE[1]} minutes."
        )
    for label, value in (
        ("Everyday model", settings.light_model),
        ("Reasoning model", settings.big_model),
    ):
        text = str(value or "").strip()
        if not _MODEL_RE.match(text):
            errors.append(f"{label} name is empty or has unsupported characters.")
    vision = str(settings.vision_model or "").strip()
    if vision and not _MODEL_RE.match(vision):
        errors.append("Screen vision model name has unsupported characters.")
    if not _VOICE_RE.match(str(settings.voice_id or "").strip()):
        errors.append("Voice ID is empty or has unsupported characters.")
    device = str(settings.input_device or "")
    if len(device) > 200 or any(ord(ch) < 32 for ch in device):
        errors.append("Microphone device name is invalid.")

    # Wake word
    wake_model = str(settings.wake_model or "").strip()
    if wake_model not in WAKE_MODEL_IDS and wake_model != CUSTOM_WAKE_MODEL:
        errors.append("Wake word model is not recognised.")
    if wake_model == CUSTOM_WAKE_MODEL:
        model_path = str(settings.wake_model_path or "").strip()
        problem = _path_problem("Custom wake-word model file", model_path)
        if problem:
            errors.append(problem)
        elif not model_path.lower().endswith((".onnx", ".tflite")):
            errors.append("Custom wake-word model must be an openWakeWord .onnx or .tflite file.")
        phrase = re.sub(r"\s+", " ", str(settings.wake_phrase or "")).strip()
        if not phrase or len(phrase) > 48 or any(ord(ch) < 32 for ch in phrase):
            errors.append("Wake phrase must be between 1 and 48 characters.")
        elif not any(ch.isalnum() for ch in phrase):
            errors.append("Wake phrase must contain at least one letter or number.")
    elif wake_model in WAKE_MODEL_IDS:
        # Keep the stored phrase canonical for built-ins; no error to report.
        pass

    # Assistant identity and personality
    name_problem = persona_mod.name_error(settings.assistant_name)
    if name_problem:
        errors.append(name_problem)
    if settings.personality not in persona_mod.PERSONALITY_IDS:
        errors.append("Personality preset is not recognised.")
    instructions_problem = persona_mod.instructions_error(settings.custom_instructions)
    if instructions_problem:
        errors.append(instructions_problem)
    elif (
        settings.personality == "custom"
        and not persona_mod.clean_instructions(settings.custom_instructions)
    ):
        errors.append(
            "Enter custom instructions when the personality is set to Custom only."
        )

    # Integrations
    redirect = str(settings.spotify_redirect_uri or "").strip()
    if not _valid_http_loopback_uri(redirect):
        errors.append(
            "Spotify redirect URI must be a local HTTP address such as "
            f"{DEFAULT_SPOTIFY_REDIRECT_URI}."
        )
    client_id = str(settings.spotify_client_id or "").strip()
    if client_id and not _CLIENT_ID_RE.match(client_id):
        errors.append("Spotify Client ID should be the 32-character ID from your Spotify app.")
    if settings.spotify_enabled and not client_id:
        errors.append("Enter a Spotify Client ID before enabling Spotify commands.")
    discord_client = str(settings.discord_client_id or "").strip()
    if discord_client and not _DISCORD_CLIENT_ID_RE.match(discord_client):
        errors.append(
            "Discord Client ID should be the numeric Application ID from the "
            "Discord Developer Portal."
        )
    if settings.discord_rpc_enabled and not discord_client:
        errors.append(
            "Enter a Discord Client ID before enabling full Discord RPC control."
        )
    default_guild = str(settings.discord_default_guild or "").strip()
    if len(default_guild) > 100 or any(ord(ch) < 32 for ch in default_guild):
        errors.append("Default Discord server must be 100 characters or fewer.")
    for label, value in (
        ("Discord mute hotkey", settings.discord_mute_hotkey),
        ("Discord deafen hotkey", settings.discord_deafen_hotkey),
    ):
        problem = hotkey_error(label, value)
        if problem:
            errors.append(problem)
    if settings.default_ide not in IDE_IDS:
        errors.append("Default coding IDE is not recognised.")
    custom_name = str(settings.custom_ide_name or "").strip()
    if len(custom_name) > 40 or any(ord(ch) < 32 for ch in custom_name):
        errors.append("Custom IDE name must be 40 characters or fewer.")
    custom_path = str(settings.custom_ide_path or "").strip()
    if custom_path:
        problem = _path_problem("Custom IDE executable", custom_path)
        if problem:
            errors.append(problem)
    if settings.ide_enabled and settings.default_ide == "custom" and not custom_path:
        errors.append("Enter the custom IDE executable path or choose another default IDE.")
    projects = str(settings.projects_dir or "").strip()
    if projects:
        problem = _path_problem("Projects folder", projects)
        if problem:
            errors.append(problem)
    custom_url = str(settings.custom_api_base_url or "").strip()
    custom_model = str(settings.custom_api_model or "").strip()
    if custom_url:
        url_problem = custom_api_url_error(custom_url)
        if url_problem:
            errors.append(url_problem)
    elif settings.custom_api_enabled:
        errors.append("Enter the custom API base URL before enabling your custom API and model.")
    if custom_model:
        model_problem = custom_api_model_error(custom_model)
        if model_problem:
            errors.append(model_problem)
    elif settings.custom_api_enabled:
        errors.append("Enter the custom API model name before enabling your custom API and model.")
    return errors


# ---------------------------------------------------------------------------
# TOML helpers (read-only tomllib; targeted text edits that preserve comments)
# ---------------------------------------------------------------------------

_HEADER_RE = re.compile(r"^\s*(\[\[?)([^\[\]]+)(\]\]?)\s*(?:#.*)?$")
_KEY_RE = re.compile(r"^(\s*)([A-Za-z0-9_-]+)(\s*)=\s*(.*)$")


def toml_string(value: str) -> str:
    """Quote a value as a TOML basic string."""
    escaped = (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def toml_float(value: float) -> str:
    """Format a float for TOML, keeping at least one decimal (1.0, 1.05)."""
    text = f"{float(value):.2f}"
    if text.endswith("0"):
        text = text[:-1]
    return text


def _line_ending(line: str) -> str:
    if line.endswith("\r\n"):
        return "\r\n"
    if line.endswith("\n"):
        return "\n"
    if line.endswith("\r"):
        return "\r"
    return ""


def _section_headers(lines: list[str]) -> list[tuple[int, str]]:
    headers: list[tuple[int, str]] = []
    for index, line in enumerate(lines):
        match = _HEADER_RE.match(line.rstrip("\r\n"))
        if match and len(match.group(1)) == len(match.group(3)):
            name = match.group(2).strip()
            # Mark [[array-of-tables]] headers distinctly so they still act
            # as section boundaries without being edited as plain tables.
            if len(match.group(1)) == 2:
                name = f"[{name}]"
            headers.append((index, name))
    return headers


def update_toml_text(text: str, updates: dict[str, dict[str, str]]) -> str:
    """Patch keys inside named TOML sections, leaving everything else intact.

    ``updates`` maps ``section -> key -> already-formatted TOML value``.
    Existing keys are replaced in place (leading indent and line ending kept);
    missing keys are appended to the end of their section; missing sections are
    appended to the file.  Comments, other keys, other sections, CRLF/LF line
    endings, and multi-line values are preserved verbatim.
    """
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)

    for section, key_updates in updates.items():
        pending = dict(key_updates)
        headers = _section_headers(lines)
        span: tuple[int, int] | None = None
        for position, (index, name) in enumerate(headers):
            if name == section:
                end = headers[position + 1][0] if position + 1 < len(headers) else len(lines)
                span = (index, end)
                break

        if span is None:
            if lines and not lines[-1].endswith(("\n", "\r")):
                lines[-1] += newline
            if lines and lines[-1].strip():
                lines.append(newline)
            lines.append(f"[{section}]{newline}")
            for key, formatted in pending.items():
                lines.append(f"{key} = {formatted}{newline}")
            continue

        start, end = span
        for index in range(start + 1, end):
            raw = lines[index]
            match = _KEY_RE.match(raw.rstrip("\r\n"))
            if not match:
                continue
            key = match.group(2)
            if key in pending:
                ending = _line_ending(raw) or newline
                lines[index] = f"{match.group(1)}{key} = {pending.pop(key)}{ending}"

        if pending:
            insert_at = end
            while insert_at > start + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
            if insert_at > 0 and not lines[insert_at - 1].endswith(("\n", "\r")):
                lines[insert_at - 1] += newline
            additions = [
                f"{key} = {formatted}{newline}" for key, formatted in pending.items()
            ]
            lines[insert_at:insert_at] = additions

    return "".join(lines)


def read_text_raw(path: Path) -> str | None:
    try:
        with open(path, "r", encoding="utf-8", newline="") as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def read_toml(path: Path) -> dict[str, Any]:
    try:
        import tomllib

        with open(path, "rb") as handle:
            payload = tomllib.load(handle)
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _atomic_write_text(path: Path, text: str, *, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        if private:
            try:
                os.chmod(temp_path, 0o600)
            except OSError:
                pass
            if os.name == "nt":
                user = os.environ.get("USERNAME", "").strip()
                if user:
                    try:
                        subprocess.run(
                            [
                                "icacls",
                                str(temp_path),
                                "/inheritance:r",
                                "/grant:r",
                                f"{user}:F",
                            ],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=10,
                            creationflags=CREATE_NO_WINDOW,
                            check=False,
                        )
                    except Exception:
                        pass
        os.replace(temp_path, path)
    except Exception:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _prune_backups(target: Path, keep: int = _BACKUP_KEEP) -> None:
    prefix = f"{target.name}.bak-"
    try:
        backups = [
            entry
            for entry in target.parent.iterdir()
            if entry.is_file() and entry.name.startswith(prefix)
        ]
    except OSError:
        return
    if len(backups) <= keep:
        return

    def sort_key(entry: Path) -> tuple[str, int]:
        suffix = entry.name[len(prefix):]
        match = re.fullmatch(r"(\d{8}-\d{6})(?:-(\d+))?", suffix)
        if match:
            return match.group(1), int(match.group(2) or 0)
        return suffix, -1

    backups.sort(key=sort_key)
    for old in backups[:-keep]:
        try:
            old.unlink(missing_ok=True)
        except OSError:
            pass


def backup_config(config_file: Path, *, timestamp: str | None = None) -> Path | None:
    """Copy ``config_file`` to ``config.toml.bak-<stamp>``; None if missing."""
    with _WRITE_LOCK:
        if not config_file.is_file():
            return None
        stamp = timestamp or time.strftime("%Y%m%d-%H%M%S")
        backup = config_file.with_name(f"{config_file.name}.bak-{stamp}")
        counter = 1
        while backup.exists():
            backup = config_file.with_name(f"{config_file.name}.bak-{stamp}-{counter}")
            counter += 1
        shutil.copy2(config_file, backup)
        _prune_backups(config_file)
        return backup


def write_config_text(
    config_file: Path, text: str, *, timestamp: str | None = None
) -> Path | None:
    """Write ``config.toml`` atomically; returns the backup path (if any).

    Returns ``None`` when the file already had identical contents.  The
    content is verified to parse as TOML before anything is written.
    """
    with _WRITE_LOCK:
        current = read_text_raw(config_file)
        if current == text:
            return None
        try:
            import tomllib

            tomllib.loads(text)
        except Exception as exc:
            raise ValueError(f"Refusing to write invalid config.toml: {exc}") from exc
        config_file.parent.mkdir(parents=True, exist_ok=True)
        backup = backup_config(config_file, timestamp=timestamp)
        _atomic_write_text(config_file, text)
        return backup


# ---------------------------------------------------------------------------
# router state
# ---------------------------------------------------------------------------


def read_router_state(path: Path) -> dict[str, bool]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return {
                "local_only": bool(payload.get("local_only", False)),
                "force_big": bool(payload.get("force_big", False)),
            }
    except Exception:
        pass
    return {"local_only": False, "force_big": False}


def write_router_state(path: Path, *, local_only: bool, force_big: bool) -> None:
    payload = {
        "local_only": bool(local_only),
        "force_big": bool(force_big),
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    with _WRITE_LOCK:
        _atomic_write_text(path, json.dumps(payload, indent=2) + "\n")


# ---------------------------------------------------------------------------
# integrations.json and local OAuth token files
# ---------------------------------------------------------------------------


def _load_json_dict(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def read_integrations(paths: AppPaths) -> dict[str, Any]:
    """Read integration settings, applying defaults for missing/invalid keys."""
    payload = _load_json_dict(paths.integrations_file)
    result: dict[str, Any] = {}
    result["spotify_enabled"] = parse_bool_flag(payload.get("spotify_enabled"))
    result["spotify_client_id"] = str(payload.get("spotify_client_id") or "").strip()
    redirect = str(payload.get("spotify_redirect_uri") or "").strip()
    result["spotify_redirect_uri"] = redirect or DEFAULT_SPOTIFY_REDIRECT_URI
    if "discord_enabled" in payload:
        result["discord_enabled"] = parse_bool_flag(payload.get("discord_enabled"))
    else:
        result["discord_enabled"] = True
    if "discord_rpc_enabled" in payload:
        result["discord_rpc_enabled"] = parse_bool_flag(
            payload.get("discord_rpc_enabled")
        )
    else:
        result["discord_rpc_enabled"] = False
    result["discord_client_id"] = str(payload.get("discord_client_id") or "").strip()
    if "discord_bot_enabled" in payload:
        result["discord_bot_enabled"] = parse_bool_flag(
            payload.get("discord_bot_enabled")
        )
    else:
        result["discord_bot_enabled"] = False
    result["discord_default_guild"] = str(
        payload.get("discord_default_guild") or ""
    ).strip()
    if "ide_enabled" in payload:
        result["ide_enabled"] = parse_bool_flag(payload.get("ide_enabled"))
    else:
        result["ide_enabled"] = True
    ide = str(payload.get("default_ide") or "").strip()
    result["default_ide"] = ide if ide in IDE_IDS else DEFAULT_IDE
    result["custom_ide_name"] = str(payload.get("custom_ide_name") or "").strip()
    result["custom_ide_path"] = str(payload.get("custom_ide_path") or "").strip()
    result["projects_dir"] = str(payload.get("projects_dir") or "").strip()
    result["custom_api_enabled"] = parse_bool_flag(payload.get("custom_api_enabled"))
    result["custom_api_base_url"] = str(payload.get("custom_api_base_url") or "").strip()
    result["custom_api_model"] = str(payload.get("custom_api_model") or "").strip()
    return result


def _private_write_text(path: Path, text: str) -> None:
    with _WRITE_LOCK:
        _atomic_write_text(path, text, private=True)


def write_integrations(
    paths: AppPaths, values: dict[str, Any], *, timestamp: str | None = None
) -> Path | None:
    """Atomically write integrations.json; returns the backup path if one was made."""
    with _WRITE_LOCK:
        payload = read_integrations(paths)
        for name in INTEGRATION_FIELDS:
            if name in values:
                payload[name] = values[name]
        target = paths.integrations_file
        backup: Path | None = None
        if target.is_file():
            stamp = timestamp or time.strftime("%Y%m%d-%H%M%S")
            backup = target.with_name(f"{target.name}.bak-{stamp}")
            counter = 1
            while backup.exists():
                backup = target.with_name(f"{target.name}.bak-{stamp}-{counter}")
                counter += 1
            shutil.copy2(target, backup)
            _prune_backups(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(target, json.dumps(payload, indent=2) + "\n")
        return backup


def read_spotify_tokens(paths: AppPaths) -> dict[str, Any] | None:
    tokens = _load_json_dict(paths.spotify_token_file)
    return tokens or None


def write_spotify_tokens(paths: AppPaths, tokens: dict[str, Any]) -> None:
    _private_write_text(
        paths.spotify_token_file, json.dumps(tokens, indent=2) + "\n"
    )


def clear_spotify_tokens(paths: AppPaths) -> None:
    try:
        paths.spotify_token_file.unlink()
    except FileNotFoundError:
        pass


def spotify_connected(paths: AppPaths) -> bool:
    tokens = read_spotify_tokens(paths) or {}
    return bool(
        str(tokens.get("refresh_token") or "").strip()
        or str(tokens.get("access_token") or "").strip()
    )


def store_spotify_connection(
    paths: AppPaths,
    *,
    client_id: str,
    redirect_uri: str,
    token_payload: dict[str, Any],
    timestamp: str | None = None,
) -> Path | None:
    """Save Spotify OAuth tokens and the matching non-secret integration fields."""
    write_spotify_tokens(paths, token_payload)
    return write_integrations(
        paths,
        {
            "spotify_client_id": str(client_id).strip(),
            "spotify_redirect_uri": str(redirect_uri).strip(),
        },
        timestamp=timestamp,
    )


def disconnect_spotify(paths: AppPaths) -> None:
    clear_spotify_tokens(paths)


def read_discord_tokens(paths: AppPaths) -> dict[str, Any] | None:
    tokens = _load_json_dict(paths.discord_token_file)
    return tokens or None


def write_discord_tokens(paths: AppPaths, tokens: dict[str, Any]) -> None:
    _private_write_text(
        paths.discord_token_file, json.dumps(tokens, indent=2) + "\n"
    )


def clear_discord_tokens(paths: AppPaths) -> None:
    try:
        paths.discord_token_file.unlink()
    except FileNotFoundError:
        pass


def discord_connected(paths: AppPaths) -> bool:
    tokens = read_discord_tokens(paths) or {}
    return bool(
        str(tokens.get("refresh_token") or "").strip()
        or str(tokens.get("access_token") or "").strip()
    )


def store_discord_connection(
    paths: AppPaths,
    *,
    client_id: str,
    token_payload: dict[str, Any],
    timestamp: str | None = None,
) -> Path | None:
    """Save Discord RPC OAuth tokens and the matching non-secret integration fields."""
    write_discord_tokens(paths, token_payload)
    return write_integrations(
        paths,
        {
            "discord_rpc_enabled": True,
            "discord_client_id": str(client_id).strip(),
        },
        timestamp=timestamp,
    )


def disconnect_discord(paths: AppPaths) -> None:
    clear_discord_tokens(paths)


def discord_bot_token_present(paths: AppPaths) -> bool:
    payload = _load_json_dict(paths.discord_bot_token_file)
    token = str(payload.get("token") or "").strip()
    if not token:
        return False
    try:
        import discord_bot

        return discord_bot.bot_token_error(token) is None
    except Exception:
        return True


def write_discord_bot_token(paths: AppPaths, token: str) -> None:
    text = str(token or "").strip()
    if not text:
        raise ValueError("Enter a Discord bot token first.")
    _private_write_text(
        paths.discord_bot_token_file, json.dumps({"token": text}, indent=2) + "\n"
    )


def clear_discord_bot_token(paths: AppPaths) -> None:
    try:
        paths.discord_bot_token_file.unlink()
    except FileNotFoundError:
        pass


def bot_token_validation_error(
    token: str | None, paths: AppPaths, *, required: bool = True
) -> str | None:
    """Validate a typed bot token or require an already stored one."""
    text = str(token or "").strip()
    if text:
        try:
            import discord_bot

            return discord_bot.bot_token_error(text)
        except Exception:
            return None
    if required and not discord_bot_token_present(paths):
        return "Enter a Discord bot token before enabling Discord bot actions."
    return None


# ---------------------------------------------------------------------------
# load / save
# ---------------------------------------------------------------------------


def load_settings(paths: AppPaths, env: EnvStore | None = None) -> Settings:
    """Read the effective settings from the env store, config, and state files."""
    env = env or RegistryEnvStore(notify=False)
    config = read_toml(paths.config_file)
    intelligence = config.get("intelligence")
    intelligence = intelligence if isinstance(intelligence, dict) else {}
    speech = config.get("speech")
    speech = speech if isinstance(speech, dict) else {}

    light = (env.get(ENV_LIGHT_MODEL) or "").strip() or DEFAULT_LIGHT_MODEL
    config_big = str(intelligence.get("default_model") or "").strip()
    big = (env.get(ENV_BIG_MODEL) or "").strip() or config_big or DEFAULT_BIG_MODEL
    vision = (env.get(ENV_VISION_MODEL) or "").strip()
    input_device = (env.get(ENV_INPUT_DEVICE) or "").strip()

    threshold = round(
        clamp(
            parse_float(env.get(ENV_WAKE_THRESHOLD), DEFAULT_WAKE_THRESHOLD),
            *WAKE_THRESHOLD_RANGE,
        ),
        2,
    )
    gain = round(
        clamp(
            parse_float(env.get(ENV_MIC_GAIN), DEFAULT_MIC_GAIN),
            *MIC_GAIN_RANGE,
        ),
        1,
    )
    idle_seconds = parse_float(
        env.get(ENV_WORKER_IDLE_SECONDS), DEFAULT_IDLE_MINUTES * 60.0
    )
    idle_minutes = int(
        clamp(round(idle_seconds / 60.0), *IDLE_MINUTES_RANGE)
    )

    voice_id = str(speech.get("voice_id") or "").strip() or DEFAULT_VOICE_ID
    voice_speed = round(
        clamp(
            parse_float(speech.get("voice_speed"), DEFAULT_VOICE_SPEED),
            *VOICE_SPEED_RANGE,
        ),
        2,
    )
    wake_model = (env.get(ENV_WAKE_MODEL) or "").strip() or DEFAULT_WAKE_MODEL
    wake_model_path = (env.get(ENV_WAKE_MODEL_PATH) or "").strip()
    if wake_model not in WAKE_MODEL_IDS and wake_model != CUSTOM_WAKE_MODEL:
        wake_model = DEFAULT_WAKE_MODEL
    if wake_model == CUSTOM_WAKE_MODEL and not wake_model_path:
        wake_model = DEFAULT_WAKE_MODEL
    wake_phrase = wake_phrase_for_model(
        wake_model, wake_model_path, env.get(ENV_WAKE_PHRASE) or ""
    )
    assistant_name = (
        persona_mod.clean_name(env.get(ENV_ASSISTANT_NAME)) or DEFAULT_ASSISTANT_NAME
    )
    if persona_mod.name_error(assistant_name):
        assistant_name = DEFAULT_ASSISTANT_NAME
    personality = (env.get(ENV_PERSONALITY) or "").strip()
    if personality not in persona_mod.PERSONALITY_IDS:
        personality = DEFAULT_PERSONALITY
    custom_instructions = persona_mod.clean_instructions(
        env.get(ENV_CUSTOM_INSTRUCTIONS)
    )
    if persona_mod.instructions_error(custom_instructions):
        custom_instructions = ""
    integrations = read_integrations(paths)
    state = read_router_state(paths.router_state_file)
    discord_mute_hotkey = (
        normalize_hotkey(env.get(ENV_DISCORD_MUTE_HOTKEY) or "")
        or DEFAULT_DISCORD_MUTE_HOTKEY
    )
    discord_deafen_hotkey = (
        normalize_hotkey(env.get(ENV_DISCORD_DEAFEN_HOTKEY) or "")
        or DEFAULT_DISCORD_DEAFEN_HOTKEY
    )
    return Settings(
        input_device=input_device,
        wake_threshold=threshold,
        mic_gain=gain,
        light_model=light,
        big_model=big,
        vision_model=vision,
        voice_id=voice_id,
        voice_speed=voice_speed,
        cloud_tiers=parse_bool_flag(env.get(ENV_CLOUD_TIERS)),
        local_only=state["local_only"],
        goodnight_dryrun=parse_bool_flag(env.get(ENV_GOODNIGHT_DRYRUN)),
        worker_idle_minutes=idle_minutes,
        start_with_windows=paths.startup_shortcut.is_file(),
        wake_model=wake_model,
        wake_phrase=wake_phrase,
        wake_model_path=wake_model_path if wake_model == CUSTOM_WAKE_MODEL else "",
        assistant_name=assistant_name,
        personality=personality,
        custom_instructions=custom_instructions,
        access_shell=_parse_access(env.get(ENV_ACCESS_SHELL)),
        access_files=_parse_access(env.get(ENV_ACCESS_FILES)),
        access_apps=_parse_access(env.get(ENV_ACCESS_APPS)),
        access_screen=_parse_access(env.get(ENV_ACCESS_SCREEN)),
        access_web=_parse_access(env.get(ENV_ACCESS_WEB)),
        access_power=_parse_access(env.get(ENV_ACCESS_POWER)),
        access_integrations=_parse_access(env.get(ENV_ACCESS_INTEGRATIONS)),
        spotify_enabled=bool(integrations["spotify_enabled"]),
        spotify_client_id=str(integrations["spotify_client_id"]),
        spotify_redirect_uri=str(integrations["spotify_redirect_uri"]),
        discord_enabled=bool(integrations["discord_enabled"]),
        discord_rpc_enabled=bool(integrations["discord_rpc_enabled"]),
        discord_client_id=str(integrations["discord_client_id"]),
        discord_bot_enabled=bool(integrations["discord_bot_enabled"]),
        discord_default_guild=str(integrations["discord_default_guild"]),
        ide_enabled=bool(integrations["ide_enabled"]),
        default_ide=str(integrations["default_ide"]),
        custom_ide_name=str(integrations["custom_ide_name"]),
        custom_ide_path=str(integrations["custom_ide_path"]),
        projects_dir=str(integrations["projects_dir"]),
        custom_api_enabled=bool(integrations["custom_api_enabled"]),
        custom_api_base_url=str(integrations["custom_api_base_url"]),
        custom_api_model=str(integrations["custom_api_model"]),
        discord_mute_hotkey=discord_mute_hotkey,
        discord_deafen_hotkey=discord_deafen_hotkey,
    )


@dataclass
class SaveResult:
    env_changes: dict[str, str | None] = field(default_factory=dict)
    config_changed: bool = False
    config_backup: Path | None = None
    router_state_changed: bool = False
    startup_shortcut_changed: bool = False
    integrations_changed: bool = False
    integrations_backup: Path | None = None


def _env_target(field_name: str, desired: Settings) -> str | None:
    """Value to store for an env-backed field; ``None`` means "remove override"."""
    if field_name == "input_device":
        return desired.input_device.strip() or None
    if field_name == "wake_threshold":
        value = round(desired.wake_threshold, 2)
        return (
            None
            if abs(value - DEFAULT_WAKE_THRESHOLD) < 1e-9
            else f"{value:.2f}"
        )
    if field_name == "mic_gain":
        value = round(desired.mic_gain, 1)
        return None if abs(value - DEFAULT_MIC_GAIN) < 1e-9 else f"{value:.1f}"
    if field_name == "wake_model":
        value = desired.wake_model.strip() or DEFAULT_WAKE_MODEL
        return (
            None
            if value == DEFAULT_WAKE_MODEL
            else value
        )
    if field_name == "wake_phrase":
        if desired.wake_model.strip() != CUSTOM_WAKE_MODEL:
            return None
        cleaned = re.sub(r"\s+", " ", desired.wake_phrase).strip()
        return cleaned or None
    if field_name == "wake_model_path":
        if desired.wake_model.strip() != CUSTOM_WAKE_MODEL:
            return None
        return desired.wake_model_path.strip() or None
    if field_name == "light_model":
        value = desired.light_model.strip()
        return None if value == DEFAULT_LIGHT_MODEL else value
    if field_name == "vision_model":
        return desired.vision_model.strip() or None
    if field_name == "assistant_name":
        value = persona_mod.clean_name(desired.assistant_name)
        return None if value == DEFAULT_ASSISTANT_NAME else value
    if field_name == "personality":
        value = desired.personality.strip()
        return None if value == DEFAULT_PERSONALITY else value
    if field_name == "custom_instructions":
        value = persona_mod.clean_instructions(desired.custom_instructions)
        return value or None
    if field_name == "cloud_tiers":
        return "1" if desired.cloud_tiers else None
    if field_name == "goodnight_dryrun":
        return "1" if desired.goodnight_dryrun else None
    if field_name == "worker_idle_minutes":
        minutes = int(desired.worker_idle_minutes)
        return None if minutes == DEFAULT_IDLE_MINUTES else str(minutes * 60)
    if field_name.startswith("access_"):
        return None if bool(getattr(desired, field_name)) else "0"
    if field_name == "discord_mute_hotkey":
        value = normalize_hotkey(desired.discord_mute_hotkey) or DEFAULT_DISCORD_MUTE_HOTKEY
        return None if value == DEFAULT_DISCORD_MUTE_HOTKEY else value
    if field_name == "discord_deafen_hotkey":
        value = normalize_hotkey(desired.discord_deafen_hotkey) or DEFAULT_DISCORD_DEAFEN_HOTKEY
        return None if value == DEFAULT_DISCORD_DEAFEN_HOTKEY else value
    raise KeyError(field_name)


class ShortcutOps:
    """Startup-shortcut side effects (injectable for tests)."""

    def create_startup(self, paths: AppPaths) -> None:
        raise NotImplementedError

    def remove_startup(self, paths: AppPaths) -> None:
        raise NotImplementedError


class MemoryShortcutOps(ShortcutOps):
    """Test double: records calls and touches a marker file in place of a .lnk."""

    def __init__(self) -> None:
        self.created: list[Path] = []
        self.removed: list[Path] = []

    def create_startup(self, paths: AppPaths) -> None:
        self.created.append(paths.startup_shortcut)
        paths.startup_shortcut.parent.mkdir(parents=True, exist_ok=True)
        paths.startup_shortcut.write_text("startup shortcut placeholder", encoding="utf-8")

    def remove_startup(self, paths: AppPaths) -> None:
        self.removed.append(paths.startup_shortcut)
        paths.startup_shortcut.unlink(missing_ok=True)


def _run_hidden(
    cmd: list[str],
    *,
    timeout: float = 60.0,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    kwargs: dict[str, Any] = {
        "cwd": str(cwd) if cwd else None,
        "check": False,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    return subprocess.run(cmd, **kwargs)


class WindowsShortcutOps(ShortcutOps):
    """Create/remove the Startup shortcut through the installer's shortcut.ps1."""

    def _script(self, paths: AppPaths) -> Path:
        for candidate in (
            paths.root / "installer" / "shortcut.ps1",
            paths.app_dir.parent / "installer" / "shortcut.ps1",
        ):
            if candidate.is_file():
                return candidate
        raise FileNotFoundError("installer/shortcut.ps1 was not found")

    def create_startup(self, paths: AppPaths) -> None:
        script = self._script(paths)
        paths.startup_shortcut.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-Path",
            str(paths.startup_shortcut),
            "-Target",
            str(paths.launcher_cmd),
            "-WorkingDirectory",
            str(paths.wake_dir),
            "-WindowStyle",
            "7",
            "-Description",
            "Start Jarvis with Windows",
        ]
        icon = paths.icon_file
        if not icon.is_file():
            icon = paths.root / ".venv" / "Scripts" / "pythonw.exe"
        if icon.is_file():
            cmd += ["-IconLocation", str(icon)]
        result = _run_hidden(cmd)
        if result.returncode != 0:
            raise OSError(
                "Could not create the startup shortcut: "
                + (result.stderr or result.stdout or f"exit code {result.returncode}").strip()
            )

    def remove_startup(self, paths: AppPaths) -> None:
        paths.startup_shortcut.unlink(missing_ok=True)


def save_settings(
    current: Settings,
    desired: Settings,
    paths: AppPaths,
    *,
    env: EnvStore | None = None,
    shortcuts: ShortcutOps | None = None,
    timestamp: str | None = None,
) -> SaveResult:
    """Apply only the fields that differ between ``current`` and ``desired``.

    Order: validate -> plan config edit -> startup shortcut -> config
    (with backup) -> router state -> environment variables.  Nothing is
    written when validation fails or the config edit would produce invalid
    TOML.
    """
    env = env or RegistryEnvStore(notify=True)
    errors = validate_settings(desired)
    if errors:
        raise ValueError("; ".join(errors))

    fields = set(Settings.__dataclass_fields__)
    changed = {
        name for name in fields if getattr(current, name) != getattr(desired, name)
    }
    result = SaveResult()

    # Plan the config edit first (pure): fail before any side effect.
    config_path = paths.config_file
    updates: dict[str, dict[str, str]] = {}
    if "big_model" in changed:
        updates.setdefault("intelligence", {})["default_model"] = toml_string(
            desired.big_model.strip()
        )
    if "voice_id" in changed:
        updates.setdefault("speech", {})["voice_id"] = toml_string(
            desired.voice_id.strip()
        )
    if "voice_speed" in changed:
        updates.setdefault("speech", {})["voice_speed"] = toml_float(
            round(desired.voice_speed, 2)
        )
    new_config_text: str | None = None
    if updates:
        existing = read_text_raw(config_path)
        composed = update_toml_text(existing or "", updates)
        if composed != (existing or ""):
            try:
                import tomllib

                tomllib.loads(composed)
            except Exception as exc:
                raise ValueError(
                    f"Refusing to write invalid config.toml: {exc}"
                ) from exc
            new_config_text = composed

    # 1. Startup shortcut (may raise; then nothing else has been written).
    if "start_with_windows" in changed:
        ops = shortcuts or WindowsShortcutOps()
        if desired.start_with_windows:
            ops.create_startup(paths)
        else:
            ops.remove_startup(paths)
        result.startup_shortcut_changed = True

    # 2. config.toml (backup first).
    if new_config_text is not None:
        result.config_backup = write_config_text(
            config_path, new_config_text, timestamp=timestamp
        )
        result.config_changed = True

    # 3. router_state.json (local_only; keep force_big).
    if "local_only" in changed:
        state = read_router_state(paths.router_state_file)
        write_router_state(
            paths.router_state_file,
            local_only=desired.local_only,
            force_big=state["force_big"],
        )
        result.router_state_changed = True

    # 4. Environment variables (batched into one registry notification).
    batch = env.batch() if hasattr(env, "batch") else nullcontext()
    with batch:
        for field_name, env_name in ENV_FIELDS.items():
            if field_name not in changed:
                continue
            value = (
                desired.big_model.strip()
                if field_name == "big_model"
                else _env_target(field_name, desired)
            )
            if value is None:
                env.delete(env_name)
            else:
                env.set(env_name, value)
            result.env_changes[env_name] = value

    # 5. integrations.json (non-secret integration preferences; tokens live
    #    in a separate private file managed by the Spotify Connect flow).
    integration_changes = {
        name: getattr(desired, name)
        for name in INTEGRATION_FIELDS
        if getattr(current, name) != getattr(desired, name)
    }
    if integration_changes:
        result.integrations_backup = write_integrations(
            paths, integration_changes, timestamp=timestamp
        )
        result.integrations_changed = True

    return result


# ---------------------------------------------------------------------------
# service probes (read-only)
# ---------------------------------------------------------------------------


def _loopback_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_get_json(url: str, timeout: float = 1.2) -> tuple[Any | None, str | None]:
    """GET a local JSON endpoint; returns ``(payload, error)``."""
    try:
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": f"JarvisPilotSettings/{APP_VERSION}",
            },
        )
        with _loopback_opener().open(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            body = response.read().decode("utf-8", errors="replace")
        if status != 200:
            return None, f"HTTP {status}"
        return json.loads(body), None
    except Exception as exc:  # noqa: BLE001 - report any network/JSON failure
        return None, str(exc)


def router_base_url(env: EnvStore | None = None) -> str:
    raw = ""
    if env is not None:
        raw = (env.get(ENV_ROUTER_PORT) or "").strip()
    if not raw:
        raw = os.environ.get(ENV_ROUTER_PORT, "").strip()
    try:
        port = int(raw) if raw else DEFAULT_ROUTER_PORT
    except ValueError:
        port = DEFAULT_ROUTER_PORT
    if not (1 <= port <= 65535):
        port = DEFAULT_ROUTER_PORT
    return f"http://127.0.0.1:{port}"


def ollama_base_url(env: EnvStore | None = None) -> str:
    raw = ""
    if env is not None:
        raw = (env.get(ENV_OLLAMA_HOST) or "").strip()
    if not raw:
        raw = os.environ.get(ENV_OLLAMA_HOST, "").strip()
    raw = raw.rstrip("/")
    if not raw:
        return DEFAULT_OLLAMA_HOST
    if "://" not in raw:
        raw = "http://" + raw
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return DEFAULT_OLLAMA_HOST
    return raw


def parse_ollama_models(payload: Any) -> list[str]:
    """Extract sorted, unique model tags from an Ollama ``/api/tags`` reply."""
    names: set[str] = set()
    if isinstance(payload, dict):
        for entry in payload.get("models") or []:
            if isinstance(entry, dict):
                name = str(entry.get("name") or entry.get("model") or "").strip()
                if name:
                    names.add(name)
    return sorted(names, key=str.lower)


def listener_running() -> bool:
    """True while a wake listener holds its single-instance mutex."""
    if os.name != "nt":
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenMutexW.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.OpenMutexW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_bool
        SYNCHRONIZE = 0x00100000
        handle = kernel32.OpenMutexW(SYNCHRONIZE, False, MUTEX_NAME)
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True
    except Exception:
        return False


def _dotenv_files(paths: AppPaths, extra: Iterable[Path] = ()) -> list[Path]:
    workspace = (
        os.environ.get("JARVIS_WORKSPACE", "").strip()
        or str(Path.home() / "JarvisWorkspace")
    )
    candidates = [paths.config_home / ".env", Path(workspace) / ".env", Path.cwd() / ".env"]
    candidates.extend(Path(item) for item in extra)
    seen: set[Path] = set()
    unique: list[Path] = []
    for candidate in candidates:
        try:
            key = candidate.resolve()
        except Exception:
            key = candidate
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique


def parse_dotenv_presence(text: str) -> dict[str, bool]:
    """Report which known API keys have non-empty values (never the values)."""
    found = {
        "GEMINI_API_KEY": False,
        "OPENROUTER_API_KEY": False,
        "JARVIS_CUSTOM_API_KEY": False,
    }
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _sep, raw = stripped.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        if key in found and raw.strip().strip('"').strip("'").strip():
            found[key] = True
    return found


def read_custom_api_key(paths: AppPaths) -> str:
    """Return the saved custom API key, or an empty string (never log it)."""
    payload = _load_json_dict(paths.custom_api_key_file)
    return str(payload.get("api_key") or "").strip()


def write_custom_api_key(paths: AppPaths, key: str) -> None:
    """Store the custom API key in a private, owner-only JSON file."""
    text = str(key or "").strip()
    problem = custom_api_key_validation_error(text)
    if problem:
        raise ValueError(problem)
    if not text:
        raise ValueError("Enter a custom API key to save.")
    _private_write_text(
        paths.custom_api_key_file,
        json.dumps({"api_key": text}, indent=2) + "\n",
    )


def clear_custom_api_key(paths: AppPaths) -> None:
    try:
        paths.custom_api_key_file.unlink()
    except FileNotFoundError:
        pass


def custom_api_key_present(
    paths: AppPaths,
    env: EnvStore | None = None,
    *,
    extra_dotenv: Iterable[Path] = (),
) -> bool:
    """True when a custom API key exists in env, .env, or the private file."""
    env = env or RegistryEnvStore(notify=False)
    if str(env.get(ENV_CUSTOM_API_KEY) or "").strip():
        return True
    if read_custom_api_key(paths):
        return True
    for candidate in _dotenv_files(paths, extra_dotenv):
        try:
            text = candidate.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if parse_dotenv_presence(text).get(ENV_CUSTOM_API_KEY):
            return True
    return False


def key_presence(
    paths: AppPaths, env: EnvStore | None = None, *, extra_dotenv: Iterable[Path] = ()
) -> dict[str, bool]:
    """Presence flags for the optional cloud keys.  Values are never returned."""
    env = env or RegistryEnvStore(notify=False)
    gemini = bool((env.get("GEMINI_API_KEY") or "").strip())
    openrouter = bool((env.get("OPENROUTER_API_KEY") or "").strip())
    for candidate in _dotenv_files(paths, extra_dotenv):
        try:
            text = candidate.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        flags = parse_dotenv_presence(text)
        gemini = gemini or flags["GEMINI_API_KEY"]
        openrouter = openrouter or flags["OPENROUTER_API_KEY"]
    return {
        "gemini": gemini,
        "openrouter": openrouter,
        "custom": custom_api_key_present(paths, env, extra_dotenv=extra_dotenv),
    }


@dataclass
class ServiceStatus:
    listener: bool = False
    router_ok: bool = False
    router_detail: dict[str, Any] | None = None
    ollama_ok: bool = False
    ollama_models: list[str] = field(default_factory=list)
    router_state: dict[str, bool] = field(
        default_factory=lambda: {"local_only": False, "force_big": False}
    )
    keys: dict[str, bool] = field(
        default_factory=lambda: {"gemini": False, "openrouter": False, "custom": False}
    )


def collect_status(
    paths: AppPaths,
    env: EnvStore | None = None,
    *,
    timeout: float = 1.0,
    http_get: Callable[[str, float], tuple[Any | None, str | None]] | None = None,
    listener_probe: Callable[[], bool] | None = None,
) -> ServiceStatus:
    """Probe listener, router, Ollama, and key presence (safe to call in a thread)."""
    env = env or RegistryEnvStore(notify=False)
    getter = http_get or http_get_json
    probe = listener_probe or listener_running
    status = ServiceStatus(
        listener=bool(probe()),
        router_state=read_router_state(paths.router_state_file),
        keys=key_presence(paths, env),
    )
    try:
        payload, _error = getter(router_base_url(env) + "/health", timeout)
    except Exception:
        payload = None
    if isinstance(payload, dict) and payload.get("ok"):
        status.router_ok = True
        status.router_detail = payload
    try:
        payload, _error = getter(ollama_base_url(env) + "/api/tags", timeout)
    except Exception:
        payload = None
    if isinstance(payload, dict):
        status.ollama_ok = True
        status.ollama_models = parse_ollama_models(payload)
    return status


# ---------------------------------------------------------------------------
# audio input devices
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InputDevice:
    index: int
    name: str
    hostapi: str = ""
    is_default: bool = False


def pick_input_devices(
    devices: list[dict[str, Any]],
    hostapis: list[dict[str, Any]],
    default_index: int | None,
) -> list[InputDevice]:
    """Choose one entry per input-capable device name, preferring WASAPI.

    sounddevice lists every microphone once per Windows audio API; showing
    all of them would be noise.  The chosen entry keeps its real
    sounddevice index so ``JARVIS_INPUT_DEVICE`` can use it directly.
    """
    chosen: dict[str, InputDevice] = {}

    def score(item: InputDevice) -> int:
        return (2 if "wasapi" in item.hostapi.lower() else 0) + (
            1 if item.is_default else 0
        )

    for index, device in enumerate(devices):
        if not isinstance(device, dict):
            continue
        try:
            channels = int(device.get("max_input_channels", 0) or 0)
        except (TypeError, ValueError):
            channels = 0
        if channels < 1:
            continue
        name = str(device.get("name", "")).strip() or f"Input {index}"
        api_name = ""
        api_index = device.get("hostapi")
        try:
            if api_index is not None:
                api_name = str(hostapis[int(api_index)].get("name", ""))
        except Exception:
            api_name = ""
        try:
            is_default = default_index is not None and index == int(default_index)
        except (TypeError, ValueError):
            is_default = False
        candidate = InputDevice(
            index=index, name=name, hostapi=api_name, is_default=is_default
        )
        existing = chosen.get(name)
        if existing is None or score(candidate) > score(existing):
            chosen[name] = candidate
    return sorted(chosen.values(), key=lambda item: (not item.is_default, item.name.lower()))


def list_input_devices() -> list[InputDevice]:
    """Enumerate input devices through sounddevice; empty list if unavailable."""
    try:
        import sounddevice as sd

        devices = [dict(entry) for entry in sd.query_devices()]
        hostapis = [dict(entry) for entry in sd.query_hostapis()]
        default = sd.default.device
        default_index: int | None = None
        if isinstance(default, (list, tuple)) and default:
            default_index = int(default[0]) if default[0] is not None else None
        elif isinstance(default, int):
            default_index = int(default)
        if default_index is not None and default_index < 0:
            default_index = None
        return pick_input_devices(devices, hostapis, default_index)
    except Exception:
        return []


# ---------------------------------------------------------------------------
# listener process control
# ---------------------------------------------------------------------------


def listener_pythonw(paths: AppPaths) -> Path:
    """pythonw.exe of the install venv, falling back to the running interpreter."""
    candidate = paths.root / ".venv" / "Scripts" / "pythonw.exe"
    if candidate.is_file():
        return candidate
    return Path(sys.executable)


def merged_environment(
    paths: AppPaths,
    env: EnvStore | None = None,
    base: dict[str, str] | None = None,
) -> dict[str, str]:
    """Process environment for launching the listener from the saved settings.

    The settings app's own ``os.environ`` is stale right after saving (the
    registry changed, not this process), so managed variables are overlaid
    from the store before spawning.
    """
    env = env or RegistryEnvStore(notify=False)
    merged = dict(os.environ if base is None else base)
    for env_name in ENV_FIELDS.values():
        value = env.get(env_name)
        if value is None or str(value).strip() == "":
            merged.pop(env_name, None)
        else:
            merged[env_name] = str(value)
    if paths.app_dir.is_dir():
        merged.setdefault(ENV_WORKSPACE, str(paths.app_dir))
    merged["OPENJARVIS_HOME"] = str(paths.config_home)
    return merged


def start_listener(paths: AppPaths, env: EnvStore | None = None) -> int:
    """Launch the wake listener detached (like the Start Menu shortcut)."""
    wake_script = paths.wake_dir / "jarvis_wake.py"
    if not wake_script.is_file():
        raise FileNotFoundError(f"Wake listener not found: {wake_script}")
    pythonw = listener_pythonw(paths)
    creationflags = 0
    if os.name == "nt":
        creationflags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    process = subprocess.Popen(
        [str(pythonw), str(wake_script)],
        cwd=str(paths.wake_dir),
        env=merged_environment(paths, env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
        close_fds=True,
    )
    return int(process.pid)


def _stop_command(targets: list[Path]) -> tuple[str, dict[str, str]]:
    env = dict(os.environ)
    variables: list[str] = []
    for index, target in enumerate(targets):
        name = f"JARVIS_STOP_TARGET_{index}"
        env[name] = str(target)
        variables.append(f"$env:{name}")
    script = (
        f"$targets = @({', '.join(variables)}); "
        "Get-CimInstance Win32_Process | Where-Object { "
        "$cmd = $_.CommandLine; "
        "($_.Name -like 'python*') -and $cmd -and "
        "(@($targets | Where-Object { $_ -and $cmd.IndexOf($_, "
        "[System.StringComparison]::OrdinalIgnoreCase) -ge 0 }).Count -gt 0) } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    return script, env


def _listener_script_targets(paths: AppPaths | None = None) -> list[Path]:
    resolved = paths or resolve_paths()
    workspaces: list[Path] = [
        resolved.wake_dir,
        resolved.app_dir,
        Path.home() / "JarvisWorkspace",
    ]
    env_workspace = os.environ.get("JARVIS_WORKSPACE", "").strip()
    if env_workspace:
        workspaces.append(Path(env_workspace).expanduser())
    candidates = [
        resolved.wake_dir / "jarvis_wake.py",
        resolved.wake_dir / "jarvis_turn.py",
        resolved.wake_dir / "llm_router.py",
        resolved.wake_dir / "discord_rpc_service.py",
    ]
    for workspace in workspaces:
        candidates.append(workspace / "llm_router.py")
        candidates.append(workspace / "discord_rpc_service.py")
    unique: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        try:
            key = str(candidate.resolve()).casefold()
        except OSError:
            key = str(candidate).casefold()
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique


def stop_listener(paths: AppPaths | None = None, timeout: float = 20.0) -> None:
    """Stop the listener, warm worker, and router for this installation."""
    if os.name != "nt":
        return
    try:
        script, env = _stop_command(_listener_script_targets(paths))
        _run_hidden(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            timeout=timeout,
            env=env,
        )
    except Exception:
        pass
