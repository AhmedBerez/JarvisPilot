"""Smart app & task-manager control for Jarvis Phase 2.

Resolution matches natural spoken names against the app catalog
(``~/.openjarvis/apps.json``), executable names, window titles, and frozen
(hung) windows.  A hardcoded blocklist of critical OS processes can never be
closed or killed.  Closes try a graceful ``WM_CLOSE`` (the Win32 equivalent
of ``CloseMainWindow()``) first and only force-kill when the user requested
force, the window is hung, or the catalog marks the tray app ``force_ok`` —
always behind a Tier-2 confirmation that reads back the exact matched
processes and RAM usage.
"""

from __future__ import annotations

import argparse
import ctypes
import difflib
import json
import os
import re
import time
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import psutil

import permissions

# Hardcoded: these can never be closed/killed by Jarvis, confirmed or not.
PROTECTED_PROCESSES = frozenset(
    {
        "system",
        "csrss.exe",
        "wininit.exe",
        "winlogon.exe",
        "lsass.exe",
        "svchost.exe",
        "dwm.exe",
        "services.exe",
        "smss.exe",
        "audiodg.exe",
        "fontdrvhost.exe",
    }
)

_CREATE_NO_WINDOW = 0x08000000
_WM_CLOSE = 0x0010
_FROZEN_PHRASES = frozenset(
    {
        "frozen app",
        "frozen window",
        "hung app",
        "hung window",
        "not responding app",
        "unresponsive app",
        "app is frozen",
        "frozen",
    }
)
_PRONOUNS = {"it", "that", "this", "the app", "that app", "this app"}
_LAST_APP: str | None = None

_FALLBACK_CATALOG: dict[str, dict[str, Any]] = {
    "WhatsApp": {"aliases": ["whatsapp", "whats app", "wa"], "processes": ["WhatsApp.Root.exe", "WhatsApp.exe"], "force_ok": True},
    "Discord": {"aliases": ["discord", "dis", "dc"], "processes": ["Discord.exe"], "force_ok": True},
    "Spotify": {"aliases": ["spotify", "spot"], "processes": ["Spotify.exe"], "force_ok": True},
    "Steam": {"aliases": ["steam"], "processes": ["steam.exe", "steamwebhelper.exe"], "force_ok": True},
    "Opera GX Browser": {"aliases": ["opera", "opera gx", "browser"], "processes": ["opera.exe"]},
    "Google Chrome": {"aliases": ["chrome", "google chrome"], "processes": ["chrome.exe"]},
    "Mozilla Firefox": {"aliases": ["firefox"], "processes": ["firefox.exe"]},
    "Microsoft Edge": {"aliases": ["edge"], "processes": ["msedge.exe"]},
    "Visual Studio Code": {"aliases": ["vs code", "vscode", "code"], "processes": ["Code.exe"]},
    "Notepad": {"aliases": ["notepad"], "processes": ["notepad.exe"]},
    "File Explorer": {"aliases": ["explorer", "file explorer"], "processes": ["explorer.exe"], "blocked": True, "blocked_reason": "closing File Explorer would close the Windows shell"},
    "Ollama": {"aliases": ["ollama"], "processes": ["ollama.exe", "ollama app.exe"], "blocked": True, "blocked_reason": "I need Ollama to answer you"},
}


def _normalize(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _exe_name(value: str) -> str:
    return str(value or "").replace("\\", "/").rsplit("/", 1)[-1].lower()


def is_protected(name: str) -> bool:
    """True for the absolute blocklist (normalized exe / 'System')."""
    return _exe_name(str(name)) in PROTECTED_PROCESSES or str(name).strip().lower() == "system"


def _catalog_path() -> Path:
    home = os.environ.get("OPENJARVIS_HOME", "").strip()
    base = Path(home) if home else Path.home() / ".openjarvis"
    return base / "apps.json"


_CATALOG_CACHE: tuple[str, int, dict[str, dict[str, Any]]] | None = None


def _load_catalog() -> dict[str, dict[str, Any]]:
    global _CATALOG_CACHE
    path = _catalog_path()
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        mtime = -1
    cache_key = str(path)
    if _CATALOG_CACHE is not None and _CATALOG_CACHE[0] == cache_key and _CATALOG_CACHE[1] == mtime:
        return {name: dict(data) for name, data in _CATALOG_CACHE[2].items()}
    catalog = {name: dict(data) for name, data in _FALLBACK_CATALOG.items()}
    if mtime >= 0:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            apps = payload.get("apps", payload) if isinstance(payload, dict) else {}
            if isinstance(apps, dict):
                for name, data in apps.items():
                    if not isinstance(name, str) or name.startswith("_") or not isinstance(data, dict):
                        continue
                    merged = dict(catalog.get(name, {}))
                    merged.update(data)
                    catalog[name] = merged
        except Exception:
            pass
    _CATALOG_CACHE = (cache_key, mtime, {name: dict(data) for name, data in catalog.items()})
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
        for alias in data.get("aliases") or []:
            if _normalize(str(alias)) == wanted:
                return name, data
    best: tuple[int, str, dict[str, Any]] | None = None
    for name, data in catalog.items():
        for alias in [name, *[str(a) for a in (data.get("aliases") or [])]]:
            normalized = _normalize(alias)
            if len(normalized) < 3:
                continue
            contained = normalized in wanted or wanted in normalized
            expands = normalized.startswith(wanted) or wanted.startswith(normalized)
            # Guard against weak containment ("jarvis" inside a long title).
            if expands or (
                contained
                and min(len(normalized), len(wanted)) / max(len(normalized), len(wanted)) >= 0.5
            ):
                score = abs(len(normalized) - len(wanted))
                if best is None or score < best[0]:
                    best = (score, name, data)
    return (best[1], best[2]) if best else None


def _last_app_name() -> str | None:
    global _LAST_APP
    try:
        from openjarvis.tools import open_app as _open_app_mod

        value = getattr(_open_app_mod, "_LAST_APP", None)
        if value:
            return str(value)
    except Exception:
        pass
    return _LAST_APP


def _set_last_app(name: str) -> None:
    global _LAST_APP
    _LAST_APP = name
    try:
        from openjarvis.tools.open_app import _set_last_app as _tool_set

        _tool_set(name)
    except Exception:
        pass


@dataclass
class ProcessMatch:
    pid: int
    exe: str
    ram_mb: float
    titles: list[str] = field(default_factory=list)
    hung: bool = False
    protected: bool = False
    score: float = 0.0
    matched_by: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "exe": self.exe,
            "ram_mb": round(self.ram_mb, 1),
            "titles": self.titles[:3],
            "hung": self.hung,
            "protected": self.protected,
            "score": round(self.score, 1),
            "matched_by": self.matched_by,
        }


def _window_titles_by_pid() -> dict[int, list[str]]:
    titles: dict[int, list[str]] = {}
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def callback(hwnd, _lparam):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value and user32.IsWindowVisible(hwnd):
                length = int(user32.GetWindowTextLengthW(hwnd))
                if length > 0:
                    buffer = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buffer, length + 1)
                    if buffer.value.strip():
                        titles.setdefault(int(pid.value), []).append(buffer.value)
            return True

        callback_ref = proc_type(callback)
        user32.EnumWindows(callback_ref, 0)
    except Exception:
        pass
    return titles


def _windows_by_pid(pid: int) -> list[int]:
    hwnds: list[int] = []
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def callback(hwnd, _lparam):
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if int(owner.value) == int(pid) and user32.IsWindowVisible(hwnd):
                hwnds.append(int(hwnd))
            return True

        callback_ref = proc_type(callback)
        user32.EnumWindows(callback_ref, 0)
    except Exception:
        pass
    return hwnds


def _hung_pids() -> set[int]:
    hung: set[int] = set()
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        is_hung = getattr(user32, "IsHungAppWindow", None)
        if is_hung is None:
            return hung
        proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def callback(hwnd, _lparam):
            if user32.IsWindowVisible(hwnd) and is_hung(hwnd):
                owner = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                if owner.value:
                    hung.add(int(owner.value))
            return True

        callback_ref = proc_type(callback)
        user32.EnumWindows(callback_ref, 0)
    except Exception:
        pass
    return hung


_SNAPSHOT_CACHE: dict[bool, tuple[float, list[ProcessMatch]]] = {}
_SNAPSHOT_TTL_SECONDS = 2.0


def _snapshot(*, hung: bool = False) -> list[ProcessMatch]:
    now = time.monotonic()
    cached = _SNAPSHOT_CACHE.get(hung)
    if cached is not None and now - cached[0] < _SNAPSHOT_TTL_SECONDS:
        return [
            ProcessMatch(
                pid=c.pid, exe=c.exe, ram_mb=c.ram_mb, titles=list(c.titles),
                hung=c.hung, protected=c.protected, score=c.score, matched_by=c.matched_by,
            )
            for c in cached[1]
        ]
    titles = _window_titles_by_pid()
    hung_pids = _hung_pids() if hung else set()
    out: list[ProcessMatch] = []
    for proc in psutil.process_iter(["pid", "name", "exe", "memory_info"]):
        try:
            pid = int(proc.info.get("pid") or 0)
            exe = str(proc.info.get("exe") or proc.info.get("name") or "")
            exe_base = _exe_name(exe) or str(proc.info.get("name") or "")
            mem = proc.info.get("memory_info")
            ram_mb = (mem.rss / (1024 * 1024)) if mem is not None else 0.0
        except (psutil.Error, OSError, ValueError):
            continue
        out.append(
            ProcessMatch(
                pid=pid,
                exe=exe_base,
                ram_mb=float(ram_mb),
                titles=titles.get(pid, []),
                hung=pid in hung_pids,
                protected=is_protected(exe_base),
            )
        )
    _SNAPSHOT_CACHE[hung] = (
        now,
        [
            ProcessMatch(
                pid=c.pid, exe=c.exe, ram_mb=c.ram_mb, titles=list(c.titles),
                hung=c.hung, protected=c.protected, score=0.0, matched_by="",
            )
            for c in out
        ],
    )
    return [
        ProcessMatch(
            pid=c.pid, exe=c.exe, ram_mb=c.ram_mb, titles=list(c.titles),
            hung=c.hung, protected=c.protected, score=c.score, matched_by=c.matched_by,
        )
        for c in out
    ]


def _score(query_norm: str, match: ProcessMatch) -> tuple[float, str]:
    if not query_norm:
        return 0.0, ""
    candidates: list[tuple[str, str]] = [
        ("executable", match.exe),
        ("executable stem", Path(match.exe).stem if match.exe else ""),
    ]
    candidates.extend(("window title", title) for title in match.titles)
    best, by = 0.0, ""
    for label, text in candidates:
        candidate = _normalize(text)
        if not candidate:
            continue
        if candidate == query_norm or candidate == f"{query_norm}exe":
            score = 100.0
        elif query_norm in candidate or candidate in query_norm:
            score = 85.0
        else:
            score = difflib.SequenceMatcher(None, query_norm, candidate).ratio() * 90.0
        if score > best:
            best, by = score, label
    return best, by


def lookup_processes(query: str, *, limit: int = 12) -> list[ProcessMatch]:
    """Fuzzy-match running processes by exe name, stem, and window title."""
    wanted = _normalize(query)
    if not wanted:
        return []
    if wanted in {_normalize(p) for p in _FROZEN_PHRASES}:
        return [m for m in _snapshot(hung=True) if m.hung][:limit]
    scored: list[ProcessMatch] = []
    for match in _snapshot():
        score, by = _score(wanted, match)
        if score >= 60:
            match.score, match.matched_by = score, by
            scored.append(match)
    scored.sort(key=lambda m: (-m.score, -m.ram_mb))
    return scored[:limit]


def resolve_close_targets(query: str) -> dict[str, Any]:
    """Resolve a spoken app name to exact running processes (read-only)."""
    raw_query = str(query or "").strip()
    lowered = raw_query.lower()
    result: dict[str, Any] = {
        "query": raw_query,
        "app_name": raw_query,
        "matches": [],
        "protected_matches": [],
        "count": 0,
        "total_ram_mb": 0.0,
        "force_ok": False,
        "blocked": False,
        "blocked_reason": "",
        "frozen": False,
    }
    if lowered in _PRONOUNS:
        last = _last_app_name()
        if not last:
            result["blocked"] = True
            result["blocked_reason"] = "Which app should I close?"
            return result
        raw_query = last
        result["query"] = raw_query

    if _normalize(raw_query) in {_normalize(p) for p in _FROZEN_PHRASES}:
        hung = [m for m in _snapshot(hung=True) if m.hung]
        closable = [m for m in hung if not m.protected]
        result.update(
            app_name="frozen app",
            matches=[m.to_dict() for m in closable],
            protected_matches=[m.to_dict() for m in hung if m.protected],
            count=len(closable),
            total_ram_mb=round(sum(m.ram_mb for m in closable), 1),
            frozen=True,
        )
        return result

    catalog = _catalog_match(raw_query)
    snapshot = _snapshot()
    if catalog is not None:
        name, data = catalog
        result["app_name"] = name
        result["force_ok"] = bool(data.get("force_ok"))
        if data.get("blocked"):
            result["blocked"] = True
            result["blocked_reason"] = str(data.get("blocked_reason") or f"{name} is protected")
            return result
        wanted_exes = {_exe_name(str(p)) for p in (data.get("processes") or [])}
        matches = [m for m in snapshot if m.exe in wanted_exes]
        if not matches:
            display = _normalize(name)
            for match in snapshot:
                stem = _normalize(Path(match.exe).stem)
                if len(stem) >= 3 and (stem in display or display in stem):
                    match.score, match.matched_by = 90.0, "catalog stem"
                    matches.append(match)
        for match in matches:
            if not match.score:
                match.score, match.matched_by = 98.0, "catalog"
    else:
        scored = lookup_processes(raw_query)
        if not scored:
            return result
        best = scored[0].score
        threshold = max(60.0, best - 10.0)
        matches = [m for m in scored if m.score >= threshold]
        result["app_name"] = Path(matches[0].exe).stem if matches and matches[0].exe else raw_query

    closable = [m for m in matches if not m.protected]
    result["matches"] = [m.to_dict() for m in closable]
    result["protected_matches"] = [m.to_dict() for m in matches if m.protected]
    result["count"] = len(closable)
    result["total_ram_mb"] = round(sum(m.ram_mb for m in closable), 1)
    return result


def _readback(resolution: dict[str, Any], *, force: bool) -> str:
    app = resolution.get("app_name") or resolution.get("query") or "app"
    count = int(resolution.get("count") or 0)
    ram = float(resolution.get("total_ram_mb") or 0.0)
    names = []
    for match in resolution.get("matches", [])[:4]:
        label = match.get("exe") or "process"
        if match.get("titles"):
            label = f"{label} ({match['titles'][0][:40]})"
        names.append(str(label))
    extra = ""
    if count > 4:
        extra = f", and {count - 4} more"
    tail = " with force" if force else ""
    return (
        f"Close {app}{tail}? Found {count} process{'es' if count != 1 else ''}: "
        f"{', '.join(names)}{extra}, using {ram:.0f} MB RAM total."
    )


def close_main_window(pid: int) -> bool:
    """Graceful close: post WM_CLOSE to the process's visible windows."""
    hwnds = _windows_by_pid(int(pid))
    if not hwnds:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        posted = False
        for hwnd in hwnds:
            if user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0):
                posted = True
        return posted
    except Exception:
        return False


def _alive(pid: int, exe: str) -> bool:
    try:
        proc = psutil.Process(pid)
        return _exe_name(proc.name()) == _exe_name(exe)
    except (psutil.Error, OSError):
        return False


def smart_close(
    query: str,
    *,
    force: bool = False,
    confirmed: bool = False,
    confirm: Callable[[str], bool] | None = None,
    dry_run: bool = False,
    wait_seconds: float = 1.5,
) -> dict[str, Any]:
    """Tier-2-gated close: graceful first, force only when warranted."""
    resolution = resolve_close_targets(query)
    app = resolution.get("app_name") or str(query)
    base: dict[str, Any] = {
        "ok": False,
        "app": app,
        "dry_run": dry_run,
        "force": force,
        "count": resolution.get("count", 0),
        "total_ram_mb": resolution.get("total_ram_mb", 0.0),
        "matches": resolution.get("matches", []),
        "protected_matches": resolution.get("protected_matches", []),
        "closed": [],
        "forced": [],
        "still_running": [],
        "message": "",
    }
    if resolution.get("blocked"):
        reason = resolution.get("blocked_reason") or "protected"
        base["message"] = f"I won't close {app}: {reason}."
        base["blocked"] = True
        return base
    if not resolution.get("matches"):
        if resolution.get("protected_matches"):
            base["message"] = f"I won't close {app}: those are protected system processes."
        else:
            base["message"] = f"Dry run: {app} is not running." if dry_run else f"{app} is not running."
            base["ok"] = True
        return base

    decision = permissions.classify(
        "close_app", details={"app": app, "count": resolution["count"], "force": force}
    )
    prompt = permissions.confirmation_prompt(decision, _readback(resolution, force=force))
    base["tier"] = 2
    base["prompt"] = prompt
    if dry_run:
        base["ok"] = True
        base["message"] = f"Dry run: {prompt} Would close {resolution['count']} process(es)."
        return base
    if not permissions.authorize(decision, confirm=confirm, readback=_readback(resolution, force=force), confirmed=confirmed):
        if confirm is None and not confirmed:
            base["needs_confirmation"] = True
            base["message"] = prompt
        else:
            base["message"] = "Cancelled."
        return base

    matches: list[ProcessMatch] = []
    for item in resolution["matches"]:
        if is_protected(str(item.get("exe", ""))):
            continue
        matches.append(
            ProcessMatch(
                pid=int(item.get("pid", 0)),
                exe=str(item.get("exe", "")),
                ram_mb=float(item.get("ram_mb", 0.0)),
                titles=list(item.get("titles") or []),
                hung=bool(item.get("hung")),
            )
        )

    for match in matches:
        close_main_window(match.pid)
    time.sleep(max(0.0, wait_seconds))
    survivors: list[ProcessMatch] = []
    for match in matches:
        if _alive(match.pid, match.exe):
            survivors.append(match)
    may_force = force or bool(resolution.get("force_ok"))
    forced: list[ProcessMatch] = []
    rest: list[ProcessMatch] = []
    for match in survivors:
        if may_force or match.hung:
            try:
                psutil.Process(match.pid).kill()
                forced.append(match)
            except (psutil.Error, OSError):
                rest.append(match)
        else:
            rest.append(match)
    if forced:
        time.sleep(0.5)
        still = [m for m in forced if _alive(m.pid, m.exe)]
        rest.extend(still)
        forced = [m for m in forced if m not in still]
    base["closed"] = [m.exe for m in matches if m not in survivors]
    base["forced"] = [m.exe for m in forced]
    base["still_running"] = [m.exe for m in rest]
    if rest:
        names = ", ".join(sorted({m.exe for m in rest}))
        base["message"] = (
            f"{app} is still running: {names}. "
            "It may be asking to save. Say force close to discard it."
        )
        return base
    _set_last_app(app)
    how = "Force-closed" if forced and not base["closed"] else "Closed"
    base["ok"] = True
    base["message"] = f"{how} {app}."
    return base


def open_app(query: str, *, in_game: bool = False, dry_run: bool = False) -> dict[str, Any]:
    """Open an app cleanly via the OpenJarvis catalog; defer in Game Mode."""
    if in_game:
        return {"ok": False, "deferred": True, "app": str(query), "message": "Blocked."}
    if dry_run:
        return {"ok": True, "dry_run": True, "app": str(query), "message": f"Dry run: open {query}."}
    try:
        from openjarvis.tools.open_app import OpenAppTool

        result = OpenAppTool().execute(app=str(query))
        match = _catalog_match(str(query))
        _set_last_app(match[0] if match else str(query))
        return {"ok": bool(result.success), "app": str(query), "message": result.content}
    except Exception as exc:
        return {"ok": False, "app": str(query), "message": f"Could not open {query}: {exc}"}


def restart_service(
    name: str,
    *,
    confirmed: bool = False,
    confirm: Callable[[str], bool] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    service = str(name or "").strip()
    base: dict[str, Any] = {"ok": False, "service": service, "dry_run": dry_run, "message": ""}
    if not re.fullmatch(r"[A-Za-z0-9 _.\-]+", service or ""):
        base["message"] = "That service name looks invalid; nothing was run."
        return base
    decision = permissions.classify("service_restart", details={"service": service})
    readback = f"Restart the {service} service?"
    prompt = permissions.confirmation_prompt(decision, readback)
    base["tier"] = 2
    base["prompt"] = prompt
    if dry_run:
        base["ok"] = True
        base["message"] = f"Dry run: {prompt} Would run Restart-Service for {service}."
        return base
    if not permissions.authorize(decision, confirm=confirm, readback=readback, confirmed=confirmed):
        if confirm is None and not confirmed:
            base["needs_confirmation"] = True
            base["message"] = prompt
        else:
            base["message"] = "Cancelled."
        return base
    import subprocess

    env = dict(os.environ)
    env["JARVIS_SERVICE_NAME"] = service
    try:
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "Restart-Service -Name $env:JARVIS_SERVICE_NAME -Force",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            creationflags=_CREATE_NO_WINDOW,
            env=env,
        )
    except Exception as exc:
        base["message"] = f"Could not restart {service}: {exc}"
        return base
    base["ok"] = completed.returncode == 0
    base["message"] = (
        f"Restarted the {service} service."
        if base["ok"]
        else f"Restarting {service} failed: {(completed.stderr or completed.stdout or '').strip()[:200]}"
    )
    return base


def status_summary(query: str) -> dict[str, Any]:
    """Read-only Tier-1 status: matched processes and RAM for a name."""
    if str(query).strip().lower() in _PRONOUNS:
        resolution = resolve_close_targets(query)
    else:
        matches = lookup_processes(query)
        resolution = {
            "app_name": query,
            "matches": [m.to_dict() for m in matches],
            "count": len(matches),
            "total_ram_mb": round(sum(m.ram_mb for m in matches), 1),
        }
    count = int(resolution.get("count") or 0)
    if count:
        resolution["message"] = (
            f"{resolution.get('app_name')}: {count} process(es), "
            f"{float(resolution.get('total_ram_mb') or 0):.0f} MB RAM."
        )
    else:
        resolution["message"] = f"{resolution.get('app_name')} is not running."
    return resolution


def _main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis smart process manager (Phase 2)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_lookup = sub.add_parser("lookup", help="fuzzy-resolve running processes")
    p_lookup.add_argument("query")
    p_lookup.add_argument("--json", action="store_true")

    p_close = sub.add_parser("close", help="Tier-2-gated smart close")
    p_close.add_argument("query")
    p_close.add_argument("--force", action="store_true")
    p_close.add_argument("--dry-run", action="store_true")
    p_close.add_argument("--yes", action="store_true", help="simulate a spoken yes (CLI only)")
    p_close.add_argument("--json", action="store_true")

    args = parser.parse_args()
    if args.command == "lookup":
        result = status_summary(args.query)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(result.get("message", ""))
            for match in result.get("matches", []):
                print(f"  pid={match['pid']} {match['exe']} {match['ram_mb']} MB score={match['score']}")
        return 0
    if args.command == "close":
        result = smart_close(
            args.query,
            force=args.force,
            dry_run=args.dry_run,
            confirmed=args.yes,
            confirm=(lambda prompt: True) if args.yes else None,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(result.get("message", ""))
        return 0 if result.get("ok") else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(_main())
