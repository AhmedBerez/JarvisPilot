"""User-configurable capability switches (Settings > Access).

Each switch maps to a per-user environment variable read by the wake worker,
fast-action router, and agent tool builder.  A missing variable means
"enabled", so existing installations keep their full capabilities until the
user turns something off in the settings app, and an uninstaller can remove
all overrides to restore the defaults.

This module is standard-library only.
"""

from __future__ import annotations

import os
from typing import Iterable, Mapping

FALSE_VALUES = {"0", "false", "no", "off", "disabled"}

CAPABILITY_ENV: dict[str, str] = {
    "shell": "JARVIS_ACCESS_SHELL",
    "files": "JARVIS_ACCESS_FILES",
    "apps": "JARVIS_ACCESS_APPS",
    "screen": "JARVIS_ACCESS_SCREEN",
    "web": "JARVIS_ACCESS_WEB",
    "power": "JARVIS_ACCESS_POWER",
    "integrations": "JARVIS_ACCESS_INTEGRATIONS",
}

CAPABILITY_LABELS: dict[str, str] = {
    "shell": "Shell and coding tools",
    "files": "File and document access",
    "apps": "App control",
    "screen": "Screen and browser control",
    "web": "Web search",
    "power": "Power controls",
    "integrations": "Integration commands (Spotify, Discord, IDEs)",
}

# Agent tool name -> capability.  Tools not listed here stay available.
TOOL_CAPABILITIES: dict[str, str] = {
    "shell_exec": "shell",
    "code_interpreter": "shell",
    "file_read": "files",
    "file_write": "files",
    "apply_patch": "files",
    "create_document": "files",
    "custom_task": "files",
    "open_app": "apps",
    "close_app": "apps",
    "open_in_opera": "apps",
    "screen_click": "screen",
    "browser_navigate": "screen",
    "browser_click": "screen",
    "browser_type": "screen",
    "browser_screenshot": "screen",
    "browser_extract": "screen",
    "browser_axtree": "screen",
    "web_search": "web",
}

# Fast-action intent -> capability.
INTENT_CAPABILITIES: dict[str, str] = {
    "open_app": "apps",
    "close_app": "apps",
    "screen_click": "screen",
    "create_document": "files",
    "service_restart": "power",
    "gh_repo_create": "files",
    "git_push": "files",
    "goodnight": "power",
    "spotify_play": "integrations",
    "spotify_pause": "integrations",
    "spotify_resume": "integrations",
    "spotify_next": "integrations",
    "spotify_previous": "integrations",
    "spotify_now_playing": "integrations",
    "spotify_volume": "integrations",
    "discord_control": "integrations",
    "discord_join_voice": "integrations",
    "discord_leave_voice": "integrations",
    "discord_volume": "integrations",
    "discord_ptt": "integrations",
    "discord_video": "integrations",
    "discord_screenshare": "integrations",
    "discord_soundboard": "integrations",
    "discord_send_message": "integrations",
    "discord_read_messages": "integrations",
    "discord_list_servers": "integrations",
    "discord_list_channels": "integrations",
    "discord_invite": "integrations",
    "discord_delete_message": "integrations",
    "discord_status": "integrations",
    "discord_create_channel": "integrations",
    "save_custom_task": "files",
    "run_custom_task": "files",
    "delete_custom_task": "files",
    "schedule_custom_task": "files",
    "list_custom_tasks": "files",
    "open_project": "integrations",
}


def capability_enabled(capability: str, environ: Mapping[str, str] | None = None) -> bool:
    """True unless the matching environment variable is explicitly off."""
    env = os.environ if environ is None else environ
    name = CAPABILITY_ENV.get(capability)
    if not name:
        return True
    raw = str(env.get(name, "") or "").strip().lower()
    if not raw:
        return True
    return raw not in FALSE_VALUES


def tool_capability(tool_name: str) -> str | None:
    name = str(tool_name or "").strip()
    if name in TOOL_CAPABILITIES:
        return TOOL_CAPABILITIES[name]
    if name.startswith("browser_"):
        return "screen"
    return None


def filter_tool_names(
    names: Iterable[str], environ: Mapping[str, str] | None = None
) -> list[str]:
    """Keep only the tool names allowed by the current access switches."""
    kept: list[str] = []
    for raw in names:
        name = str(raw).strip()
        if not name:
            continue
        capability = tool_capability(name)
        if capability is None or capability_enabled(capability, environ):
            kept.append(name)
    return kept


def intent_capability(intent: str) -> str | None:
    return INTENT_CAPABILITIES.get(str(intent or "").strip())


def intent_allowed(
    intent: str, environ: Mapping[str, str] | None = None
) -> tuple[bool, str]:
    """Return ``(allowed, refusal_message)`` for a fast-action intent."""
    capability = intent_capability(intent)
    if capability is None or capability_enabled(capability, environ):
        return True, ""
    label = CAPABILITY_LABELS.get(capability, capability)
    return False, f"{label} is turned off in Jarvis Pilot Settings under Access."


__all__ = [
    "CAPABILITY_ENV",
    "CAPABILITY_LABELS",
    "FALSE_VALUES",
    "INTENT_CAPABILITIES",
    "TOOL_CAPABILITIES",
    "capability_enabled",
    "filter_tool_names",
    "intent_allowed",
    "intent_capability",
    "tool_capability",
]
