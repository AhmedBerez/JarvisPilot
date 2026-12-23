"""Open local projects in the user's preferred coding IDE.

Works without extra Python packages: IDEs are located in their standard
Windows install folders (or on PATH), and launched as detached child
processes with the project folder as the argument.  The chosen default IDE,
custom executable, and projects folder live in ``integrations.json`` and are
edited from Jarvis Pilot Settings > Integrations.
"""

from __future__ import annotations

import difflib
import glob
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

CREATE_NO_WINDOW = 0x08000000

IDE_LABELS: list[tuple[str, str]] = [
    ("auto", "Auto (first installed)"),
    ("vscode", "Visual Studio Code"),
    ("cursor", "Cursor"),
    ("intellij", "IntelliJ IDEA"),
    ("pycharm", "PyCharm"),
    ("android_studio", "Android Studio"),
    ("notepadpp", "Notepad++"),
    ("custom", "Custom IDE"),
]
IDE_LABEL_BY_ID: dict[str, str] = dict(IDE_LABELS)
AUTO_ORDER = ("vscode", "cursor", "intellij", "pycharm", "android_studio", "notepadpp")

_IDE_SPOKEN_ALIASES = {
    "vs code": "vscode",
    "vscode": "vscode",
    "visual studio code": "vscode",
    "code": "vscode",
    "cursor": "cursor",
    "intellij": "intellij",
    "intellij idea": "intellij",
    "idea": "intellij",
    "pycharm": "pycharm",
    "android studio": "android_studio",
    "notepad++": "notepadpp",
    "notepad plus plus": "notepadpp",
    "notepadpp": "notepadpp",
    "custom": "custom",
    "custom ide": "custom",
}

_FALSE_VALUES = {"0", "false", "no", "off", "disabled"}


def _flag(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raw = str(value).strip().lower()
    if not raw:
        return default
    return raw not in _FALSE_VALUES


def config_home(home: str | Path | None = None) -> Path:
    if home is not None:
        return Path(home).expanduser()
    override = os.environ.get("OPENJARVIS_HOME", "").strip()
    return Path(override).expanduser() if override else Path.home() / ".openjarvis"


def read_config(home: str | Path | None = None) -> dict[str, Any]:
    path = config_home(home) / "integrations.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}
    ide = str(payload.get("default_ide") or "auto").strip()
    if ide not in IDE_LABEL_BY_ID:
        ide = "auto"
    return {
        "ide_enabled": _flag(payload.get("ide_enabled"), True),
        "default_ide": ide,
        "custom_ide_name": str(payload.get("custom_ide_name") or "").strip(),
        "custom_ide_path": str(payload.get("custom_ide_path") or "").strip(),
        "projects_dir": str(payload.get("projects_dir") or "").strip(),
    }


def normalize_ide_name(value: str) -> str:
    raw = re.sub(r"\s+", " ", str(value or "")).strip().lower()
    if raw in _IDE_SPOKEN_ALIASES:
        return _IDE_SPOKEN_ALIASES[raw]
    if raw in IDE_LABEL_BY_ID:
        return raw
    return ""


# ---------------------------------------------------------------------------
# detection
# ---------------------------------------------------------------------------


def _env(environ: dict[str, str] | None) -> dict[str, str]:
    """Merge process + supplied env with upper-case keys (Windows is case-insensitive)."""
    merged = {str(key).upper(): str(value) for key, value in os.environ.items()}
    if environ:
        merged.update({str(k).upper(): str(v) for k, v in environ.items()})
    return merged


def _expand(pattern: str, env: dict[str, str]) -> list[str]:
    def replace(match: re.Match[str]) -> str:
        name = (match.group(1) or match.group(2)).upper()
        return env.get(name, "")

    expanded = re.sub(r"%([^%]+)%|\$\{([^}]+)\}", replace, pattern)
    if "%" in expanded and expanded == pattern:
        return []
    if any(token in expanded for token in ("%%",)) and not env:
        return []
    matches = sorted(glob.glob(os.path.expandvars(expanded)), reverse=True)
    return [item for item in matches if os.path.isfile(item)]


def _which(names: tuple[str, ...], env: dict[str, str]) -> str:
    path_value = env.get("PATH", "")
    for name in names:
        found = shutil.which(name, path=path_value)
        if found and os.path.isfile(found):
            return found
    return ""


def _candidate_patterns(ide: str, env: dict[str, str]) -> list[str]:
    local = env.get("LOCALAPPDATA", "")
    pf = env.get("PROGRAMFILES", "")
    pf86 = env.get("PROGRAMFILES(X86)", "")
    if ide == "vscode":
        return [
            rf"{local}\Programs\Microsoft VS Code\Code.exe",
            rf"{pf}\Microsoft VS Code\Code.exe",
            rf"{pf86}\Microsoft VS Code\Code.exe",
        ]
    if ide == "cursor":
        return [
            rf"{local}\Programs\cursor\Cursor.exe",
            rf"{local}\Programs\Cursor\Cursor.exe",
            rf"{pf}\Cursor\Cursor.exe",
        ]
    if ide == "intellij":
        return [
            rf"{local}\Programs\IntelliJ IDEA*\bin\idea64.exe",
            rf"{local}\JetBrains\Toolbox\apps\IDEA-U\ch-0\*\bin\idea64.exe",
            rf"{pf}\JetBrains\IntelliJ IDEA*\bin\idea64.exe",
            rf"{pf86}\JetBrains\IntelliJ IDEA*\bin\idea64.exe",
        ]
    if ide == "pycharm":
        return [
            rf"{local}\Programs\PyCharm*\bin\pycharm64.exe",
            rf"{local}\JetBrains\Toolbox\apps\PC\ch-0\*\bin\pycharm64.exe",
            rf"{pf}\JetBrains\PyCharm*\bin\pycharm64.exe",
            rf"{pf86}\JetBrains\PyCharm*\bin\pycharm64.exe",
        ]
    if ide == "android_studio":
        return [
            rf"{pf}\Android\Android Studio\bin\studio64.exe",
            rf"{local}\Programs\Android Studio\bin\studio64.exe",
            rf"{local}\Android\Android Studio\bin\studio64.exe",
        ]
    if ide == "notepadpp":
        return [
            rf"{pf}\Notepad++\notepad++.exe",
            rf"{pf86}\Notepad++\notepad++.exe",
        ]
    return []


_WHICH_NAMES: dict[str, tuple[str, ...]] = {
    "vscode": ("code.cmd", "code.exe"),
    "cursor": ("cursor.cmd", "cursor.exe"),
    "intellij": ("idea64.exe", "idea.cmd"),
    "pycharm": ("pycharm64.exe", "pycharm.cmd"),
    "android_studio": ("studio64.exe",),
    "notepadpp": ("notepad++.exe",),
}


def detect_installed(environ: dict[str, str] | None = None) -> dict[str, str]:
    """Return ``{ide_id: executable_or_command_path}`` for installed IDEs."""
    env = _env(environ)
    found: dict[str, str] = {}
    for ide in AUTO_ORDER:
        candidates: list[str] = []
        for pattern in _candidate_patterns(ide, env):
            candidates.extend(_expand(pattern, env))
        if candidates:
            found[ide] = candidates[0]
            continue
        which = _which(_WHICH_NAMES.get(ide, ()), env)
        if which:
            found[ide] = which
    return found


def describe_installed(installed: dict[str, str]) -> str:
    if not installed:
        return "No supported IDEs detected in the usual install folders."
    names = [IDE_LABEL_BY_ID.get(ide, ide) for ide in AUTO_ORDER if ide in installed]
    return "Detected: " + ", ".join(names)


# ---------------------------------------------------------------------------
# projects
# ---------------------------------------------------------------------------


def projects_base(
    home: str | Path | None = None,
    *,
    config: dict[str, Any] | None = None,
    environ: dict[str, str] | None = None,
) -> Path:
    env = _env(environ)
    cfg = read_config(home) if config is None else config
    configured = str(cfg.get("projects_dir") or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    override = env.get("JARVIS_PROJECTS_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    workspace = env.get("JARVIS_WORKSPACE", "").strip()
    base = Path(workspace).expanduser() if workspace else Path.home() / "JarvisWorkspace"
    return (base / "projects").resolve()


def _normalize_project_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def list_projects(base: Path) -> list[Path]:
    try:
        return sorted(
            (entry for entry in base.iterdir() if entry.is_dir() and not entry.name.startswith(".")),
            key=lambda item: item.name.lower(),
        )
    except OSError:
        return []


def find_project(name: str, base: Path) -> Path | None:
    """Find a project folder by case-insensitive name, prefix, or close match."""
    wanted = _normalize_project_name(name)
    if not wanted:
        return None
    projects = list_projects(base)
    scored: list[tuple[float, int, Path]] = []
    for project in projects:
        candidate = _normalize_project_name(project.name)
        if not candidate:
            continue
        if candidate == wanted:
            scored.append((0.0, 0, project))
        elif candidate.startswith(wanted) or wanted.startswith(candidate):
            scored.append((1.0 + abs(len(candidate) - len(wanted)) * 0.01, 0, project))
        elif wanted in candidate or candidate in wanted:
            scored.append((2.0 + abs(len(candidate) - len(wanted)) * 0.01, 0, project))
        else:
            ratio = difflib.SequenceMatcher(None, wanted, candidate).ratio()
            if ratio >= 0.72:
                scored.append((3.0 - ratio, 0, project))
    if not scored:
        return None
    scored.sort(key=lambda item: (item[0], len(item[2].name)))
    return scored[0][2]


def _is_script(path: str) -> bool:
    return path.lower().endswith((".cmd", ".bat"))


_CMD_UNSAFE = re.compile(r'[&|<>^%!"\r\n]')


def _launch(command: list[str], cwd: str) -> None:
    if _is_script(command[0]):
        # cmd.exe re-parses its command line, so reject every metacharacter
        # and pass one safely quoted command string instead of a list.
        if not command or any(_CMD_UNSAFE.search(part) for part in command):
            raise ValueError("Unsafe characters in batch launcher command.")
        quoted = " ".join(f'"{part}"' for part in command)
        subprocess.Popen(
            f'cmd.exe /d /s /c "{quoted}"',
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=CREATE_NO_WINDOW,
        )
        return
    subprocess.Popen(
        command,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )


def _resolve_command(
    ide: str,
    *,
    installed: dict[str, str],
    config: dict[str, Any],
) -> tuple[str, str, str]:
    """Return ``(ide_id, label, command_path)`` or raise ValueError."""
    def label_for(key: str) -> str:
        if key == "custom":
            return str(config.get("custom_ide_name") or "").strip() or "Custom IDE"
        return IDE_LABEL_BY_ID.get(key, key)

    if ide == "auto":
        for candidate in AUTO_ORDER:
            if installed.get(candidate):
                return candidate, label_for(candidate), installed[candidate]
        raise ValueError(
            "No supported coding IDE was found. Install VS Code (or another supported IDE), "
            "or choose your IDE under Jarvis Pilot Settings > Integrations."
        )
    if ide == "custom":
        custom = str(config.get("custom_ide_path") or "").strip()
        if not custom or not Path(custom).is_file():
            raise ValueError(
                "The custom IDE executable was not found. Set its path in Jarvis Pilot "
                "Settings under Integrations."
            )
        return "custom", label_for("custom"), custom
    if ide not in IDE_LABEL_BY_ID:
        raise ValueError("That coding IDE is not recognised.")
    path = installed.get(ide, "")
    if not path:
        raise ValueError(
            f"{label_for(ide)} was not found. Install it, choose another IDE, "
            "or set a custom IDE in Jarvis Pilot Settings under Integrations."
        )
    return ide, label_for(ide), path


def open_project(
    project: str = "",
    *,
    ide: str | None = None,
    dry_run: bool = False,
    home: str | Path | None = None,
    installed: dict[str, str] | None = None,
    launcher: Callable[[list[str], str], Any] | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Open a project folder (or the projects root) in the selected IDE."""
    cfg = read_config(home) if config is None else dict(config)
    if not cfg.get("ide_enabled", True):
        return {
            "ok": False,
            "message": "Coding IDE commands are turned off in Jarvis Pilot Settings under Integrations.",
        }
    base = projects_base(home, config=cfg)
    requested = re.sub(r"\s+", " ", str(project or "")).strip()
    if requested and re.search(r"[\\/]|\.\.", requested):
        return {
            "ok": False,
            "message": "Project names cannot contain folder paths. Put projects inside the projects folder.",
        }
    if requested:
        if not base.is_dir():
            return {
                "ok": False,
                "message": f"The projects folder does not exist yet: {base}",
            }
        target = find_project(requested, base)
        if target is None:
            available = [item.name for item in list_projects(base)][:8]
            hint = (
                "Available projects: " + ", ".join(available) + "."
                if available
                else "No project folders were found there yet."
            )
            return {
                "ok": False,
                "message": f"I couldn't find a project called '{requested}' in {base}. {hint}",
            }
    else:
        target = base
        if not target.is_dir():
            return {
                "ok": False,
                "message": f"The projects folder does not exist yet: {base}",
            }

    wanted = normalize_ide_name(ide) if ide else str(cfg.get("default_ide") or "auto")
    if not wanted:
        return {"ok": False, "message": f"I don't recognise the IDE '{ide}'."}
    found = installed if installed is not None else detect_installed()
    try:
        chosen, label, executable = _resolve_command(wanted, installed=found, config=cfg)
    except ValueError as exc:
        return {"ok": False, "message": str(exc)}

    command = [executable, str(target)]
    shown_name = target.name or str(target)
    action = f"open {shown_name} in {label}"
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "message": f"Dry run: {action}.",
            "path": str(target),
            "ide": chosen,
            "ide_label": label,
            "command": command,
        }
    runner = launcher or _launch
    try:
        runner(command, str(target))
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "message": f"Could not open {label}: {exc}",
            "path": str(target),
            "ide": chosen,
            "ide_label": label,
        }
    return {
        "ok": True,
        "message": f"Opened {shown_name} in {label}.",
        "path": str(target),
        "ide": chosen,
        "ide_label": label,
        "command": command,
    }


__all__ = [
    "AUTO_ORDER",
    "IDE_LABELS",
    "IDE_LABEL_BY_ID",
    "describe_installed",
    "detect_installed",
    "find_project",
    "list_projects",
    "normalize_ide_name",
    "open_project",
    "projects_base",
    "read_config",
]
