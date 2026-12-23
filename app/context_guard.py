"""Game-mode detection and GPU guardrails for Jarvis Phase 1.

The module is intentionally lightweight: psutil, ctypes, and a single cached
``nvidia-smi`` query.  It returns a plain dict so it can be used by the wake
listener, the warm worker, or a CLI without importing OpenJarvis.

Detection order:
  1. Foreground executable is a known game.
  2. Foreground window is a borderless/fullscreen popup using most of a monitor.
  3. GPU is under high 3D load and the foreground app is not a known desktop app.
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import time
from ctypes import wintypes
from typing import Any

import psutil

_CREATE_NO_WINDOW = 0x08000000
_GPU_CACHE_SECONDS = 3.0
_GPU_FAIL_CACHE_SECONDS = 30.0
_GPU_FAIL_FAST_SECONDS = 240.0
_SNAPSHOT_CACHE_SECONDS = 1.5
_gpu_cache: tuple[float, dict] | None = None
_gpu_cache_ttl = _GPU_CACHE_SECONDS
_snapshot_cache: tuple[float, dict] | None = None
_nvml_handle: Any = None
_nvml_tried = False
_nvidia_smi_missing_until = 0.0


_CPU_PRIMED = False
_NVML_MODULE: Any = None


def invalidate_caches() -> None:
    """Drop cached GPU/snapshot values (e.g. after unloading models)."""
    global _gpu_cache, _snapshot_cache, _gpu_cache_ttl
    _gpu_cache = None
    _snapshot_cache = None
    _gpu_cache_ttl = _GPU_CACHE_SECONDS

KNOWN_GAMES = {
    "cs2.exe",
    "csgo.exe",
    "valorant.exe",
    "valorant-win64-shipping.exe",
    "r5apex.exe",
    "apex_legends.exe",
    "fortniteclient-win64-shipping.exe",
    "gta5.exe",
    "gtav.exe",
    "rdr2.exe",
    "eldenring.exe",
    "cyberpunk2077.exe",
    "witcher3.exe",
    "dota2.exe",
    "league of legends.exe",
    "overwatch.exe",
    "destiny2.exe",
    "rainbowsix.exe",
    "rainbowsix_dx11.exe",
    "rustclient.exe",
    "dayz_x64.exe",
    "pubg.exe",
    "tslgame.exe",
    "minecraft.windows.exe",
    "robloxplayerbeta.exe",
    "rocketleague.exe",
    "fm24.exe",
    "f1_24.exe",
    "ea fc 24.exe",
    "farcry6.exe",
    "acvalhalla.exe",
    "horizonzerodawn.exe",
    "godofwar.exe",
    "spiderman.exe",
    "bg3.exe",
    "bg3_dx11.exe",
    "starfield.exe",
    "palworld-win64-shipping.exe",
    "helldivers2.exe",
    "warzone.exe",
    "modernwarfare.exe",
    "blackops6.exe",
}

NON_GAME_EXECUTABLES = {
    "",
    "explorer.exe",
    "dwm.exe",
    "python.exe",
    "pythonw.exe",
    "ollama.exe",
    "ollama app.exe",
    "opencode.exe",
    "code.exe",
    "opera.exe",
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
    "discord.exe",
    "spotify.exe",
    "steam.exe",
    "steamwebhelper.exe",
    "epicgameslauncher.exe",
    "phoneexperiencehost.exe",
    "teams.exe",
    "ms-teams.exe",
    "whatsapp.exe",
    "whatsapp.root.exe",
    "winrar.exe",
    "notepad.exe",
    "notepad++.exe",
    "calculatorapp.exe",
    "systemsettings.exe",
    "taskmgr.exe",
    "cmd.exe",
    "windowsterminal.exe",
    "powershell.exe",
    "pwsh.exe",
    "applicationframehost.exe",
    "searchhost.exe",
    "shellexperiencehost.exe",
    "startmenuexperiencehost.exe",
}

GAME_PATH_HINTS = (
    "\\steamapps\\common\\",
    "\\epic games\\",
    "\\riot games\\",
    "\\ubisoft game launcher\\games\\",
    "\\ea games\\",
    "\\gog galaxy\\games\\",
    "\\xboxgames\\",
    "\\games\\",
)

_LAUNCHER_EXECUTABLES = {
    "steam.exe",
    "steamwebhelper.exe",
    "epicgameslauncher.exe",
    "eadesktop.exe",
    "ubisoftconnect.exe",
    "galaxyclient.exe",
    "battle.net.exe",
}

_user32 = ctypes.WinDLL("user32", use_last_error=True)


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def _get_foreground() -> dict:
    hwnd = int(_user32.GetForegroundWindow() or 0)
    if not hwnd:
        return {
            "hwnd": 0,
            "pid": 0,
            "exe": "",
            "exe_path": "",
            "title": "",
            "fullscreen": False,
        }
    pid = wintypes.DWORD()
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    exe = ""
    exe_path = ""
    try:
        proc = psutil.Process(pid.value)
        exe = proc.name()
        exe_path = proc.exe() or ""
    except (psutil.Error, OSError):
        pass

    length = int(_user32.GetWindowTextLengthW(hwnd))
    title = ""
    if length > 0:
        buffer = ctypes.create_unicode_buffer(length + 1)
        _user32.GetWindowTextW(hwnd, buffer, length + 1)
        title = buffer.value

    rect = _RECT()
    got_rect = bool(_user32.GetWindowRect(hwnd, ctypes.byref(rect)))
    monitor = _user32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
    info = _MONITORINFO()
    info.cbSize = ctypes.sizeof(_MONITORINFO)
    got_monitor = bool(_user32.GetMonitorInfoW(monitor, ctypes.byref(info)))
    style = int(_user32.GetWindowLongW(hwnd, -16)) & 0xFFFFFFFF  # GWL_STYLE
    ws_popup = 0x80000000
    ws_caption = 0x00C00000
    popup = bool(style & ws_popup) and not bool(style & ws_caption)

    fullscreen = False
    if got_rect and got_monitor:
        width = rect.right - rect.left
        height = rect.bottom - rect.top
        mon_width = info.rcMonitor.right - info.rcMonitor.left
        mon_height = info.rcMonitor.bottom - info.rcMonitor.top
        fullscreen = (
            width >= mon_width - 2
            and height >= mon_height - 2
            and rect.left <= info.rcMonitor.left + 2
            and rect.top <= info.rcMonitor.top + 2
            and (popup or exe.lower() in KNOWN_GAMES)
        )
    return {
        "hwnd": hwnd,
        "pid": pid.value,
        "exe": exe,
        "exe_path": exe_path,
        "title": title,
        "fullscreen": fullscreen,
        "popup": popup,
    }


def _nvml_metrics() -> dict | None:
    """GPU metrics via NVML (no subprocess spawn); None when unavailable."""
    global _nvml_handle, _nvml_tried, _NVML_MODULE
    try:
        if not _nvml_tried:
            _nvml_tried = True
            try:
                import pynvml

                pynvml.nvmlInit()
                _nvml_handle = pynvml.nvmlDeviceGetHandleByIndex(0)
                _NVML_MODULE = pynvml
            except Exception:
                _nvml_handle = None
                _NVML_MODULE = None
        if _nvml_handle is None or _NVML_MODULE is None:
            return None
        pynvml = _NVML_MODULE
        mem = pynvml.nvmlDeviceGetMemoryInfo(_nvml_handle)
        util = pynvml.nvmlDeviceGetUtilizationRates(_nvml_handle)
        try:
            name = pynvml.nvmlDeviceGetName(_nvml_handle)
            name = name.decode("utf-8", "ignore") if isinstance(name, bytes) else str(name)
        except Exception:
            name = ""
        return {
            "gpu_name": name,
            "gpu_util_percent": int(util.gpu),
            "gpu_vram_used_mb": int(mem.used // (1024 * 1024)),
            "gpu_vram_total_mb": int(mem.total // (1024 * 1024)),
        }
    except Exception:
        return None


def _gpu_metrics() -> dict:
    """Return GPU utilization and VRAM; cached briefly to keep polling cheap.

    Prefers NVML (in-process, no subprocess); falls back to nvidia-smi, with
    a long negative backoff when neither is available so non-NVIDIA machines
    never spawn a probe every few seconds.
    """
    global _gpu_cache, _gpu_cache_ttl, _nvidia_smi_missing_until
    now = time.monotonic()
    if _gpu_cache is not None and now - _gpu_cache[0] < _gpu_cache_ttl:
        return _gpu_cache[1]
    metrics = {
        "gpu_util_percent": None,
        "gpu_vram_used_mb": None,
        "gpu_vram_total_mb": None,
        "gpu_name": "",
    }
    nvml = _nvml_metrics()
    if nvml is not None:
        metrics.update(nvml)
        _gpu_cache = (now, metrics)
        _gpu_cache_ttl = _GPU_CACHE_SECONDS
        return metrics
    if now < _nvidia_smi_missing_until:
        _gpu_cache = (now, metrics)
        _gpu_cache_ttl = _GPU_CACHE_SECONDS
        return metrics
    probe_failed = False
    try:
        completed = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,utilization.gpu,memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=2.5,
            creationflags=_CREATE_NO_WINDOW,
        )
        if completed.returncode != 0:
            raise RuntimeError("nvidia-smi failed")
        line = (completed.stdout or "").strip().splitlines()[0]
        name, util, used, total = [part.strip() for part in line.split(",")]
        metrics.update(
            {
                "gpu_name": name,
                "gpu_util_percent": int(float(util)),
                "gpu_vram_used_mb": int(float(used)),
                "gpu_vram_total_mb": int(float(total)),
            }
        )
    except Exception:
        # Keep None rather than inventing numbers on non-NVIDIA systems.
        probe_failed = True
    if probe_failed:
        _nvidia_smi_missing_until = now + _GPU_FAIL_FAST_SECONDS
        _gpu_cache_ttl = _GPU_FAIL_CACHE_SECONDS
    else:
        _gpu_cache_ttl = _GPU_CACHE_SECONDS
    _gpu_cache = (now, metrics)
    return metrics


def classify_activity(
    *,
    exe: str,
    exe_path: str,
    fullscreen: bool,
    gpu_util_percent: int | None,
    gpu_vram_used_mb: int | None,
) -> str:
    """Return a short reason when the foreground activity looks like a game."""
    exe_l = (exe or "").lower()
    path_l = (exe_path or "").lower().replace("/", "\\")
    if exe_l in KNOWN_GAMES:
        return "known game executable"
    if (
        path_l
        and any(hint in path_l for hint in GAME_PATH_HINTS)
        and exe_l not in _LAUNCHER_EXECUTABLES
        and exe_l not in NON_GAME_EXECUTABLES
    ):
        return "game install path"
    if fullscreen and exe_l not in NON_GAME_EXECUTABLES:
        return "fullscreen or borderless window"
    if (
        fullscreen
        and gpu_util_percent is not None
        and gpu_util_percent >= 65
        and gpu_vram_used_mb is not None
        and gpu_vram_used_mb >= 3000
        and exe_l not in NON_GAME_EXECUTABLES
    ):
        return "high 3D GPU load"
    return ""


def detect_game_mode() -> dict:
    """Collect the Phase 1 Game Mode snapshot (TTL-cached, 1.5 s)."""
    global _snapshot_cache, _CPU_PRIMED
    now = time.monotonic()
    if _snapshot_cache is not None and now - _snapshot_cache[0] < _SNAPSHOT_CACHE_SECONDS:
        return dict(_snapshot_cache[1])
    foreground = _get_foreground()
    gpu = _gpu_metrics()
    if not _CPU_PRIMED:
        _CPU_PRIMED = True
        try:
            psutil.cpu_percent(interval=None)  # prime the non-blocking sampler
        except Exception:
            pass
    try:
        cpu_percent = round(psutil.cpu_percent(interval=None), 1)
    except Exception:
        cpu_percent = 0.0
    reason = classify_activity(
        exe=foreground["exe"],
        exe_path=foreground["exe_path"],
        fullscreen=foreground["fullscreen"],
        gpu_util_percent=gpu["gpu_util_percent"],
        gpu_vram_used_mb=gpu["gpu_vram_used_mb"],
    )
    snapshot = {
        "in_game": bool(reason),
        "active_app": foreground["exe"] or "(none)",
        "window_title": foreground["title"],
        "pid": foreground["pid"],
        "fullscreen": foreground["fullscreen"],
        "reason": reason,
        "cpu_percent": cpu_percent,
        "ram_percent": round(psutil.virtual_memory().percent, 1),
        "gpu_util_percent": gpu["gpu_util_percent"],
        "gpu_vram_used_mb": gpu["gpu_vram_used_mb"],
        "gpu_vram_total_mb": gpu["gpu_vram_total_mb"],
        "gpu_name": gpu["gpu_name"],
    }
    _snapshot_cache = (now, dict(snapshot))
    return snapshot


def unload_idle_models(keep_model: str | None = None) -> list[str]:
    """Ask Ollama to unload loaded models (except ``keep_model``)."""
    import urllib.request

    host = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
    unloaded: list[str] = []
    try:
        with urllib.request.urlopen(f"{host}/api/ps", timeout=3) as response:
            models = json.load(response).get("models", [])
    except Exception:
        return unloaded
    for item in models:
        name = item.get("name") or item.get("model")
        if not name or name == keep_model:
            continue
        body = json.dumps({"model": name, "keep_alive": 0}).encode("utf-8")
        request = urllib.request.Request(
            f"{host}/api/generate",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                response.read()
            unloaded.append(name)
        except Exception:
            continue
    return unloaded


def _main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Jarvis Game Mode detector")
    parser.add_argument("--unload", action="store_true", help="unload idle Ollama models")
    parser.add_argument("--json", action="store_true", help="JSON output")
    args = parser.parse_args()
    snapshot = detect_game_mode()
    if args.unload and snapshot["in_game"]:
        snapshot["unloaded_models"] = unload_idle_models()
    if args.json:
        print(json.dumps(snapshot, indent=2))
    else:
        for key, value in snapshot.items():
            print(f"{key}: {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
