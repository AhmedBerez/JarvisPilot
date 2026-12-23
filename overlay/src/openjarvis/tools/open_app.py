# Added for Jarvis Pilot (2026) from OpenJarvis
# https://github.com/open-jarvis/OpenJarvis (Apache-2.0).
# Changes: new open_app tool with fuzzy app matching.
"""Open or close installed Windows applications by name.

Spoken aliases and process names live in ``~/.openjarvis/apps.json`` and are
merged over a small built-in catalog. Apps not in the catalog still resolve
through the Start menu.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.tools._stubs import BaseTool, ToolSpec

_CREATE_NO_WINDOW = 0x08000000
_APP_CACHE: list[tuple[str, str]] | None = None
_LAST_APP: str | None = None

_BLOCKED_PROCESSES = {
    "explorer.exe",
    "dwm.exe",
    "csrss.exe",
    "winlogon.exe",
    "services.exe",
    "lsass.exe",
    "svchost.exe",
    "smss.exe",
    "wininit.exe",
    "fontdrvhost.exe",
    "sihost.exe",
    "taskhostw.exe",
    "ctfmon.exe",
    "runtimebroker.exe",
    "shellexperiencehost.exe",
    "startmenuexperiencehost.exe",
    "searchhost.exe",
    "python.exe",
    "pythonw.exe",
    "ollama.exe",
    "ollama app.exe",
}

_DEFAULT_CATALOG: dict[str, dict[str, Any]] = {
    "WhatsApp": {
        "aliases": ["whatsapp", "whats app", "what's up", "wa", "wapp"],
        "processes": ["WhatsApp.Root.exe", "WhatsApp.exe"],
        "force_ok": True,
    },
    "Discord": {
        "aliases": ["discord", "dis", "dc"],
        "processes": ["Discord.exe", "DiscordSystemHelper.exe"],
        "force_ok": True,
    },
    "Visual Studio Code": {
        "aliases": ["visual studio code", "vs code", "vscode", "code", "vs"],
        "processes": ["Code.exe", "Code - Insiders.exe"],
    },
    "Spotify": {
        "aliases": ["spotify", "spot", "music"],
        "processes": ["Spotify.exe"],
        "force_ok": True,
    },
    "Steam": {
        "aliases": ["steam"],
        "processes": ["steam.exe", "steamwebhelper.exe"],
        "force_ok": True,
    },
    "Opera GX Browser": {
        "aliases": ["opera", "opera gx", "gx", "browser", "web browser"],
        "processes": ["opera.exe"],
    },
    "Notepad++": {
        "aliases": ["notepad++", "notepad plus plus", "npp"],
        "processes": ["notepad++.exe"],
    },
    "Notepad": {
        "aliases": ["notepad", "bloc-notes", "bloc notes"],
        "match": ["Bloc-notes", "Notepad"],
        "processes": ["notepad.exe"],
    },
    "Calculator": {
        "aliases": ["calculator", "calc", "calculatrice"],
        "match": ["Calculatrice", "Calculator"],
        "processes": ["CalculatorApp.exe", "Calculator.exe"],
    },
    "Settings": {
        "aliases": ["settings", "parametres", "paramètres"],
        "processes": ["SystemSettings.exe"],
    },
    "Terminal": {
        "aliases": ["terminal", "windows terminal", "wt"],
        "processes": ["WindowsTerminal.exe"],
    },
    "Task Manager": {
        "aliases": ["task manager", "taskmgr"],
        "processes": ["Taskmgr.exe"],
    },
    "Command Prompt": {
        "aliases": ["command prompt", "cmd", "command line"],
        "processes": ["cmd.exe"],
    },
    "File Explorer": {
        "aliases": ["file explorer", "files", "explorer", "file manager"],
        "processes": ["explorer.exe"],
        "blocked": True,
        "blocked_reason": "closing File Explorer would close the Windows shell",
    },
    "OBS Studio": {
        "aliases": ["obs", "obs studio"],
        "processes": ["obs64.exe", "obs32.exe"],
    },
    "VLC media player": {
        "aliases": ["vlc", "video player"],
        "processes": ["vlc.exe"],
    },
    "Zoom Workplace": {
        "aliases": ["zoom"],
        "processes": ["Zoom.exe"],
    },
    "Ollama": {
        "aliases": ["ollama"],
        "processes": ["ollama.exe", "ollama app.exe"],
        "blocked": True,
        "blocked_reason": "I need Ollama to answer you",
    },
    "Python": {
        "aliases": ["python", "jarvis"],
        "processes": ["python.exe", "pythonw.exe"],
        "blocked": True,
        "blocked_reason": "Jarvis runs on Python",
    },
}

_PRONOUN_WORDS = {
    "it",
    "that",
    "this",
    "app",
    "same app",
    "same one",
    "that app",
    "this app",
}


def _normalize(value: str) -> str:
    return re.sub(r"[^a-z0-9+]+", "", str(value).lower())


def _as_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _catalog_path() -> Path:
    home = os.environ.get("OPENJARVIS_HOME", "").strip()
    base = Path(home) if home else Path.home() / ".openjarvis"
    return base / "apps.json"


def _load_catalog() -> dict[str, dict[str, Any]]:
    catalog = {name: dict(data) for name, data in _DEFAULT_CATALOG.items()}
    path = _catalog_path()
    try:
        if path.is_file():
            payload = json.loads(path.read_text(encoding="utf-8"))
            apps = payload.get("apps", payload) if isinstance(payload, dict) else {}
            if isinstance(apps, dict):
                for name, data in apps.items():
                    if not isinstance(name, str) or name.startswith("_"):
                        continue
                    if not isinstance(data, dict):
                        continue
                    merged = dict(catalog.get(name, {}))
                    merged.update(data)
                    catalog[name] = merged
    except Exception:
        pass
    return catalog


def _catalog_match(query: str) -> tuple[str, dict[str, Any]] | None:
    wanted = _normalize(query)
    if not wanted:
        return None
    catalog = _load_catalog()
    for name, data in catalog.items():
        if _normalize(name) == wanted:
            return name, data
    for name, data in catalog.items():
        aliases = _as_list(data.get("aliases"))
        if any(_normalize(item) == wanted for item in aliases):
            return name, data

    best: tuple[int, str, dict[str, Any]] | None = None
    for name, data in catalog.items():
        for alias in [name, *_as_list(data.get("aliases"))]:
            normalized = _normalize(alias)
            if len(normalized) < 3:
                continue
            if (
                normalized.startswith(wanted)
                or wanted.startswith(normalized)
                or normalized in wanted
                or wanted in normalized
            ):
                score = abs(len(normalized) - len(wanted))
                if best is None or score < best[0]:
                    best = (score, name, data)
    if best is not None:
        return best[1], best[2]
    return None


def _collect_apps() -> list[tuple[str, str]]:
    global _APP_CACHE
    if _APP_CACHE is not None:
        return _APP_CACHE

    apps: list[tuple[str, str]] = []
    if os.name == "nt":
        try:
            completed = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress",
                ],
                capture_output=True,
                text=True,
                timeout=15,
                creationflags=_CREATE_NO_WINDOW,
            )
            payload = json.loads(completed.stdout or "[]")
            if isinstance(payload, dict):
                payload = [payload]
            for item in payload:
                name = str(item.get("Name", "")).strip()
                appid = str(item.get("AppID", "")).strip()
                if not name or not appid:
                    continue
                if appid.lower().startswith(("http://", "https://")):
                    continue
                apps.append((name, appid))
        except Exception:
            pass

        roots = (
            Path(os.environ.get("APPDATA", ""))
            / "Microsoft"
            / "Windows"
            / "Start Menu"
            / "Programs",
            Path(os.environ.get("PROGRAMDATA", ""))
            / "Microsoft"
            / "Windows"
            / "Start Menu"
            / "Programs",
        )
        for root in roots:
            try:
                for shortcut in root.rglob("*.lnk"):
                    apps.append((shortcut.stem, str(shortcut)))
            except OSError:
                continue

    _APP_CACHE = apps
    return apps


def _find_installed(names: list[str]) -> tuple[str, str] | None:
    wanted = [(_normalize(name), name) for name in names if str(name).strip()]
    if not wanted:
        return None
    apps = _collect_apps()

    for normalized, _original in wanted:
        for name, target in apps:
            if _normalize(name) == normalized:
                return name, target

    candidates: list[tuple[int, str, str]] = []
    for normalized, _original in wanted:
        for name, target in apps:
            if _normalize(name).startswith(normalized):
                candidates.append((len(name) - len(normalized), name, target))
    if candidates:
        candidates.sort(key=lambda item: item[0])
        return candidates[0][1], candidates[0][2]

    candidates = []
    for normalized, _original in wanted:
        if len(normalized) < 3:
            continue
        for name, target in apps:
            if normalized in _normalize(name):
                candidates.append((len(name) - len(normalized), name, target))
    if candidates:
        candidates.sort(key=lambda item: item[0])
        return candidates[0][1], candidates[0][2]
    return None


def _pronoun_key(query: str) -> str:
    value = str(query or "").lower().strip().strip(".!?")
    value = re.sub(r"\bplease\b", " ", value)
    value = re.sub(
        r"^(?:open|launch|start|run|close|quit|exit|kill|stop)\s+", "", value
    )
    value = re.sub(r"^the\s+", "", value)
    return re.sub(r"\s+", " ", value).strip()


def _is_pronoun(query: str) -> bool:
    return _pronoun_key(query) in _PRONOUN_WORDS


def _expand_pronoun(query: str) -> str:
    if _is_pronoun(query) and _LAST_APP is not None:
        return _LAST_APP
    return str(query or "").strip()


def _set_last_app(name: str) -> None:
    global _LAST_APP
    _LAST_APP = name


def _process_from_target(target: str) -> str | None:
    cleaned = str(target or "").replace("\\", "/")
    if cleaned.lower().endswith(".exe"):
        return Path(cleaned).name
    return None


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        key = str(item).strip().lower()
        if key and key not in seen:
            seen.add(key)
            result.append(str(item).strip())
    return result


def _resolve(query: str) -> dict[str, Any] | None:
    if not str(query or "").strip():
        return None
    resolved = _expand_pronoun(query)

    match = _catalog_match(resolved)
    if match is not None:
        name, data = match
        installed = _find_installed([name, *_as_list(data.get("match"))])
        target = installed[1] if installed is not None else data.get("target")
        processes = _as_list(data.get("processes"))
        if installed is not None:
            derived = _process_from_target(installed[1])
            if derived:
                processes.append(derived)
        return {
            "name": name,
            "display": installed[0] if installed is not None else name,
            "target": str(target) if target else None,
            "processes": _dedupe(processes),
            "blocked": bool(data.get("blocked")),
            "blocked_reason": str(data.get("blocked_reason", "")),
            "force_ok": bool(data.get("force_ok")),
            "installed": installed is not None,
        }

    installed = _find_installed([resolved])
    if installed is None:
        return None
    name, target = installed
    processes: list[str] = []
    derived = _process_from_target(target)
    if derived:
        processes.append(derived)
    return {
        "name": name,
        "display": name,
        "target": target,
        "processes": _dedupe(processes),
        "blocked": False,
        "blocked_reason": "",
        "installed": True,
    }


def _running_processes() -> dict[str, str]:
    processes: dict[str, str] = {}
    try:
        completed = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=_CREATE_NO_WINDOW,
        )
        for row in csv.reader(io.StringIO(completed.stdout)):
            if row and row[0].lower().endswith(".exe"):
                processes[row[0].lower()] = row[0]
    except Exception:
        pass
    return processes


def _match_processes(
    resolution: dict[str, Any], running: dict[str, str]
) -> list[str]:
    matched: list[str] = []
    for process in resolution["processes"]:
        key = Path(str(process).replace("\\", "/")).name.lower()
        if key in running:
            matched.append(running[key])
    if matched:
        return _dedupe(matched)

    display = _normalize(resolution["display"])
    if len(display) < 3:
        return []
    for key, actual in running.items():
        stem = _normalize(Path(key).stem)
        if len(stem) >= 3 and (stem in display or display in stem):
            matched.append(actual)
    return _dedupe(matched)


def _launch(target: str) -> None:
    if target.lower().endswith(".lnk") or re.match(r"^[A-Za-z]:[\\/]", target):
        os.startfile(target)  # type: ignore[attr-defined]
        return
    subprocess.Popen(
        ["explorer.exe", f"shell:AppsFolder\\{target}"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )


@ToolRegistry.register("open_app")
class OpenAppTool(BaseTool):
    """Open an installed Windows application by name."""

    tool_id = "open_app"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="open_app",
            description=(
                "Open or launch an installed Windows application by name. "
                "Supports spoken short names such as 'vs code', 'dis', 'wa', "
                "'spot', 'gx', and 'npp'. Use close_app to close an app."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "app": {
                        "type": "string",
                        "description": (
                            "Installed app name or short name, e.g. 'vs code', "
                            "'discord', 'whatsapp', 'spot', or 'npp'."
                        ),
                    },
                },
                "required": ["app"],
            },
            category="system",
            cost_estimate=0.0,
            latency_estimate=0.5,
            requires_confirmation=False,
            timeout_seconds=30.0,
        )

    def execute(self, **params: Any) -> ToolResult:
        query = str(params.get("app", "")).strip()
        if not query:
            return ToolResult(
                tool_name="open_app",
                content="No app name was provided.",
                success=False,
            )
        if _is_pronoun(query) and _LAST_APP is None:
            return ToolResult(
                tool_name="open_app",
                content="Which app should I open?",
                success=False,
            )

        resolution = _resolve(query)
        if resolution is None:
            return ToolResult(
                tool_name="open_app",
                content=f"No installed app matched '{query}'.",
                success=False,
            )
        if not resolution["target"]:
            return ToolResult(
                tool_name="open_app",
                content=(
                    f"I found {resolution['name']} in the catalog, but it is "
                    "not installed."
                ),
                success=False,
            )
        try:
            _launch(resolution["target"])
        except OSError as exc:
            return ToolResult(
                tool_name="open_app",
                content=f"Could not launch {resolution['name']}: {exc}",
                success=False,
            )
        _set_last_app(resolution["name"])
        return ToolResult(
            tool_name="open_app",
            content=f"Opened {resolution['name']}.",
            success=True,
        )


@ToolRegistry.register("close_app")
class CloseAppTool(BaseTool):
    """Close a running Windows application by name."""

    tool_id = "close_app"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="close_app",
            description=(
                "Close a running Windows application by name. Supports short "
                "names such as 'vs code', 'dis', 'wa', 'spot', 'gx', and "
                "'npp'. Use this whenever the user asks to close or quit an "
                "app. If the user says 'close it' or 'close that', pass 'it' "
                "to close the app from the previous turn. By default it asks "
                "the app to close so unsaved work can prompt normally. Only "
                "set force to true if the user confirms they want to discard "
                "unsaved work or the app is not responding."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "app": {
                        "type": "string",
                        "description": (
                            "App name, short name, or 'it' for the app from "
                            "the previous turn."
                        ),
                    },
                    "force": {
                        "type": "boolean",
                        "description": (
                            "Force-kill the app instead of asking it to close "
                            "normally. Only use after the user confirms."
                        ),
                    },
                },
                "required": ["app"],
            },
            category="system",
            cost_estimate=0.0,
            latency_estimate=0.3,
            requires_confirmation=False,
            timeout_seconds=30.0,
        )

    def execute(self, **params: Any) -> ToolResult:
        query = str(params.get("app", "")).strip()
        if not query:
            return ToolResult(
                tool_name="close_app",
                content="No app name was provided.",
                success=False,
            )
        if _is_pronoun(query) and _LAST_APP is None:
            return ToolResult(
                tool_name="close_app",
                content="Which app should I close?",
                success=False,
            )

        resolution = _resolve(query)
        if resolution is None:
            return ToolResult(
                tool_name="close_app",
                content=f"No installed app matched '{query}'.",
                success=False,
            )
        name = resolution["name"]
        if resolution["blocked"]:
            reason = resolution["blocked_reason"] or "it is protected"
            return ToolResult(
                tool_name="close_app",
                content=f"I won't close {name}: {reason}.",
                success=False,
            )

        running = _running_processes()
        matched = _match_processes(resolution, running)
        if not matched:
            _set_last_app(name)
            return ToolResult(
                tool_name="close_app",
                content=f"{name} is not running.",
                success=True,
            )

        protected = [
            process
            for process in matched
            if process.lower() in _BLOCKED_PROCESSES
        ]
        targets = [
            process
            for process in matched
            if process.lower() not in _BLOCKED_PROCESSES
        ]
        if not targets:
            return ToolResult(
                tool_name="close_app",
                content=f"I won't close {name}: it is a protected process.",
                success=False,
            )

        failures: list[str] = []
        for process in targets:
            try:
                completed = subprocess.run(
                    ["taskkill", "/IM", process],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    creationflags=_CREATE_NO_WINDOW,
                )
            except Exception:
                failures.append(process)
                continue
            if completed.returncode != 0:
                failures.append(process)

        time.sleep(1.0)
        remaining = _running_processes()
        still_running = [
            process for process in targets if process.lower() in remaining
        ]
        force = bool(params.get("force", False))
        auto_force = bool(resolution.get("force_ok"))
        if still_running and (force or auto_force):
            force = True
            for process in still_running:
                try:
                    subprocess.run(
                        ["taskkill", "/IM", process, "/F"],
                        capture_output=True,
                        text=True,
                        timeout=15,
                        creationflags=_CREATE_NO_WINDOW,
                    )
                except Exception:
                    pass
            time.sleep(0.4)
            remaining = _running_processes()
            still_running = [
                process for process in still_running
                if process.lower() in remaining
            ]

        _set_last_app(name)
        if still_running:
            names = ", ".join(still_running)
            if force:
                return ToolResult(
                    tool_name="close_app",
                    content=(
                        f"I could not close {name}; still running: {names}."
                    ),
                    success=False,
                )
            return ToolResult(
                tool_name="close_app",
                content=(
                    f"{name} is still running. Should I force close it? "
                    "Any unsaved changes would be lost."
                ),
                success=False,
            )
        if failures and not force:
            # taskkill can report an error simply because the app had already
            # exited by the time it ran; the process check above is authoritative.
            failures = []
        note = ""
        if protected:
            note = (
                " Left protected process(es) running: "
                f"{', '.join(protected)}."
            )
        how = "Force-closed" if force else "Closed"
        return ToolResult(
            tool_name="close_app",
            content=f"{how} {name}.{note}",
            success=True,
        )


__all__ = ["OpenAppTool", "CloseAppTool"]
