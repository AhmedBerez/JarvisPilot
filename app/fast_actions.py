"""Fast action router for Jarvis Phases 1-2.

This module runs before Ollama.  It handles only commands that map directly to
Windows APIs, so gaming controls never wait for an LLM:

* media play/pause, next, previous (hardware media keys, no focus change)
* master volume, mute/unmute, per-app audio sessions (pycaw)
* answer/hang up via UI Automation invoke patterns or optional hotkeys
* wake-word-gated good night (speak synchronously, then run goodnight.ps1)
* cancel shutdown (``shutdown /a``)
* Phase 2: Tier-2-gated app close / service restart, Game-Mode-deferred app
  opens, and wake-gated user-defined custom tasks/automations

Only regex matching and light ctypes/pycaw calls happen on the hot path.
"""

from __future__ import annotations

import atexit
import ctypes
import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

_DOC_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="jarvis-docs")
atexit.register(_DOC_POOL.shutdown, wait=False, cancel_futures=True)

_CREATE_NO_WINDOW = 0x08000000
_SCRIPT = Path(__file__).with_name("goodnight.ps1")
_GOODNIGHT_SPEECH = (
    "Good night, sir. Shutting down in 10 seconds—say cancel to abort."
)

_VK_MEDIA_NEXT = 0xB0
_VK_MEDIA_PREV = 0xB1
_VK_MEDIA_PLAY_PAUSE = 0xB3

_CALL_APP_NAMES = {
    "discord.exe",
    "teams.exe",
    "ms-teams.exe",
    "phoneexperiencehost.exe",
    "phoneexperiencehost",
    "whatsapp.exe",
    "whatsapp.root.exe",
    "skype.exe",
}

_APP_PROCESS_ALIASES = {
    "discord": ("discord.exe",),
    "dis": ("discord.exe",),
    "spotify": ("spotify.exe",),
    "spot": ("spotify.exe",),
    "steam": ("steam.exe",),
    "opera": ("opera.exe",),
    "opera gx": ("opera.exe",),
    "browser": ("opera.exe",),
    "whatsapp": ("whatsapp.root.exe", "whatsapp.exe"),
    "whats app": ("whatsapp.root.exe", "whatsapp.exe"),
    "phone link": ("phoneexperiencehost.exe",),
    "phone": ("phoneexperiencehost.exe",),
    "teams": ("teams.exe", "ms-teams.exe"),
    "game": ("__foreground__",),
}

_APP_PRONOUNS = {"it", "that", "this", "the app", "that app", "this app"}
_QUICK_APP_CACHE: tuple[str, int, int, set[str]] | None = None
_QUICK_APP_PATH_CACHE: tuple[tuple[str, str, str, str, str, str], Path, str] | None = None
_FALLBACK_APP_ALIASES = {
    "whatsapp",
    "whatsapproot",
    "discord",
    "spotify",
    "steam",
    "steamwebhelper",
    "opera",
    "operagx",
    "code",
    "vscode",
    "visualstudiocode",
    "notepad",
    "notepadplusplus",
    "calculator",
    "settings",
    "terminal",
    "windowsterminal",
    "taskmanager",
    "cmd",
    "explorer",
    "fileexplorer",
    "obs",
    "obsstudio",
    "vlc",
    "zoom",
    "capcut",
    "epicgames",
    "ea",
    "ubisoft",
    "gog",
    "roblox",
    "word",
    "excel",
    "powerpoint",
    "outlook",
    "onenote",
    "winrar",
    "audacity",
    "intellij",
    "androidstudio",
    "unity",
    "edge",
    "chrome",
    "googlechrome",
    "chromium",
    "firefox",
}


@dataclass
class FastResult:
    handled: bool
    action: str = ""
    response: str = ""
    ok: bool = True
    spoken: bool = False
    wake_verified: bool = False
    details: dict[str, Any] = field(default_factory=dict)


_USER32 = None
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_CLEAN_PREFIX_RE = re.compile(r"^(?:hey\s+)?jarvis[\s,.:;!-]+")
_CLEAN_INVALID_RE = re.compile(r"[^a-z0-9%+./' -]+")
_WHITESPACE_RE = re.compile(r"\s+")
_CLEAN_MERGED_RE = re.compile(r"\b(setvolume|volumeup|volumedown|turnitup|turnitdown)\b")
_CLEAN_MERGED_MAP = {
    "setvolume": "set volume",
    "volumeup": "volume up",
    "volumedown": "volume down",
    "turnitup": "turn it up",
    "turnitdown": "turn it down",
}
_CLEAN_DEAFEN_RE = re.compile(r"\b(death\s+and|defen|deaf\s+in|deefen)\b")
_GOODNIGHT_RE = re.compile(r"\bgood\s*night\b", re.IGNORECASE)
_CANCEL_SHUTDOWN_RE = re.compile(
    r"\b(?:cancel|abort|stop)\s+(?:the\s+)?shutdown\b", re.IGNORECASE
)
_JARVIS_WAKE_RE = re.compile(r"\b(?:hey\s+)?jarvis\b", re.IGNORECASE)


def _user32():
    global _USER32
    if _USER32 is None:
        _USER32 = ctypes.WinDLL("user32", use_last_error=True)
    return _USER32


def _merged_split(match: re.Match) -> str:
    return _CLEAN_MERGED_MAP[match.group(1)]


def _clean(text: str) -> str:
    value = str(text or "").lower().strip()
    if value.startswith("jarvis") or value.startswith("hey"):
        value = _CLEAN_PREFIX_RE.sub("", value)
    value = _CLEAN_INVALID_RE.sub(" ", value)
    value = _WHITESPACE_RE.sub(" ", value).strip(" .!?")
    # Whisper often merges short command words ("SetVolume to 90%").
    if (
        "setvolume" in value
        or "volumeup" in value
        or "volumedown" in value
        or "turnitup" in value
        or "turnitdown" in value
    ):
        value = _CLEAN_MERGED_RE.sub(_merged_split, value)
    if "click" in value or "discord" in value:
        # STT mishears for Discord's Deafen button.
        if "death" in value or "deaf" in value or "defen" in value or "deefen" in value:
            value = _CLEAN_DEAFEN_RE.sub("deafen", value)
    return value


def _press_media_key(vk: int) -> None:
    user32 = _user32()
    keyup = 0x0002
    extended = 0x0001
    user32.keybd_event(vk, 0, extended, 0)
    user32.keybd_event(vk, 0, extended | keyup, 0)


def _quick_app_path() -> tuple[Path, str]:
    global _QUICK_APP_PATH_CACHE
    env = os.environ.get
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = ""
    override = env("OPENJARVIS_HOME", "").strip()
    key = (
        override,
        env("USERPROFILE", ""),
        env("HOMEDRIVE", ""),
        env("HOMEPATH", ""),
        env("HOME", ""),
        cwd,
    )
    if _QUICK_APP_PATH_CACHE is not None and _QUICK_APP_PATH_CACHE[0] == key:
        return _QUICK_APP_PATH_CACHE[1], _QUICK_APP_PATH_CACHE[2]
    path = Path(override) / "apps.json" if override else Path.home() / ".openjarvis" / "apps.json"
    path_str = str(path)
    _QUICK_APP_PATH_CACHE = (key, path, path_str)
    return path, path_str


def _quick_app_aliases() -> set[str]:
    """Load normalized aliases from ``~/.openjarvis/apps.json`` once."""
    global _QUICK_APP_CACHE
    path, path_str = _quick_app_path()
    try:
        info = os.stat(path_str)
    except OSError:
        return set(_FALLBACK_APP_ALIASES)
    key = (path_str, info.st_mtime_ns, info.st_size)
    if _QUICK_APP_CACHE is not None and _QUICK_APP_CACHE[:3] == key:
        return _QUICK_APP_CACHE[3]

    def normalize(value: str) -> str:
        return _NON_ALNUM_RE.sub("", str(value).lower())

    aliases = set(_FALLBACK_APP_ALIASES)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        apps = payload.get("apps", payload) if isinstance(payload, dict) else {}
        if isinstance(apps, dict):
            for name, data in apps.items():
                if not isinstance(name, str) or name.startswith("_"):
                    continue
                aliases.add(normalize(name))
                if isinstance(data, dict):
                    for alias in data.get("aliases") or []:
                        if isinstance(alias, str):
                            aliases.add(normalize(alias))
    except Exception:
        pass
    _QUICK_APP_CACHE = (*key, aliases)
    return aliases


def _looks_like_app(query: str) -> bool:
    """Only fast-path open/close when the phrase names a catalog app.

    This keeps general requests such as "open a new tab" in the LLM path
    while making "open/close WhatsApp" deterministic and instant. The catalog
    lives in one place (``apps.json``).
    """
    candidate = query.strip().lower()
    if not candidate:
        return False
    if candidate in _APP_PRONOUNS:
        return True
    if candidate in {
        "frozen app",
        "frozen window",
        "hung app",
        "not responding app",
        "unresponsive app",
    }:
        return True
    words = candidate.split()
    if len(words) > 3:
        return False
    wanted = _NON_ALNUM_RE.sub("", candidate)
    if not wanted:
        return False
    aliases = _quick_app_aliases()
    if wanted in aliases:
        return True
    return any(
        len(alias) >= 3
        and (alias in wanted or wanted in alias)
        for alias in aliases
    )


def _foreground_exe() -> str:
    import psutil

    user32 = _user32()
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return ""
    pid = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    try:
        return psutil.Process(pid.value).name().lower()
    except Exception:
        return ""


def _master_volume():
    from pycaw.pycaw import AudioUtilities

    device = AudioUtilities.GetSpeakers()
    if hasattr(device, "EndpointVolume"):
        return device.EndpointVolume
    from ctypes import POINTER, cast

    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import IAudioEndpointVolume

    interface = device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return cast(interface, POINTER(IAudioEndpointVolume))


def _get_master() -> float:
    return float(_master_volume().GetMasterVolumeLevelScalar())


def _set_master(percent: float) -> float:
    value = max(0.0, min(1.0, float(percent) / 100.0))
    endpoint = _master_volume()
    endpoint.SetMasterVolumeLevelScalar(value, None)
    return float(endpoint.GetMasterVolumeLevelScalar()) * 100.0


def _set_master_mute(muted: bool) -> None:
    _master_volume().SetMute(1 if muted else 0, None)


def _audio_sessions():
    from pycaw.pycaw import AudioUtilities

    return AudioUtilities.GetAllSessions()


def _match_sessions(app_query: str):
    wanted = _APP_PROCESS_ALIASES.get(app_query.strip().lower())
    if wanted is None:
        normalized = _NON_ALNUM_RE.sub("", app_query.lower())
        for alias, processes in _APP_PROCESS_ALIASES.items():
            if normalized and normalized in _NON_ALNUM_RE.sub("", alias):
                wanted = processes
                break
    if wanted is None:
        wanted = (f"{app_query.strip().lower()}.exe",)
    if "__foreground__" in wanted:
        foreground = _foreground_exe()
        wanted = (foreground,) if foreground else ()

    matches = []
    for session in _audio_sessions():
        process = session.Process
        if process is None:
            continue
        try:
            name = process.name().lower()
        except Exception:
            continue
        if any(name == candidate for candidate in wanted):
            matches.append((name, session))
    return matches


def _set_app_volume(app_query: str, percent: float | None, mute: bool | None) -> dict:
    sessions = _match_sessions(app_query)
    if not sessions:
        raise LookupError(app_query)
    for _name, session in sessions:
        control = session.SimpleAudioVolume
        if mute is not None:
            control.SetMute(1 if mute else 0, None)
        if percent is not None:
            control.SetMasterVolume(float(max(0.0, min(100.0, percent))) / 100.0, None)
    return {"sessions": len(sessions), "process": sessions[0][0]}


def _send_hotkey(spec: str) -> bool:
    """Send a configured hotkey such as ``ctrl+shift+h``."""
    keys = [part.strip().lower() for part in spec.split("+") if part.strip()]
    if not keys:
        return False
    vk_map = {
        "ctrl": 0x11,
        "control": 0x11,
        "alt": 0x12,
        "shift": 0x10,
        "win": 0x5B,
        **{chr(code).lower(): code for code in range(0x41, 0x5B)},
        **{str(number): 0x30 + number for number in range(10)},
    }
    codes = [vk_map.get(key) for key in keys]
    if any(code is None for code in codes):
        return False
    user32 = _user32()
    for code in codes:
        user32.keybd_event(code, 0, 0, 0)
    for code in reversed(codes):
        user32.keybd_event(code, 0, 0x0002, 0)
    return True


def _call_button_name(action: str) -> tuple[str, ...]:
    if action == "answer":
        return ("answer", "accept call", "accept", "pick up")
    return ("hang up", "hangup", "end call", "leave call", "disconnect", "decline")


def _invoke_call_button(action: str) -> dict:
    """Find and invoke an answer/hang-up button without moving the mouse."""
    try:
        import psutil
        import uiautomation as auto
    except Exception as exc:
        return {"ok": False, "error": f"UI Automation unavailable: {exc}"}

    patterns = _call_button_name(action)
    deadline = time.monotonic() + 2.0
    scanned = 0
    try:
        root = auto.GetRootControl()
        windows = root.GetChildren()
    except Exception as exc:
        return {"ok": False, "error": f"could not enumerate windows: {exc}"}

    for window in windows:
        if time.monotonic() > deadline or scanned > 3000:
            break
        try:
            process_name = psutil.Process(window.ProcessId).name().lower()
        except Exception:
            continue
        if process_name not in _CALL_APP_NAMES:
            continue
        try:
            for control, _depth in auto.WalkControl(window, maxDepth=9):
                scanned += 1
                if scanned > 3000 or time.monotonic() > deadline:
                    break
                name = (control.Name or "").strip().lower()
                if not name or not any(pattern in name for pattern in patterns):
                    continue
                try:
                    pattern = control.GetInvokePattern()
                    pattern.Invoke()
                except Exception:
                    continue
                return {
                    "ok": True,
                    "button": control.Name,
                    "app": process_name,
                    "scanned": scanned,
                }
        except Exception:
            continue

    hotkey = os.environ.get(
        "JARVIS_ANSWER_HOTKEY" if action == "answer" else "JARVIS_HANGUP_HOTKEY",
        "",
    ).strip()
    if hotkey and _send_hotkey(hotkey):
        return {"ok": True, "hotkey": hotkey, "scanned": scanned}
    return {
        "ok": False,
        "error": "no active call controls found",
        "scanned": scanned,
    }


_PROJECT_ROOT_WORDS = (
    r"(?:project|projects|project\s+(?:folder|directory|root)|"
    r"projects\s+(?:folder|directory|root)|workspace(?:\s+(?:folder|directory|root))?)"
)
_PROJECT_IDE_TAIL = r"(?:\s+(?:in|using|with)\s+(?P<ide>[a-z0-9+ .]+?))?"
_PROJECT_ROOT_WITH_IDE_RE = re.compile(
    r"(?:please\s+)?(?:open|launch|show)\s+(?:the\s+|my\s+)?"
    + _PROJECT_ROOT_WORDS
    + r"\s+(?:in|using|with)\s+(?P<ide>[a-z0-9+ .]+?)(?:\s+please)?"
)
_PROJECT_ROOT_ONLY_RE = re.compile(
    r"(?:please\s+)?(?:open|launch|show)\s+(?:the\s+|my\s+)?"
    + _PROJECT_ROOT_WORDS
    + r"(?:\s+please)?"
)
_PROJECT_BY_NAME_RE = re.compile(
    r"(?:please\s+)?(?:open|launch|show)\s+(?:the\s+|my\s+)?project\s+(?P<name>.+?)"
    + _PROJECT_IDE_TAIL
    + r"(?:\s+please)?"
)
_PROJECT_NAME_THEN_PROJECT_RE = re.compile(
    r"(?:please\s+)?(?:open|launch|show)\s+(?:the\s+|my\s+)?(?P<name>.+?)\s+project"
    r"\s+(?:in|using|with)\s+(?P<ide>[a-z0-9+ .]+?)(?:\s+please)?"
)
_PROJECT_NAMED_RE = re.compile(
    r"(?:please\s+)?(?:open|launch|show)\s+(?:the\s+|my\s+)?(?P<name>.+?)\s+project(?:\s+please)?"
)


def _match_project_command(raw: str) -> dict | None:
    """Parse "open [the] project NAME [in IDE]" / "open workspace in IDE"."""
    root_with_ide = _PROJECT_ROOT_WITH_IDE_RE.fullmatch(raw)
    if root_with_ide:
        return {"project": "", "ide": root_with_ide.group("ide").strip()}
    root_only = _PROJECT_ROOT_ONLY_RE.fullmatch(raw)
    if root_only:
        return {"project": "", "ide": ""}
    by_project = _PROJECT_BY_NAME_RE.fullmatch(raw)
    if by_project:
        return {
            "project": by_project.group("name").strip(),
            "ide": (by_project.group("ide") or "").strip(),
        }
    name_project = _PROJECT_NAME_THEN_PROJECT_RE.fullmatch(raw)
    if name_project:
        return {
            "project": name_project.group("name").strip(),
            "ide": name_project.group("ide").strip(),
        }
    named = _PROJECT_NAMED_RE.fullmatch(raw)
    if named and named.group("name").strip() not in {"the", "my", "a", "new"}:
        return {"project": named.group("name").strip(), "ide": ""}
    return None


_RAW_PREFIX_RE = re.compile(r"^(?:hey\s+)?jarvis[\s,.:;!-]+", re.IGNORECASE)
_LEADING_ARTICLE_RE = re.compile(r"^(?:the|a|an)\s+", re.IGNORECASE)
_VOICE_CHANNEL_PREFIX_RE = re.compile(r"^voice\s+channel\s+", re.IGNORECASE)
_DISCORD_PREFIX_RE = re.compile(r"^discord\s+", re.IGNORECASE)
_DISCORD_SUFFIX_RE = re.compile(r"\s+(?:on|in)\s+discord$", re.IGNORECASE)
_VOICE_CHANNEL_SUFFIX_RE = re.compile(r"\s+(?:voice\s+)?channel$", re.IGNORECASE)
_SOUND_SUFFIX_RE = re.compile(r"\s+sound$", re.IGNORECASE)


def _raw_command(text: str) -> str:
    """Light normalization that preserves the speaker's casing/punctuation."""
    value = str(text or "").strip()
    value = _RAW_PREFIX_RE.sub("", value)
    value = _WHITESPACE_RE.sub(" ", value).strip()
    return value


def _discord_value(value: str) -> str:
    """Trim filler around a channel/sound/server name parsed from speech."""
    text = _WHITESPACE_RE.sub(" ", str(value or "")).strip(" .,!?:;\"'")
    text = _LEADING_ARTICLE_RE.sub("", text)
    text = _VOICE_CHANNEL_PREFIX_RE.sub("", text)
    text = _DISCORD_PREFIX_RE.sub("", text)
    text = text.lstrip("#").strip()
    text = _DISCORD_SUFFIX_RE.sub("", text)
    text = _VOICE_CHANNEL_SUFFIX_RE.sub("", text)
    return text.strip()


def _discord_server(value: str) -> str:
    text = _discord_value(value)
    if text.lower() in {"discord", "discord app", "discord server", "my server", "the server"}:
        return ""
    return text


_DISCORD_SEND_MESSAGE_RES = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"(?:please\s+)?send\s+(?:a\s+|an\s+)?message\s+to\s+(?P<channel>.+?)\s+"
        r"(?:on|in)\s+discord\s+(?:saying|that\s+says|with\s+the\s+message)\s+(?P<content>.+)",
        r"(?:please\s+)?send\s+(?:a\s+|an\s+)?message\s+to\s+(?P<channel>.+?)\s+"
        r"(?:on|in)\s+discord\s*:\s*(?P<content>.+)",
        r"(?:please\s+)?send\s+(?:a\s+|an\s+)?discord\s+message\s+to\s+(?P<channel>.+?)\s+"
        r"(?:saying|that\s+says|with\s+the\s+message)\s+(?P<content>.+)",
        r"(?:please\s+)?discord\s+send\s+(?:a\s+|an\s+)?message\s+to\s+(?P<channel>.+?)\s+"
        r"(?:saying|that\s+says|with\s+the\s+message)\s+(?P<content>.+)",
        r"(?:please\s+)?discord\s+send\s+(?:a\s+|an\s+)?message\s+to\s+(?P<channel>.+?)\s*:\s*(?P<content>.+)",
        r"(?:please\s+)?send\s+(?:a\s+|an\s+)?message\s+(?:on|in)\s+discord\s+to\s+(?P<channel>.+?)\s+"
        r"(?:saying|that\s+says|with\s+the\s+message)\s+(?P<content>.+)",
        r"(?:please\s+)?send\s+(?P<content>.+?)\s+to\s+(?P<channel>.+?)\s+(?:on|in)\s+discord",
    )
)


def _match_discord_send_message(text: str) -> dict | None:
    """Parse message sends from the original text so content keeps its casing."""
    value = _raw_command(text)
    for pattern in _DISCORD_SEND_MESSAGE_RES:
        match = pattern.fullmatch(value)
        if not match:
            continue
        channel = _discord_value(match.group("channel"))
        content = str(match.group("content") or "").strip().strip("\"'")
        if channel and content:
            return {"channel": channel, "content": content}
    return None


_DISCORD_JOIN_RES = tuple(
    re.compile(pattern)
    for pattern in (
        r"(?:please\s+)?join\s+(?:the\s+|a\s+|an\s+)?(?:discord\s+)?voice\s+channel\s+"
        r"(?:called\s+|named\s+)?(?P<channel>.+?)"
        r"(?:\s+(?:in|on)\s+(?P<server>.+?))?(?:\s+(?:on|in)\s+discord)?(?:\s+please)?",
        r"(?:please\s+)?join\s+(?:the\s+|a\s+|an\s+)?discord\s+voice\s+"
        r"(?:channel\s+)?(?:called\s+|named\s+)?(?P<channel>.+?)"
        r"(?:\s+(?:in|on)\s+(?P<server>.+?))?(?:\s+(?:on|in)\s+discord)?(?:\s+please)?",
        r"(?:please\s+)?join\s+(?:the\s+)?(?P<channel>.+?)\s+voice\s+channel"
        r"(?:\s+(?:in|on)\s+(?P<server>.+?))?(?:\s+(?:on|in)\s+discord)?(?:\s+please)?",
        r"(?:please\s+)?join\s+(?P<server>.+?)\s+voice\s+channel\s+(?P<channel>.+?)"
        r"(?:\s+(?:on|in)\s+discord)?(?:\s+please)?",
        r"(?:please\s+)?join\s+(?:the\s+)?(?P<channel>.+?)\s+(?:in|on)\s+(?P<server>.+?)\s+"
        r"(?:on|in)\s+discord(?:\s+please)?",
        r"(?:please\s+)?join\s+(?:the\s+)?(?P<channel>.+?)\s+(?:on|in)\s+discord(?:\s+please)?",
    )
)
_DISCORD_LEAVE_RE = re.compile(
    r"(?:please\s+)?(?:leave|disconnect\s+from|hang\s+up\s+on)\s+(?:the\s+)?(?:discord\s+)?"
    r"(?:voice\s+)?(?:call|channel|chat)(?:\s+(?:on|in)\s+discord)?"
    r"|(?:please\s+)?(?:hang\s+up|disconnect)(?:\s+(?:the\s+)?(?:discord\s+)?(?:voice\s+)?call)?"
    r"\s+(?:on|in)\s+discord"
    r"|(?:please\s+)?discord\s+(?:leave|disconnect|hang\s+up)"
    r"(?:\s+(?:the\s+)?(?:voice\s+)?(?:call|channel|chat))?"
)
_DISCORD_VOLUME_RE = re.compile(
    r"(?:please\s+)?(?:set|change)\s+(?:the\s+)?discord\s+"
    r"(?P<target>call|voice|output|mic(?:rophone)?|input)\s+volume\s*(?:to\s*)?"
    r"(?P<percent>\d{1,3})\s*(?:%|percent)?"
    r"|(?:please\s+)?discord\s+(?P<target2>call|voice|output|mic(?:rophone)?|input)\s+volume"
    r"\s*(?:to\s*)?(?P<percent2>\d{1,3})\s*(?:%|percent)?"
    r"|(?:please\s+)?(?:set|change)\s+(?:the\s+)?"
    r"(?P<target3>call|voice|output|mic(?:rophone)?|input)\s+volume\s+(?:on|in)\s+discord"
    r"\s*(?:to\s*)?(?P<percent3>\d{1,3})\s*(?:%|percent)?"
)
_DISCORD_PTT_OFF_RE = re.compile(
    r"(?:please\s+)?(?:(?:release|stop|end|deactivate|finish)\s+(?:the\s+)?(?:discord\s+)?"
    r"(?:push\s+to\s+talk|ptt)(?:\s+(?:on|in)\s+discord)?"
    r"|discord\s+(?:release|stop|end)\s+(?:push\s+to\s+talk|ptt)"
    r"|(?:push\s+to\s+talk|ptt)\s+(?:off|release)\s+(?:on|in)\s+discord)"
)
_DISCORD_PTT_ON_RE = re.compile(
    r"(?:please\s+)?(?:(?:push\s+to\s+talk|ptt)\s+(?:on|in)\s+discord"
    r"|discord\s+(?:push\s+to\s+talk|ptt)"
    r"|(?:hold|start|activate|begin)\s+(?:the\s+)?(?:discord\s+)?(?:push\s+to\s+talk|ptt)"
    r"(?:\s+(?:on|in)\s+discord)?)"
)
_DISCORD_VIDEO_RE = re.compile(
    r"(?:please\s+)?(?:toggle\s+(?:my\s+|the\s+)?(?:camera|video)|(?:camera|video)\s+(?:on|off))"
    r"\s+(?:on|in)\s+discord"
    r"|(?:please\s+)?discord\s+(?:toggle\s+(?:my\s+|the\s+)?(?:camera|video)"
    r"|(?:camera|video)\s+(?:on|off))"
)
_DISCORD_SCREENSHARE_RE = re.compile(
    r"(?:please\s+)?(?:toggle\s+|start\s+|stop\s+)?"
    r"(?:screen\s*share|screenshare|share\s+(?:my\s+)?screen)\s+(?:on|in)\s+discord"
    r"|(?:please\s+)?discord\s+(?:toggle\s+)?(?:screen\s*share|screenshare)"
)
_DISCORD_SOUNDBOARD_RES = tuple(
    re.compile(pattern)
    for pattern in (
        r"(?:please\s+)?play\s+(?:the\s+)?(?P<sound>.+?)\s+(?:on|in)\s+(?:the\s+)?discord\s+soundboard",
        r"(?:please\s+)?play\s+(?:the\s+)?(?:discord\s+)?soundboard\s+(?:sound\s+)?"
        r"(?P<sound>.+?)(?:\s+(?:on|in)\s+discord)?",
        r"(?:please\s+)?play\s+(?:the\s+)?sound\s+(?P<sound>.+?)\s+(?:on|in)\s+discord",
        r"(?:please\s+)?discord\s+soundboard\s+(?P<sound>.+?)(?:\s+(?:on|in)\s+discord)?",
    )
)
_DISCORD_READ_RES = tuple(
    re.compile(pattern)
    for pattern in (
        r"(?:please\s+)?read\s+(?:the\s+)?(?:last\s+|latest\s+)?(?P<limit>\d{1,2}\s+)?"
        r"(?:messages?|chats?)\s+(?:from|in|on)\s+(?P<channel>.+?)\s+(?:on|in)\s+discord(?:\s+please)?",
        r"(?:please\s+)?(?:what(?:'s| is)?|whats)\s+(?:the\s+)?latest\s+(?:messages?|chats?)\s+"
        r"(?:in|from)\s+(?P<channel>.+?)\s+(?:on|in)\s+discord",
        r"(?:please\s+)?(?:what\s+are\s+the\s+latest|are\s+the\s+latest)\s+(?:messages?|chats?)\s+"
        r"(?:in|from)\s+(?P<channel>.+?)\s+(?:on|in)\s+discord",
        r"(?:please\s+)?discord\s+read\s+(?:the\s+)?(?:last\s+|latest\s+)?(?P<limit>\d{1,2}\s+)?"
        r"(?:messages?|chats?)\s+(?:from|in)\s+(?P<channel>.+?)"
        r"(?:\s+limit\s+(?P<limit2>\d{1,2}))?",
    )
)
_DISCORD_LIST_SERVERS_RE = re.compile(
    r"(?:please\s+)?list\s+(?:my\s+|the\s+)?discord\s+(?:servers?|guilds?)"
    r"|(?:please\s+)?(?:what|which)\s+discord\s+(?:servers?|guilds?)\s+"
    r"(?:am\s+i\s+in|does\s+the\s+bot\s+have|is\s+the\s+bot\s+in|are\s+available)"
    r"|(?:please\s+)?discord\s+(?:servers?|guilds?)"
)
_DISCORD_CHANNEL_RES = tuple(
    re.compile(pattern)
    for pattern in (
        r"(?:please\s+)?list\s+(?:the\s+)?discord\s+channels?(?:\s+(?:in|on|for)\s+(?P<server>.+?))?",
        r"(?:please\s+)?list\s+(?:the\s+)?channels?\s+(?:in|on|for)\s+(?P<server>.+?)"
        r"\s+(?:on|in)\s+discord",
        r"(?:please\s+)?(?:what|which)\s+channels?\s+(?:are\s+)?(?:in|on|for)\s+(?P<server>.+?)"
        r"\s+(?:on|in)\s+discord",
        r"(?:please\s+)?discord\s+channels?(?:\s+(?:in|on|for)\s+(?P<server>.+?))?",
    )
)
_DISCORD_INVITE_RE = re.compile(
    r"(?:please\s+)?(?:create|make|generate)\s+(?:a\s+|an\s+)?(?:discord\s+)?invite\s+"
    r"(?:for|to)\s+(?P<channel>.+?)(?:\s+(?:on|in)\s+discord)?"
)
_DISCORD_DELETE_RE = re.compile(
    r"(?:please\s+)?delete\s+(?:my\s+)?(?:last\s+)?message\s+(?:in|from)\s+(?P<channel>.+?)"
    r"\s+(?:on|in)\s+discord"
    r"|(?:please\s+)?discord\s+delete\s+(?:my\s+)?(?:last\s+)?message\s+"
    r"(?:in|from)\s+(?P<channel2>.+?)"
)
_DISCORD_CREATE_CHANNEL_RES = tuple(
    re.compile(pattern)
    for pattern in (
        r"(?:please\s+)?(?:create|make|add)\s+(?:a\s+|an\s+)?(?:new\s+)?"
        r"(?P<kind>text|voice)\s+(?:discord\s+)?channel\s+(?:called\s+|named\s+)?"
        r"(?P<name>.+?)(?:\s+(?:in|on|for)\s+(?P<server>.+?))?(?:\s+(?:on|in)\s+discord)?",
        r"(?:please\s+)?discord\s+(?:create|make|add)\s+(?:a\s+|an\s+)?(?:new\s+)?"
        r"(?P<kind>text|voice)\s+channel\s+(?:called\s+|named\s+)?"
        r"(?P<name>.+?)(?:\s+(?:in|on|for)\s+(?P<server>.+?))?",
    )
)
_DISCORD_STATUS_RE = re.compile(
    r"(?:please\s+)?discord\s+(?:connection\s+)?status"
    r"|(?:please\s+)?is\s+discord\s+(?:connected|running|online)"
    r"|(?:please\s+)?(?:what(?:'s| is)?\s+)?discord\s+connection\s+status"
)
_DISCORD_EXTENDED_HINT_RE = re.compile(
    r"discord|voice\s+channel|channels?\b|push\s+to\s+talk|\bptt\b"
    r"|\b(?:leave|disconnect|hang)\b|invite|soundboard"
)


def _match_discord_extended(raw: str, text: str) -> tuple[str, dict] | None:
    """Discord RPC/bot phrases that are not the stock mute/deafen controls."""
    if not _DISCORD_EXTENDED_HINT_RE.search(raw):
        return None
    message_values = _match_discord_send_message(text)
    if message_values is not None:
        return "discord_send_message", message_values

    for pattern in _DISCORD_JOIN_RES:
        match = pattern.fullmatch(raw)
        if not match:
            continue
        channel = _discord_value(match.group("channel"))
        server = _discord_server(match.groupdict().get("server") or "")
        if channel:
            return "discord_join_voice", {"channel": channel, "server": server}

    if _DISCORD_LEAVE_RE.fullmatch(raw):
        return "discord_leave_voice", {}

    volume = _DISCORD_VOLUME_RE.fullmatch(raw)
    if volume:
        target = volume.group("target") or volume.group("target2") or volume.group("target3")
        percent = volume.group("percent") or volume.group("percent2") or volume.group("percent3")
        kind = "input" if str(target).startswith(("mic", "input")) else "output"
        return "discord_volume", {"percent": int(percent), "target": kind}

    if _DISCORD_PTT_OFF_RE.fullmatch(raw):
        return "discord_ptt", {"active": False}
    if _DISCORD_PTT_ON_RE.fullmatch(raw):
        return "discord_ptt", {"active": True}

    if _DISCORD_VIDEO_RE.fullmatch(raw):
        return "discord_video", {}

    if _DISCORD_SCREENSHARE_RE.fullmatch(raw):
        return "discord_screenshare", {}

    for pattern in _DISCORD_SOUNDBOARD_RES:
        match = pattern.fullmatch(raw)
        if not match:
            continue
        sound = _discord_value(match.group("sound"))
        sound = _SOUND_SUFFIX_RE.sub("", sound).strip()
        if sound:
            return "discord_soundboard", {"sound": sound}

    for pattern in _DISCORD_READ_RES:
        match = pattern.fullmatch(raw)
        if not match:
            continue
        channel = _discord_value(match.group("channel"))
        if not channel:
            continue
        limit_raw = match.groupdict().get("limit") or match.groupdict().get("limit2") or ""
        values = {"channel": channel}
        if str(limit_raw).strip():
            values["limit"] = max(1, min(20, int(str(limit_raw).strip())))
        return "discord_read_messages", values

    if _DISCORD_LIST_SERVERS_RE.fullmatch(raw):
        return "discord_list_servers", {}

    for pattern in _DISCORD_CHANNEL_RES:
        match = pattern.fullmatch(raw)
        if not match:
            continue
        server = _discord_server(match.groupdict().get("server") or "")
        return "discord_list_channels", {"server": server}

    invite_match = _DISCORD_INVITE_RE.fullmatch(raw)
    if invite_match:
        channel = _discord_value(invite_match.group("channel"))
        if channel:
            return "discord_invite", {"channel": channel}

    delete_match = _DISCORD_DELETE_RE.fullmatch(raw)
    if delete_match:
        channel = _discord_value(delete_match.group("channel") or delete_match.group("channel2"))
        if channel:
            return "discord_delete_message", {"channel": channel}

    for pattern in _DISCORD_CREATE_CHANNEL_RES:
        match = pattern.fullmatch(raw)
        if not match:
            continue
        name = _discord_value(match.group("name"))
        if name:
            return "discord_create_channel", {
                "name": name,
                "kind": match.group("kind"),
                "server": _discord_server(match.groupdict().get("server") or ""),
            }

    if _DISCORD_STATUS_RE.fullmatch(raw):
        return "discord_status", {}

    return None


_CANCEL_CMD_RE = re.compile(
    r"(?:please\s+)?(?:cancel|abort|stop|nvm|nevermind|never\s+mind)"
    r"(?:\s+(?:the\s+)?(?:shutdown|it))?"
)
_LOCAL_MODE_RE = re.compile(r"(?:please\s+)?(?:go\s+local|local\s+mode|offline\s+mode)")
_ONLINE_MODE_RE = re.compile(r"(?:please\s+)?(?:go\s+online|online\s+mode|cloud\s+mode)")
_BIG_MODE_RE = re.compile(
    r"(?:please\s+)?(?:use\s+(?:the\s+)?big\s+model|big\s+model(?:\s+mode)?)"
)
_FAST_MODE_RE = re.compile(r"(?:please\s+)?fast\s+mode")
_RESTART_SERVICE_RE = re.compile(r"(?:please\s+)?restart\s+(.+?)\s+service")
_GH_REPO_CREATE_RE = re.compile(
    r"(?:please\s+)?create\s+(?:a\s+)?(?:github\s+)?repo(?:sitory)?\s+(?:called\s+|named\s+)?(.+?)(?:\s+please)?"
)
_GIT_PUSH_RE = re.compile(r"(?:please\s+)?(?:push|git\s+push)(?:\s+(?:to\s+)?github)?")
_CREATE_DOCUMENT_RE = re.compile(
    r"(?:please\s+)?(?:create|make|generate|build)\s+(?:a\s+|an\s+|the\s+)?"
    r"(presentation|slides?|deck|pptx|document|docx|word\s+doc|spreadsheet|excel\s+sheet|xlsx|code\s+file|text\s+file|python\s+file)(.*)"
)
_CLICK_RE = re.compile(
    r"(?:please\s+)?(force\s+)?(?:click|tap|press|hit|push)\s+(?:on\s+)?(.+?)(?:\s+please)?"
)
_THE_PREFIX_RE = re.compile(r"^the\s+")
_DISCORD_MUTE_RE = re.compile(
    r"(?:please\s+)?(?P<verb>mute|unmute)\s+(?:(?:my|the)\s+)?(?:mic(?:rophone)?|myself|me)\s+(?:on|in)\s+discord"
    r"|(?:please\s+)?(?P<verb2>mute|unmute)\s+(?:on\s+)?discord"
    r"|(?:please\s+)?discord\s+(?P<verb3>mute|unmute)(?:\s+(?:(?:my|the)\s+)?(?:mic(?:rophone)?|myself|me))?"
)
_DISCORD_DEAFEN_RE = re.compile(
    r"(?:please\s+)?(?P<verb>deafen|undeafen)\s+(?:on|in)\s+discord"
    r"|(?:please\s+)?(?P<verb2>deafen|undeafen)\s+(?:(?:my|the)\s+)?(?:audio|sound|headphones|speakers)\s+(?:on|in)\s+discord"
    r"|(?:please\s+)?discord\s+(?P<verb3>deafen|undeafen)"
)
_SPOTIFY_NOW_PLAYING_RE = re.compile(
    r"(?:please\s+)?(?:what(?:'s| is)?|whats)\s+(?:currently\s+)?playing\s+on\s+spotify"
    r"|(?:please\s+)?(?:what(?:'s| is)?\s+(?:the\s+)?(?:song|track|music)|what\s+(?:song|track|music)\s+is)\s+(?:currently\s+)?playing\s+on\s+spotify"
    r"|(?:please\s+)?spotify\s+(?:now\s+playing|what(?:'s| is)?\s+(?:playing|this)(?:\s+(?:song|track))?|current(?:ly)?\s+(?:song|track|playing))"
)
_SPOTIFY_NEXT_RE = re.compile(
    r"(?:please\s+)?(?:(?:next|skip)(?:\s+(?:this\s+)?(?:track|song))?\s+on\s+spotify"
    r"|spotify\s+(?:next|skip)(?:\s+(?:track|song))?)"
)
_SPOTIFY_PREVIOUS_RE = re.compile(
    r"(?:please\s+)?(?:(?:previous|prev|last|go\s+back(?:\s+a\s+track)?)(?:\s+(?:track|song))?\s+on\s+spotify"
    r"|spotify\s+(?:previous|prev|back|go\s+back)(?:\s+(?:track|song))?)"
)
_SPOTIFY_PAUSE_RE = re.compile(
    r"(?:please\s+)?(?:(?:pause|stop)(?:\s+(?:the\s+)?(?:music|song|track|playback))?\s+on\s+spotify"
    r"|(?:pause|stop)\s+(?:the\s+)?spotify(?:\s+(?:music|playback))?"
    r"|spotify\s+(?:pause|stop))"
)
_SPOTIFY_RESUME_RE = re.compile(
    r"(?:please\s+)?(?:(?:resume|unpause|continue|play)(?:\s+(?:the\s+)?(?:music|song|track|playback))?\s+on\s+spotify"
    r"|(?:resume|unpause|continue)\s+(?:the\s+)?spotify(?:\s+(?:music|playback))?"
    r"|spotify\s+(?:resume|unpause|continue|play))"
)
_SPOTIFY_VOLUME_RE = re.compile(
    r"(?:please\s+)?(?:(?:set|change)\s+)?(?:the\s+)?spotify\s+volume\s*(?:to\s*)?(\d{1,3})\s*(?:%|percent)?"
    r"|(?:please\s+)?(?:set|change)\s+(?:the\s+)?volume\s+(?:of\s+|on\s+)?spotify\s+to\s+(\d{1,3})\s*(?:%|percent)?"
)
_SPOTIFY_PLAY_RE = re.compile(
    r"(?:please\s+)?spotify\s+play\s+(?P<query>.+?)(?:\s+please)?"
)
_PLAY_ON_SPOTIFY_RE = re.compile(
    r"(?:please\s+)?play\s+(?P<query>.+?)\s+on\s+spotify(?:\s+please)?"
)
_GENERIC_SONG_RE = re.compile(
    r"(?:(?:this|the|that)\s+)?(?:currently\s+)?(?:shown\s+|playing\s+)?(?:song|track|music|tune|video)"
    r"(?:\s+(?:currently\s+|that\s+is\s+)?(?:shown|playing))?"
)
_CLOSE_APP_RE = re.compile(
    r"(?:please\s+)?(force[\s-]+)?(?:close|clothes|quit|exit|kill)\s+"
    r"(?:force\s+)?(.+?)(?:\s+please)?"
)
_OPEN_APP_RE = re.compile(
    r"(?:please\s+)?(force[\s-]+)?(?:open|launch|start|run)\s+(.+?)(?:\s+please)?"
)
_MEDIA_PLAY_PAUSE_RE = re.compile(
    r"(?:please\s+)?(?:play\s*(?:/|or)?\s*pause|pause|resume|play)"
)
_MEDIA_PLAY_PHRASE_RE = re.compile(
    r"(?:please\s+)?(?:play|pause|resume|stop)\s+(?:this\s+|the\s+(?:current\s+)?|currently\s+)?(?:song|track|music|tune|video)\b"
)
_MEDIA_NEXT_RE = re.compile(r"(?:please\s+)?(?:next|skip)(?:\s+(?:track|song))?")
_MEDIA_PREVIOUS_RE = re.compile(
    r"(?:please\s+)?(?:previous|prev|last)(?:\s+(?:track|song))?"
    r"|(?:go\s+back\s+(?:a\s+)?track)"
)
_VOLUME_SET_RE = re.compile(
    r"(?:please\s+)?set\s*(?:the\s*)?(?:master\s*)?volume\s*(?:to\s*)?(\d{1,3})\s*(?:%|percent)?"
)
_VOLUME_SET_SHORT_RE = re.compile(
    r"(?:please\s+)?(?:master\s*)?volume\s*(?:to\s*)?(\d{1,3})\s*(?:%|percent)?"
)
_VOLUME_STEP_RE = re.compile(
    r"(?:please\s+)?(?:turn\s*)?(?:the\s*)?(?:master\s*)?volume\s*"
    r"(up|down)(?:\s+(?:by\s+)?(\d{1,3})\s*(?:%|percent)?)?"
)
_VOLUME_STEP_SHORT_RE = re.compile(
    r"(?:please\s+)?(?:(?:make\s+it\s+)?(?:louder|quieter)|turn\s*it\s*(up|down))"
    r"(?:\s+(?:by\s+)?(\d{1,3})\s*(?:%|percent)?)?"
)
_VOLUME_VERB_RE = re.compile(
    r"(?:please\s+)?(increase|raise|lower|decrease|turn up|turn down)\s+"
    r"(?:the\s+)?(?:master\s+)?volume"
    r"(?:\s+(?:by|to)\s+(\d{1,3})\s*(?:%|percent)?)?"
)
_MUTE_RE = re.compile(
    r"(?:please\s+)?(mute|unmute)(?:\s+(?:the\s+)?(?:master\s+)?volume)?"
)
_APP_MUTE_RE = re.compile(
    r"(?:please\s+)?(mute|unmute)\s+(.+?)(?:\s+(?:audio|volume|sound))?"
)
_APP_VOLUME_SET_RE = re.compile(
    r"(?:please\s+)?(?:set|change)\s+(.+?)\s+(?:audio\s+)?volume\s+to\s+(\d{1,3})\s*(?:%|percent)?"
)
_APP_VOLUME_SET_SHORT_RE = re.compile(
    r"(?:please\s+)?(.+?)\s+volume\s+(?:to\s+)?(\d{1,3})\s*(?:%|percent)?"
)
_APP_VOLUME_STEP_RE = re.compile(
    r"(?:please\s+)?(lower|raise|increase|decrease|boost)\s+(.+?)\s+"
    r"(?:audio\s+)?volume(?:\s+(?:to|by)\s+(\d{1,3})\s*%?)?"
)
_APP_VOLUME_STEP_SHORT_RE = re.compile(
    r"(?:please\s+)?(lower|raise|increase|decrease|boost)\s+(discord|spotify|steam|opera|opera gx|whatsapp|game|teams|phone link)"
)
_CALL_ANSWER_RE = re.compile(
    r"(?:please\s+)?(?:answer|accept|pick\s+up)(?:\s+(?:the\s+)?(?:call|phone))?"
)
_CALL_HANGUP_RE = re.compile(
    r"(?:please\s+)?(?:hang\s*up|end\s+(?:the\s+)?call|decline\s+(?:the\s+)?call)"
)


def match_intent(text: str) -> tuple[str, dict]:
    """Pure regex router. Returns (intent, parsed values) without side effects."""
    raw = _clean(text)
    if not raw:
        return "", {}
    if _GOODNIGHT_RE.search(raw):
        return "goodnight", {}
    if _CANCEL_CMD_RE.fullmatch(raw) or (
        "shutdown" in raw and _CANCEL_SHUTDOWN_RE.search(raw)
    ):
        return "cancel_shutdown", {}

    if _LOCAL_MODE_RE.fullmatch(raw):
        return "local_mode", {}
    if _ONLINE_MODE_RE.fullmatch(raw):
        return "online_mode", {}
    if _BIG_MODE_RE.fullmatch(raw):
        return "big_mode", {}
    if _FAST_MODE_RE.fullmatch(raw):
        return "fast_mode", {}

    # Phase 2 custom-task management (save/list/run/delete/schedule) and
    # service restart take precedence over generic open/close/volume below.
    # Parse the original text so task names keep their casing.
    try:
        import task_automator

        management = task_automator.parse_management_command(text)
    except Exception:
        management = None
    if management:
        kind = management.get("kind")
        if kind == "save":
            return "save_custom_task", {
                "name": management.get("name", ""),
                "steps": management.get("steps") or [],
                "trigger_phrases": management.get("trigger_phrases") or [],
                "schedule": management.get("schedule"),
            }
        if kind == "list":
            return "list_custom_tasks", {}
        if kind == "delete":
            return "delete_custom_task", {"name": management.get("name", "")}
        if kind == "run":
            return "run_custom_task", {
                "name": management.get("name", ""),
                "force": bool(management.get("force")),
            }
        if kind == "schedule":
            return "schedule_custom_task", {
                "name": management.get("name", ""),
                "schedule": management.get("schedule"),
            }

    service_match = _RESTART_SERVICE_RE.fullmatch(raw)
    if service_match:
        return "service_restart", {"service": service_match.group(1).strip()}

    git_create = _GH_REPO_CREATE_RE.fullmatch(raw)
    if git_create:
        return "gh_repo_create", {"name": git_create.group(1).strip()}
    if _GIT_PUSH_RE.fullmatch(raw):
        return "git_push", {}
    if _CREATE_DOCUMENT_RE.fullmatch(raw):
        return "create_document", {"brief": raw}

    discord_extended = _match_discord_extended(raw, text)
    if discord_extended is not None:
        return discord_extended

    click_match = _CLICK_RE.fullmatch(raw)
    if click_match:
        return "screen_click", {
            "target": _THE_PREFIX_RE.sub("", click_match.group(2).strip()),
            "force": bool(click_match.group(1)),
        }

    project_values = _match_project_command(raw)
    if project_values is not None:
        return "open_project", project_values

    # Discord voice controls (local hotkeys; no bot token required).
    discord_match = _DISCORD_MUTE_RE.fullmatch(raw)
    if discord_match:
        action = discord_match.group("verb") or discord_match.group("verb2") or discord_match.group("verb3")
        return "discord_control", {"action": action, "group": "mute"}
    deafen_match = _DISCORD_DEAFEN_RE.fullmatch(raw)
    if deafen_match:
        action = deafen_match.group("verb") or deafen_match.group("verb2") or deafen_match.group("verb3")
        return "discord_control", {"action": action, "group": "deafen"}

    # Spotify Web API commands (explicit "on Spotify" / "Spotify ...").
    if _SPOTIFY_NOW_PLAYING_RE.fullmatch(raw):
        return "spotify_now_playing", {}
    if _SPOTIFY_NEXT_RE.fullmatch(raw):
        return "spotify_next", {}
    if _SPOTIFY_PREVIOUS_RE.fullmatch(raw):
        return "spotify_previous", {}
    if _SPOTIFY_PAUSE_RE.fullmatch(raw):
        return "spotify_pause", {}
    if _SPOTIFY_RESUME_RE.fullmatch(raw):
        return "spotify_resume", {}
    spotify_volume = _SPOTIFY_VOLUME_RE.fullmatch(raw)
    if spotify_volume:
        return "spotify_volume", {
            "percent": int(spotify_volume.group(1) or spotify_volume.group(2))
        }
    spotify_play = _SPOTIFY_PLAY_RE.fullmatch(raw)
    if spotify_play:
        return "spotify_play", {"query": spotify_play.group("query").strip()}
    spotify_play = _PLAY_ON_SPOTIFY_RE.fullmatch(raw)
    if spotify_play:
        query = spotify_play.group("query").strip()
        generic_song = bool(_GENERIC_SONG_RE.fullmatch(query))
        if not generic_song and "currently shown" not in query and "currently playing" not in query:
            return "spotify_play", {"query": query}

    close_match = _CLOSE_APP_RE.fullmatch(raw)
    if close_match:
        app = close_match.group(2).strip()
        if _looks_like_app(app):
            return "close_app", {
                "app": app,
                "force": bool(close_match.group(1)),
            }

    open_match = _OPEN_APP_RE.fullmatch(raw)
    if open_match:
        app = open_match.group(2).strip()
        if _looks_like_app(app):
            return "open_app", {"app": app, "force": bool(open_match.group(1))}

    if _MEDIA_PLAY_PAUSE_RE.fullmatch(raw) or (
        _MEDIA_PLAY_PHRASE_RE.match(raw)
        and "voice message" not in raw
    ):
        return "media", {"key": "play_pause", "label": "Play/pause"}
    if _MEDIA_NEXT_RE.fullmatch(raw):
        return "media", {"key": "next", "label": "Next track"}
    if _MEDIA_PREVIOUS_RE.fullmatch(raw):
        return "media", {"key": "previous", "label": "Previous track"}

    match = _VOLUME_SET_RE.fullmatch(raw) or _VOLUME_SET_SHORT_RE.fullmatch(raw)
    if match:
        return "volume_set", {"percent": int(match.group(1))}

    match = _VOLUME_STEP_RE.fullmatch(raw) or _VOLUME_STEP_SHORT_RE.fullmatch(raw)
    if match:
        direction = match.group(1) or ("up" if "louder" in raw else "down")
        return "volume_step", {
            "direction": direction,
            "amount": int(match.group(2)) if match.group(2) else 10,
        }

    match = _VOLUME_VERB_RE.fullmatch(raw)
    if match:
        verb = match.group(1)
        return "volume_step", {
            "direction": "down" if verb in {"lower", "decrease", "turn down"} else "up",
            "amount": int(match.group(2)) if match.group(2) else 10,
        }

    mute_match = _MUTE_RE.fullmatch(raw)
    if mute_match:
        return "mute", {"muted": mute_match.group(1) == "mute"}

    match = _APP_MUTE_RE.fullmatch(raw)
    if match:
        target = match.group(2).strip()
        if target not in {"master", "the master", "volume"}:
            return "app_mute", {
                "app": target,
                "muted": match.group(1) == "mute",
            }

    match = _APP_VOLUME_SET_RE.fullmatch(raw) or _APP_VOLUME_SET_SHORT_RE.fullmatch(raw)
    if match and match.group(1).strip() not in {"master", "the master", "the"}:
        return "app_volume_set", {
            "app": match.group(1).strip(),
            "percent": int(match.group(2)),
        }

    match = _APP_VOLUME_STEP_RE.fullmatch(raw)
    if match:
        verb, app, amount = match.groups()
        app = app.strip()
        value = int(amount) if amount else (15 if verb == "boost" else 10)
        direction = "down" if verb in {"lower", "decrease"} else "up"
        if app in {"the", "master", "the master", "volume"}:
            return "volume_step", {"direction": direction, "amount": value}
        return "app_volume_step", {
            "app": app,
            "direction": direction,
            "amount": value,
        }

    match = _APP_VOLUME_STEP_SHORT_RE.fullmatch(raw)
    if match:
        verb, app = match.groups()
        return "app_volume_step", {
            "app": app,
            "direction": "down" if verb in {"lower", "decrease"} else "up",
            "amount": 15 if verb == "boost" else 10,
        }

    if _CALL_ANSWER_RE.fullmatch(raw):
        return "call_answer", {}
    if _CALL_HANGUP_RE.fullmatch(raw):
        return "call_hangup", {}

    # Phase 2: saved custom-task trigger phrases (exact match).  Built-in
    # commands above win; execution still requires an active wake session.
    try:
        import task_automator

        task = task_automator.find_by_trigger(raw)
    except Exception:
        task = None
    if task:
        return "run_custom_task", {
            "name": str(task.get("name", "")),
            "trigger": raw,
            "force": False,
        }
    return "", {}


def _goodnight_authorized(
    text: str, *, wake_word_verified: bool, wake_age_seconds: float | None
) -> tuple[bool, str]:
    if not wake_word_verified:
        return False, "no active wake session"
    low = str(text or "").lower()
    explicit = bool(_JARVIS_WAKE_RE.search(low))
    if explicit:
        return True, "wake word in the same utterance"
    if wake_age_seconds is not None and wake_age_seconds <= 5.0:
        return True, f"within {wake_age_seconds:.1f}s of wake word"
    return False, "more than 5 seconds after the wake word"


def _run_goodnight(
    *,
    cancel: bool,
    dry_run: bool,
    runner: Callable | None,
) -> subprocess.CompletedProcess:
    command = [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(_SCRIPT),
    ]
    if cancel:
        command.append("-Cancel")
    if dry_run:
        command.append("-DryRun")
    if runner is not None:
        return runner(command)
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=30,
        creationflags=_CREATE_NO_WINDOW,
    )


def _goodnight_result(
    text: str,
    *,
    wake_word_verified: bool,
    wake_age_seconds: float | None,
    speak: Callable[[str], None] | None,
    dry_run: bool,
    runner: Callable | None,
    cancel_hook: Callable[[], bool] | None = None,
) -> FastResult:
    allowed, reason = _goodnight_authorized(
        text,
        wake_word_verified=wake_word_verified,
        wake_age_seconds=wake_age_seconds,
    )
    if not allowed:
        return FastResult(
            handled=True,
            action="goodnight_rejected",
            ok=False,
            wake_verified=False,
            details={"reason": reason},
        )
    if speak is None and not dry_run:
        return FastResult(
            handled=True,
            action="goodnight",
            ok=False,
            response="No speech output available; shutdown cancelled.",
            wake_verified=True,
            details={"reason": "speech unavailable"},
        )
    spoken = False
    if speak is not None:
        try:
            speak(_GOODNIGHT_SPEECH)
        except Exception as exc:
            return FastResult(
                handled=True,
                action="goodnight",
                ok=False,
                response="I could not speak the warning, so I cancelled the shutdown.",
                wake_verified=True,
                details={"reason": f"speech failed: {exc}"},
            )
        spoken = True
    elif dry_run:
        print(f"[dry-run speak] {_GOODNIGHT_SPEECH}")
    if cancel_hook is not None:
        # The user may shout "cancel" the moment the warning finishes —
        # listen *before* anything closes or the shutdown is scheduled.
        try:
            cancelled = bool(cancel_hook())
        except Exception:
            cancelled = False
        if cancelled:
            return FastResult(
                handled=True,
                action="goodnight",
                ok=True,
                response="Shutdown cancelled.",
                spoken=False,
                wake_verified=True,
                details={
                    "reason": reason,
                    "cancelled_before_shutdown": True,
                    "dry_run": dry_run,
                },
            )
    try:
        completed = _run_goodnight(cancel=False, dry_run=dry_run, runner=runner)
    except Exception as exc:
        return FastResult(
            handled=True,
            action="goodnight",
            ok=False,
            response=f"Good night, but the shutdown script failed: {exc}",
            spoken=spoken,
            wake_verified=True,
            details={"reason": reason},
        )
    ok = completed.returncode == 0
    details = {
        "reason": reason,
        "dry_run": dry_run,
        "returncode": completed.returncode,
        "stdout": (completed.stdout or "").strip()[-1200:],
        "stderr": (completed.stderr or "").strip()[-600:],
    }
    return FastResult(
        handled=True,
        action="goodnight",
        ok=ok,
        response="" if ok else "The shutdown script reported an error.",
        spoken=spoken,
        wake_verified=True,
        details=details,
    )


_DISCORD_CONFIRM_INTENTS = {
    "discord_leave_voice",
    "discord_delete_message",
    "discord_create_channel",
}


def _discord_channel_label(channel: str) -> str:
    name = str(channel or "").strip()
    if not name:
        return ""
    return name if name.startswith("#") else "#" + name


def _discord_error_text(exc: Exception) -> str:
    text = str(exc) or exc.__class__.__name__
    try:
        import discord_integration

        return discord_integration.redact_secrets(text)
    except Exception:
        return text


def _handle_discord_extended(
    intent: str,
    values: dict,
    *,
    dry_run: bool,
    confirm: Callable[[str], bool] | None,
    confirmed: bool,
) -> FastResult:
    """Execute the RPC/bot Discord intents added alongside the stock hotkeys."""
    channel = str(values.get("channel", "") or "").strip()
    server = str(values.get("server", "") or "").strip()
    label = _discord_channel_label(channel)
    percent = values.get("percent")
    target = str(values.get("target", "output") or "output")
    sound = str(values.get("sound", "") or "").strip()
    name = str(values.get("name", "") or "").strip()
    kind = str(values.get("kind", "text") or "text")
    limit = int(values.get("limit", 5) or 5)

    details: dict[str, Any] = {"dry_run": dry_run}
    for key in ("channel", "server", "percent", "target", "sound", "name", "kind", "limit"):
        if values.get(key) not in (None, ""):
            details[key] = values[key]

    if intent == "discord_volume" and not 0 <= int(percent or 0) <= 200:
        return FastResult(
            True,
            intent,
            "Discord volume must be between 0 and 200.",
            False,
            details=details,
        )

    previews = {
        "discord_join_voice": (
            f"Dry run: join Discord voice channel {label}"
            + (f" in {server}" if server else "")
            + "."
        ),
        "discord_leave_voice": "Dry run: leave the current Discord voice call.",
        "discord_volume": (
            f"Dry run: set Discord {'microphone' if target == 'input' else 'output'} "
            f"volume to {percent}%."
        ),
        "discord_ptt": (
            "Dry run: activate Discord push-to-talk."
            if values.get("active")
            else "Dry run: release Discord push-to-talk."
        ),
        "discord_video": "Dry run: toggle your camera in Discord.",
        "discord_screenshare": "Dry run: toggle screen share in Discord.",
        "discord_soundboard": f"Dry run: play {sound} on the Discord soundboard.",
        "discord_send_message": (
            f"Dry run: send a message to {label} on Discord: {values.get('content', '')}"
        ),
        "discord_read_messages": (
            f"Dry run: read the last {limit} messages from {label} on Discord."
        ),
        "discord_list_servers": "Dry run: list the Discord servers the bot is in.",
        "discord_list_channels": (
            f"Dry run: list Discord channels in {server}."
            if server
            else "Dry run: list Discord channels."
        ),
        "discord_invite": f"Dry run: create a Discord invite for {label}.",
        "discord_delete_message": (
            f"Dry run: delete my last message in {label} on Discord."
        ),
        "discord_create_channel": (
            f"Dry run: create a Discord {kind} channel named {name}"
            + (f" in {server}" if server else "")
            + "."
        ),
        "discord_status": "Dry run: check Discord connection status.",
    }
    if dry_run:
        return FastResult(
            True, intent, previews.get(intent, "Dry run."), details=details
        )

    prompt = ""
    if intent == "discord_leave_voice":
        prompt = "Leave the current Discord voice call?"
    elif intent == "discord_delete_message":
        prompt = f"Delete my last message in {label} on Discord?"
    elif intent == "discord_create_channel":
        prompt = f"Create a Discord {kind} channel named {name}?"
    if intent in _DISCORD_CONFIRM_INTENTS:
        if confirm is None and not confirmed:
            details["needs_confirmation"] = True
            details["prompt"] = prompt
            return FastResult(True, intent, prompt, False, details=details)
        if not confirmed and confirm is not None and not confirm(prompt):
            details["cancelled"] = True
            return FastResult(True, intent, "Cancelled.", False, details=details)

    try:
        import discord_integration

        if intent == "discord_status":
            info = discord_integration.rpc_status()
            ready = bool(info.get("ready"))
            if not info.get("enabled"):
                message = (
                    "Discord commands are turned off in Jarvis Pilot Settings under "
                    "Integrations."
                )
            elif not info.get("rpc_enabled"):
                message = (
                    "Discord hotkey control is on. Full RPC control is not connected; "
                    "add a Client ID and click Connect Discord in Settings."
                )
            elif ready:
                user = info.get("user")
                who = ""
                if isinstance(user, dict):
                    who = str(user.get("username") or user.get("global_name") or "").strip()
                message = f"Discord RPC is connected{(' as ' + who) if who else ''}."
            elif info.get("service_running"):
                reason = str(info.get("last_error") or "").strip()
                message = "Discord RPC is running but not ready"
                message += f": {reason}" if reason else "."
            elif info.get("tokens_present"):
                message = (
                    "Discord RPC is authorized but the bridge isn't running. "
                    "Restart Jarvis or click Connect Discord in Settings."
                )
            else:
                message = (
                    "Discord RPC isn't connected. Add a Client ID and click "
                    "Connect Discord in Settings."
                )
            details.update(
                {
                    key: info.get(key)
                    for key in (
                        "enabled",
                        "rpc_enabled",
                        "client_id_set",
                        "tokens_present",
                        "service_running",
                        "ready",
                        "bot_enabled",
                        "bot_token_set",
                    )
                }
            )
            details["dry_run"] = False
            return FastResult(True, intent, message, ready, details=details)

        if intent == "discord_join_voice":
            outcome = discord_integration.join_voice(server, channel)
        elif intent == "discord_leave_voice":
            outcome = discord_integration.leave_voice()
        elif intent == "discord_volume":
            outcome = discord_integration.set_volume(int(percent or 0), target=target)
        elif intent == "discord_ptt":
            outcome = discord_integration.push_to_talk(bool(values.get("active")))
        elif intent == "discord_video":
            outcome = discord_integration.toggle_video()
        elif intent == "discord_screenshare":
            outcome = discord_integration.toggle_screenshare()
        elif intent == "discord_soundboard":
            outcome = discord_integration.play_soundboard(sound, guild=server)
        elif intent == "discord_send_message":
            outcome = discord_integration.send_message(
                channel, str(values.get("content", "")), guild=server
            )
        elif intent == "discord_read_messages":
            outcome = discord_integration.read_messages(channel, guild=server, limit=limit)
        elif intent == "discord_list_servers":
            outcome = discord_integration.list_servers()
        elif intent == "discord_list_channels":
            outcome = discord_integration.list_channels(server)
        elif intent == "discord_invite":
            outcome = discord_integration.create_invite(channel, guild=server)
        elif intent == "discord_delete_message":
            outcome = discord_integration.delete_last_message(channel, guild=server)
        elif intent == "discord_create_channel":
            outcome = discord_integration.create_channel(name, guild=server, kind=kind)
        else:
            return FastResult(True, intent, "Unsupported Discord action.", False)
    except Exception as exc:
        return FastResult(
            True,
            intent,
            f"Discord control failed: {_discord_error_text(exc)}",
            False,
            details=details,
        )

    for key in (
        "action",
        "group",
        "hotkey",
        "launched",
        "via",
        "state",
        "changed",
        "fallback",
        "channel_id",
        "channel_name",
        "guild_id",
        "guild_name",
        "target",
        "volume",
        "active",
        "sound_id",
        "sound_name",
        "code",
        "url",
        "messages",
        "text_channels",
        "voice_channels",
        "guilds",
        "already_left",
    ):
        if key in outcome and outcome.get(key) is not None:
            details[key] = outcome[key]
    details["dry_run"] = False
    return FastResult(
        True,
        intent,
        str(outcome.get("message", "")),
        bool(outcome.get("ok")),
        details=details,
    )


def handle(
    text: str,
    *,
    wake_word_verified: bool = False,
    wake_age_seconds: float | None = None,
    speak: Callable[[str], None] | None = None,
    dry_run: bool = False,
    script_runner: Callable | None = None,
    in_game: bool = False,
    confirm: Callable[[str], bool] | None = None,
    prompt_runner: Callable[[str], str] | None = None,
    confirmed: bool = False,
    cancel_hook: Callable[[], bool] | None = None,
) -> FastResult:
    """Route and execute one command without calling the LLM."""
    intent, values = match_intent(text)
    if not intent:
        return FastResult(handled=False)

    try:
        import access_control

        allowed, refusal = access_control.intent_allowed(intent)
    except Exception:
        # Missing/corrupt access control must not silently re-enable actions.
        allowed, refusal = False, "Access controls are unavailable; command blocked."
    if not allowed:
        return FastResult(
            True,
            intent,
            refusal,
            False,
            details={"intent": intent, "blocked": True, "access_disabled": True},
        )

    if intent == "goodnight":
        return _goodnight_result(
            text,
            wake_word_verified=wake_word_verified,
            wake_age_seconds=wake_age_seconds,
            speak=speak,
            dry_run=dry_run,
            runner=script_runner,
            cancel_hook=cancel_hook,
        )

    if intent == "cancel_shutdown":
        try:
            completed = _run_goodnight(cancel=True, dry_run=dry_run, runner=script_runner)
        except Exception as exc:
            return FastResult(
                handled=True,
                action="cancel_shutdown",
                ok=False,
                response=f"Could not cancel shutdown: {exc}",
            )
        ok = completed.returncode == 0
        output = ((completed.stdout or "") + " " + (completed.stderr or "")).lower()
        pending = "no shutdown" not in output and "not found" not in output
        return FastResult(
            handled=True,
            action="cancel_shutdown",
            ok=ok and pending,
            response=(
                "Dry run: shutdown cancellation checked."
                if dry_run
                else ("Shutdown cancelled." if ok else "There is no shutdown to cancel.")
            ),
            details={
                "dry_run": dry_run,
                "returncode": completed.returncode,
                "stdout": (completed.stdout or "").strip()[-600:],
                "stderr": (completed.stderr or "").strip()[-400:],
            },
        )

    if intent in {"local_mode", "online_mode", "big_mode", "fast_mode"}:
        if not wake_word_verified:
            return FastResult(
                True,
                "mode_rejected",
                "",
                False,
                details={"reason": "no active wake session", "intent": intent},
            )
        try:
            import llm_router

            if intent == "local_mode":
                state = llm_router.set_local_only(True)
                return FastResult(True, intent, "Local mode.", True,
                                  details={"local_only": True, "force_big": bool(state.get("force_big", False))})
            if intent == "online_mode":
                state = llm_router.set_local_only(False)
                return FastResult(True, intent, "Online mode.", True,
                                  details={"local_only": False, "force_big": bool(state.get("force_big", False))})
            if intent == "big_mode":
                llm_router.set_force_big(True)
                return FastResult(True, intent, "Big model.", True, details={"force_big": True})
            llm_router.set_force_big(False)
            return FastResult(True, intent, "Fast mode.", True, details={"force_big": False})
        except Exception as exc:
            return FastResult(True, intent, f"Could not change mode: {exc}", False)

    if intent == "list_custom_tasks":
        try:
            import task_automator

            tasks = task_automator.list_tasks()
        except Exception as exc:
            return FastResult(True, "list_custom_tasks", f"Custom tasks unavailable: {exc}", False)
        if not tasks:
            return FastResult(True, "list_custom_tasks", "No saved tasks.", details={"count": 0, "names": []})
        names = [str(t.get("name")) for t in tasks]
        shown = ", ".join(names[:6])
        suffix = f", and {len(names) - 6} more" if len(names) > 6 else ""
        return FastResult(
            True,
            "list_custom_tasks",
            f"{len(names)} saved task(s): {shown}{suffix}.",
            details={"count": len(names), "names": names},
        )

    if intent in {"save_custom_task", "run_custom_task", "delete_custom_task", "schedule_custom_task"}:
        # Saved automations and their triggers require an active wake-word
        # session (mirrors the good-night safeguard); reject silently.
        if not wake_word_verified:
            return FastResult(
                True,
                "custom_task_rejected",
                "",
                False,
                details={"reason": "no active wake session", "intent": intent},
            )
        try:
            import task_automator
        except Exception as exc:
            return FastResult(True, intent, f"Custom tasks unavailable: {exc}", False)

        if intent == "save_custom_task":
            try:
                task = task_automator.save_task(
                    values.get("name", ""),
                    steps=values.get("steps") or None,
                    trigger_phrases=values.get("trigger_phrases") or None,
                    schedule=values.get("schedule"),
                )
            except Exception as exc:
                return FastResult(True, intent, f"Could not save that task: {exc}", False)
            trigger = (task.get("trigger_phrases") or [task.get("name")])[0]
            return FastResult(
                True,
                intent,
                f"Saved task {task.get('name')}. Tier {task.get('permission_tier')}. "
                f"Say {trigger} to run it.",
                details={
                    "name": task.get("name"),
                    "slug": task.get("slug"),
                    "tier": task.get("permission_tier"),
                    "game_mode_policy": task.get("game_mode_policy"),
                    "trigger_phrases": task.get("trigger_phrases"),
                    "schedule": task.get("schedule"),
                    "scheduler_id": task.get("scheduler_id"),
                    "steps": len(task.get("steps") or []),
                },
            )

        if intent == "delete_custom_task":
            name = values.get("name", "")
            task = task_automator.get_task(name)
            if not task:
                return FastResult(True, intent, f"No saved task matched {name}.", False)
            try:
                import permissions

                decision = permissions.classify("delete_custom_task", details={"task": task.get("name")})
                readback = (
                    f"Delete saved task {task.get('name')} with "
                    f"{len(task.get('steps') or [])} step(s)?"
                )
                prompt = permissions.confirmation_prompt(decision, readback)
            except Exception:
                decision = None
                prompt = f"Delete saved task {task.get('name')}? Say yes to delete it."
            if dry_run:
                return FastResult(
                    True, intent, f"Dry run: {prompt}",
                    details={"name": task.get("name"), "tier": 2, "dry_run": True, "prompt": prompt},
                )
            approved = False
            if decision is not None:
                approved = permissions.authorize(
                    decision, confirm=confirm, readback=readback, confirmed=confirmed
                )
            elif confirmed or (confirm is not None and confirm(prompt)):
                approved = True
            if not approved:
                if confirm is None and not confirmed:
                    return FastResult(
                        True, intent, prompt, False,
                        details={"name": task.get("name"), "tier": 2, "needs_confirmation": True},
                    )
                return FastResult(True, intent, "Cancelled.", False, details={"name": task.get("name"), "tier": 2})
            removed = task_automator.delete_task(str(task.get("name")))
            return FastResult(
                True, intent, f"Deleted task {task.get('name')}.",
                bool(removed), details={"name": task.get("name"), "tier": 2},
            )

        if intent == "schedule_custom_task":
            name = values.get("name", "")
            task = task_automator.get_task(name)
            if not task:
                return FastResult(True, intent, f"No saved task matched {name}.", False)
            if not values.get("schedule"):
                return FastResult(
                    True, intent,
                    "I couldn't parse a schedule. Try: schedule task NAME every day at 9 am.",
                    False,
                )
            try:
                scheduled = task_automator.schedule_task(str(task.get("name")), values["schedule"])
            except Exception as exc:
                return FastResult(True, intent, f"Could not schedule that task: {exc}", False)
            spec = scheduled.get("schedule") or {}
            return FastResult(
                True, intent,
                f"Scheduled {task.get('name')} ({spec.get('type')} {spec.get('value')}).",
                details={
                    "name": task.get("name"),
                    "schedule": spec,
                    "scheduler_id": scheduled.get("scheduler_id"),
                    "scheduler_error": scheduled.get("scheduler_error"),
                },
            )

        # run_custom_task
        result = task_automator.execute_task(
            values.get("name", ""),
            dry_run=dry_run,
            confirm=confirm,
            confirmed=confirmed,
            in_game=in_game,
            force=bool(values.get("force")),
            prompt_runner=prompt_runner,
        )
        details = {
            "task": result.get("task"),
            "tier": result.get("tier"),
            "game_mode_policy": result.get("game_mode_policy"),
            "dry_run": dry_run,
            "steps": [
                {"type": s.get("type"), "ok": s.get("ok"), "detail": s.get("detail")}
                for s in result.get("steps", [])
            ],
        }
        if result.get("deferred"):
            details["deferred"] = True
            return FastResult(True, intent, "Blocked.", False, details=details)
        if result.get("needs_confirmation"):
            details["needs_confirmation"] = True
        return FastResult(
            True, intent, result.get("message", ""), bool(result.get("ok")), details=details
        )

    if intent == "service_restart":
        service = values.get("service", "")
        try:
            import process_manager

            outcome = process_manager.restart_service(
                service, confirmed=confirmed, confirm=confirm, dry_run=dry_run
            )
        except Exception as exc:
            return FastResult(True, intent, f"Could not restart {service}: {exc}", False)
        details = {
            "service": service,
            "tier": outcome.get("tier", 2),
            "dry_run": dry_run,
        }
        if outcome.get("needs_confirmation"):
            details["needs_confirmation"] = True
        return FastResult(
            True, intent, outcome.get("message", ""), bool(outcome.get("ok")), details=details
        )

    if intent == "create_document":
        try:
            import doc_builder

            # File generation runs on a bounded worker pool, off the
            # audio/response thread; results are awaited for the reply.
            outcome = _DOC_POOL.submit(
                doc_builder.create_from_brief, str(values.get("brief", "")), dry_run=dry_run
            ).result(timeout=180)
        except Exception as exc:
            return FastResult(True, intent, f"Document creation failed: {exc}", False)
        return FastResult(
            True,
            intent,
            outcome.get("message", ""),
            bool(outcome.get("ok")),
            details={
                "path": outcome.get("path"),
                "kind": outcome.get("kind"),
                "title": outcome.get("title"),
                "dry_run": dry_run,
            },
        )

    if intent == "screen_click":
        target = str(values.get("target", ""))
        force_click = bool(values.get("force"))
        if in_game and not force_click:
            return FastResult(
                True, intent, "Blocked.", False,
                details={"target": target, "deferred": True, "in_game": True},
            )
        try:
            import screen_click

            outcome = screen_click.click_target(
                target,
                dry_run=dry_run,
                confirm=confirm,
                confirmed=confirmed,
                force=force_click,
                in_game=in_game,
                use_vision=os.environ.get("JARVIS_SCREEN_VISION", "").strip().lower()
                not in {"0", "false", "no", "off"},
            )
        except Exception as exc:
            return FastResult(True, intent, f"Screen click failed: {exc}", False)
        details = {
            "target": target,
            "tier": outcome.get("tier", 1),
            "method": outcome.get("method", ""),
            "candidate": outcome.get("candidate"),
            "global_x": outcome.get("global_x"),
            "global_y": outcome.get("global_y"),
            "vision_model": outcome.get("vision_model"),
            "dry_run": dry_run,
        }
        if outcome.get("needs_confirmation"):
            details["needs_confirmation"] = True
        if outcome.get("blocked"):
            details["blocked"] = True
        return FastResult(
            True, intent, outcome.get("message", ""), bool(outcome.get("ok")), details=details
        )

    if intent == "gh_repo_create":
        try:
            import git_workflow

            outcome = git_workflow.create_repo(
                str(values.get("name", "")),
                confirm=confirm,
                confirmed=confirmed,
                dry_run=dry_run,
            )
        except Exception as exc:
            return FastResult(True, intent, f"GitHub repo creation failed: {exc}", False)
        details = {
            "name": outcome.get("name", values.get("name", "")),
            "path": outcome.get("path"),
            "tier": outcome.get("tier", 2),
            "dry_run": dry_run,
        }
        if outcome.get("needs_confirmation"):
            details["needs_confirmation"] = True
            details["prompt"] = outcome.get("prompt")
        return FastResult(
            True, intent, outcome.get("message", ""), bool(outcome.get("ok")), details=details
        )

    if intent == "git_push":
        try:
            import git_workflow

            repo_path = git_workflow.resolve_repo_path()
            if repo_path is None:
                return FastResult(
                    True, intent,
                    "I couldn't find a git repository. Set JARVIS_PROJECT_DIR or save the project under JarvisWorkspace/projects.",
                    False,
                )
            outcome = git_workflow.push_changes(
                repo_path, confirm=confirm, confirmed=confirmed, dry_run=dry_run
            )
        except Exception as exc:
            return FastResult(True, intent, f"Git push failed: {exc}", False)
        details = {
            "path": outcome.get("path"),
            "branch": outcome.get("branch"),
            "changed": outcome.get("changed"),
            "tier": outcome.get("tier", 2),
            "dry_run": dry_run,
        }
        if outcome.get("needs_confirmation"):
            details["needs_confirmation"] = True
            details["prompt"] = outcome.get("prompt")
        return FastResult(
            True, intent, outcome.get("message", ""), bool(outcome.get("ok")), details=details
        )

    if intent == "discord_control":
        action = str(values.get("action", ""))
        try:
            import discord_integration

            outcome = discord_integration.send_control(action, dry_run=dry_run)
        except Exception as exc:
            return FastResult(True, intent, f"Discord control failed: {exc}", False)
        details = {
            "action": outcome.get("action", action),
            "group": values.get("group", "mute"),
            "hotkey": outcome.get("hotkey"),
            "dry_run": dry_run,
        }
        if outcome.get("launched"):
            details["launched"] = True
        return FastResult(
            True, intent, outcome.get("message", ""), bool(outcome.get("ok")), details=details
        )

    if intent.startswith("discord_"):
        return _handle_discord_extended(
            intent,
            values,
            dry_run=dry_run,
            confirm=confirm,
            confirmed=confirmed,
        )

    if intent.startswith("spotify_"):
        query = str(values.get("query", "")).strip()
        percent = values.get("percent")
        if intent == "spotify_play" and not query:
            return FastResult(True, intent, "Tell me what song or artist to play on Spotify.", False)
        if intent == "spotify_volume" and not 0 <= int(percent or 0) <= 100:
            return FastResult(True, intent, "Spotify volume must be between 0 and 100.", False)
        if dry_run:
            previews = {
                "spotify_play": f"Dry run: play {query} on Spotify.",
                "spotify_pause": "Dry run: pause Spotify.",
                "spotify_resume": "Dry run: resume Spotify.",
                "spotify_next": "Dry run: skip to the next track on Spotify.",
                "spotify_previous": "Dry run: go back a track on Spotify.",
                "spotify_volume": f"Dry run: set Spotify volume to {percent}%.",
                "spotify_now_playing": "Dry run: check what is playing on Spotify.",
            }
            details: dict[str, Any] = {"dry_run": True}
            if query:
                details["query"] = query
            if percent is not None:
                details["percent"] = int(percent)
            return FastResult(True, intent, previews.get(intent, "Dry run."), details=details)
        try:
            import spotify_integration

            client = spotify_integration.SpotifyClient()
            if intent == "spotify_play":
                outcome = client.play(query)
            elif intent == "spotify_pause":
                outcome = client.pause()
            elif intent == "spotify_resume":
                outcome = client.resume()
            elif intent == "spotify_next":
                outcome = client.next_track()
            elif intent == "spotify_previous":
                outcome = client.previous_track()
            elif intent == "spotify_volume":
                outcome = client.set_volume(int(percent or 0))
            else:
                outcome = client.now_playing()
        except Exception as exc:
            message = str(exc) or "Spotify request failed."
            return FastResult(True, intent, message, False, details={"dry_run": False})
        details = {
            key: value
            for key, value in outcome.items()
            if key not in {"message", "ok", "access_token", "refresh_token"}
        }
        details["dry_run"] = False
        return FastResult(
            True, intent, str(outcome.get("message", "")), bool(outcome.get("ok", True)), details=details
        )

    if intent == "open_project":
        try:
            import ide_integration

            outcome = ide_integration.open_project(
                str(values.get("project", "")),
                ide=str(values.get("ide", "") or "") or None,
                dry_run=dry_run,
            )
        except Exception as exc:
            return FastResult(True, intent, f"Could not open project: {exc}", False)
        details = {
            key: outcome.get(key)
            for key in ("path", "ide", "ide_label", "command")
            if outcome.get(key) is not None
        }
        details["dry_run"] = dry_run
        return FastResult(
            True, intent, outcome.get("message", ""), bool(outcome.get("ok")), details=details
        )

    if intent == "open_app":
        app = values["app"]
        force_open = bool(values.get("force"))
        if in_game and not force_open:
            if dry_run:
                return FastResult(
                    True,
                    "open_app",
                    f"Dry run: open {app} (deferred in game mode).",
                    details={"app": app, "dry_run": True, "deferred": True},
                )
            return FastResult(
                True,
                "open_app",
                "Blocked.",
                False,
                details={"app": app, "deferred": True},
            )
        try:
            import process_manager

            outcome = process_manager.open_app(app, in_game=False, dry_run=dry_run)
            return FastResult(
                True,
                "open_app",
                outcome.get("message", ""),
                bool(outcome.get("ok")),
                details={"app": app, "tool": "open_app", "dry_run": dry_run},
            )
        except Exception:
            pass
        if dry_run:
            return FastResult(
                True,
                "open_app",
                f"Dry run: open {app}.",
                details={"app": app, "dry_run": True},
            )
        try:
            from openjarvis.tools.open_app import OpenAppTool

            result = OpenAppTool().execute(app=app)
        except Exception as exc:
            return FastResult(
                True, "open_app", f"Could not open {app}: {exc}", False
            )
        return FastResult(
            True,
            "open_app",
            result.content,
            bool(result.success),
            details={"app": app, "tool": "open_app"},
        )

    if intent == "close_app":
        app = values["app"]
        force = bool(values.get("force"))
        try:
            import process_manager

            outcome = process_manager.smart_close(
                app,
                force=force,
                confirmed=confirmed,
                confirm=confirm,
                dry_run=dry_run,
            )
            details = {
                "app": outcome.get("app", app),
                "force": force,
                "tier": outcome.get("tier", 2),
                "dry_run": dry_run,
                "count": outcome.get("count", 0),
                "total_ram_mb": outcome.get("total_ram_mb", 0.0),
                "processes": [m.get("exe") for m in outcome.get("matches", [])],
                "closed": outcome.get("closed", []),
                "forced": outcome.get("forced", []),
                "still_running": outcome.get("still_running", []),
            }
            if outcome.get("needs_confirmation"):
                details["needs_confirmation"] = True
            if outcome.get("blocked"):
                details["blocked"] = True
            return FastResult(
                True,
                "close_app",
                outcome.get("message", ""),
                bool(outcome.get("ok")),
                details=details,
            )
        except Exception as exc:
            # Never fall back to an ungated close: Tier 2 confirmation is
            # mandatory, so a process-manager failure fails closed.
            return FastResult(
                True, "close_app", f"Could not close {app}: {exc}", False,
                details={"app": app, "force": force, "tier": 2},
            )

    if intent == "media":
        try:
            if not dry_run:
                _press_media_key(
                    {
                        "play_pause": _VK_MEDIA_PLAY_PAUSE,
                        "next": _VK_MEDIA_NEXT,
                        "previous": _VK_MEDIA_PREV,
                    }[values["key"]]
                )
        except Exception as exc:
            return FastResult(True, "media", f"Media key failed: {exc}", False)
        return FastResult(
            True,
            "media",
            "Done." if dry_run else f"{values['label']}.",
            details={"key": values["key"], "dry_run": dry_run},
        )

    if intent == "volume_set":
        percent = values["percent"]
        if not 0 <= percent <= 100:
            return FastResult(True, "volume_set", "Volume must be between 0 and 100.", False)
        if dry_run:
            return FastResult(True, "volume_set", f"Dry run: set volume to {percent}%.", details={"percent": percent, "dry_run": True})
        try:
            actual = _set_master(percent)
        except Exception as exc:
            return FastResult(True, "volume_set", f"Volume change failed: {exc}", False)
        return FastResult(True, "volume_set", f"Volume {round(actual)}%.", details={"percent": round(actual)})

    if intent == "volume_step":
        amount = values["amount"]
        delta = amount if values["direction"] == "up" else -amount
        try:
            # _get_master returns a 0..1 scalar; _set_master takes a percent.
            target = _get_master() * 100.0 + delta
        except Exception as exc:
            return FastResult(True, "volume_step", f"Volume change failed: {exc}", False)
        target = max(0.0, min(100.0, target))
        if dry_run:
            return FastResult(True, "volume_step", f"Dry run: volume {round(target)}%.", details={"percent": round(target), "dry_run": True})
        try:
            actual = _set_master(target)
        except Exception as exc:
            return FastResult(True, "volume_step", f"Volume change failed: {exc}", False)
        return FastResult(True, "volume_step", f"Volume {round(actual)}%.", details={"percent": round(actual)})

    if intent == "mute":
        muted = values["muted"]
        if dry_run:
            return FastResult(True, "mute", f"Dry run: {'mute' if muted else 'unmute'}.", details={"muted": muted, "dry_run": True})
        try:
            _set_master_mute(muted)
        except Exception as exc:
            return FastResult(True, "mute", f"Volume change failed: {exc}", False)
        return FastResult(True, "mute", "Muted." if muted else "Unmuted.", details={"muted": muted})

    if intent == "app_mute":
        app = values["app"]
        muted = values["muted"]
        if dry_run:
            return FastResult(True, "app_mute", f"Dry run: {'mute' if muted else 'unmute'} {app}.", details={"app": app, "muted": muted, "dry_run": True})
        try:
            info = _set_app_volume(app, None, muted)
        except LookupError:
            return FastResult(True, "app_mute", f"I couldn't find an audio session for {app}.", False)
        except Exception as exc:
            return FastResult(True, "app_mute", f"Audio session change failed: {exc}", False)
        label = app if app.lower().startswith(("discord", "spotify", "steam", "opera", "whatsapp", "teams", "phone")) else info["process"]
        return FastResult(True, "app_mute", f"{'Muted' if muted else 'Unmuted'} {label}.", details=info)

    if intent == "app_volume_set":
        app = values["app"]
        percent = values["percent"]
        if not 0 <= percent <= 100:
            return FastResult(True, "app_volume_set", "Volume must be between 0 and 100.", False)
        if dry_run:
            return FastResult(True, "app_volume_set", f"Dry run: set {app} to {percent}%.", details={"app": app, "percent": percent, "dry_run": True})
        try:
            info = _set_app_volume(app, percent, None)
        except LookupError:
            return FastResult(True, "app_volume_set", f"I couldn't find an audio session for {app}.", False)
        except Exception as exc:
            return FastResult(True, "app_volume_set", f"Audio session change failed: {exc}", False)
        return FastResult(True, "app_volume_set", f"{app} volume {percent}%.", details=info)

    if intent == "app_volume_step":
        app = values["app"]
        direction = values["direction"]
        amount = values["amount"]
        try:
            sessions = _match_sessions(app)
        except Exception as exc:
            return FastResult(True, "app_volume_step", f"Audio session lookup failed: {exc}", False)
        if not sessions:
            return FastResult(True, "app_volume_step", f"I couldn't find an audio session for {app}.", False)
        current = sessions[0][1].SimpleAudioVolume.GetMasterVolume()
        target = max(0.0, min(1.0, current + (amount if direction == "up" else -amount) / 100.0))
        if dry_run:
            return FastResult(True, "app_volume_step", f"Dry run: {app} volume {round(target * 100)}%.", details={"app": app, "percent": round(target * 100), "dry_run": True})
        try:
            info = _set_app_volume(app, target * 100.0, None)
        except Exception as exc:
            return FastResult(True, "app_volume_step", f"Audio session change failed: {exc}", False)
        return FastResult(True, "app_volume_step", f"{app} volume {round(target * 100)}%.", details=info)

    if intent == "call_answer":
        if dry_run:
            return FastResult(True, "call_answer", "Dry run: answer call.", details={"dry_run": True})
        info = _invoke_call_button("answer")
        return FastResult(
            True,
            "call_answer",
            "Call answered." if info.get("ok") else f"I couldn't answer: {info.get('error', 'no call found')}.",
            bool(info.get("ok")),
            details=info,
        )

    if intent == "call_hangup":
        if dry_run:
            return FastResult(True, "call_hangup", "Dry run: hang up call.", details={"dry_run": True})
        info = _invoke_call_button("hangup")
        return FastResult(
            True,
            "call_hangup",
            "Call ended." if info.get("ok") else f"I couldn't hang up: {info.get('error', 'no call found')}.",
            bool(info.get("ok")),
            details=info,
        )

    return FastResult(False)


def _benchmark(rounds: int = 1000) -> None:
    samples = [
        "play",
        "pause",
        "next track",
        "previous song",
        "volume 40",
        "volume up 10",
        "mute",
        "unmute",
        "set volume to 65%",
        "lower discord volume by 20",
        "boost spotify",
        "answer the call",
        "hang up",
        "good night",
        "hey jarvis good night",
        "cancel shutdown",
        "open discord",
    ]
    start = time.perf_counter()
    for index in range(rounds):
        match_intent(samples[index % len(samples)])
    elapsed = time.perf_counter() - start
    print(f"{rounds} routes in {elapsed * 1000:.2f} ms ({elapsed / rounds * 1000:.3f} ms/route)")


def _main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Jarvis fast action router")
    parser.add_argument("--bench", action="store_true", help="benchmark the regex router")
    parser.add_argument("--dry-run", action="store_true", help="do not touch audio/shutdown")
    parser.add_argument("--json", action="store_true", help="JSON output")
    parser.add_argument("--wake-verified", action="store_true", help="simulate an active wake session")
    parser.add_argument("--wake-age", type=float, default=None, help="seconds since wake word")
    parser.add_argument("--in-game", action="store_true", help="simulate Game Mode")
    parser.add_argument("--yes", action="store_true", help="auto-approve Tier 2/3 confirmations (CLI only)")
    parser.add_argument("command", nargs="*", help="command text")
    args = parser.parse_args()
    if args.bench:
        _benchmark()
        return 0
    if not args.command:
        parser.print_help()
        return 2
    def _cli_confirm(prompt: str) -> bool:
        print(f"[confirm] {prompt}")
        return True

    result = handle(
        " ".join(args.command),
        wake_word_verified=args.wake_verified,
        wake_age_seconds=args.wake_age,
        dry_run=args.dry_run,
        in_game=args.in_game,
        confirm=_cli_confirm if args.yes else None,
        speak=(lambda text: print(f"[speak] {text}")),
    )
    if args.json:
        print(
            json.dumps(
                {
                    "handled": result.handled,
                    "action": result.action,
                    "response": result.response,
                    "ok": result.ok,
                    "spoken": result.spoken,
                    "wake_verified": result.wake_verified,
                    "details": result.details,
                },
                indent=2,
            )
        )
    else:
        print(result.action, "|", result.response, "| ok=", result.ok)
    return 0 if result.ok or result.handled else 1


if __name__ == "__main__":
    raise SystemExit(_main())
