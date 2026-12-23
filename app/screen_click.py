"""Dual-monitor scan & click tool for Jarvis Phase 3.

Capture each monitor separately with ``mss`` (per-monitor DPI awareness,
negative X/Y offsets preserved for left/above secondaries), collect
clickable candidates via Windows UI Automation with a RapidOCR fallback,
draw numbered boxes on each monitor image, resolve the target by direct
text match or by asking a compact local Ollama vision model for the box
ID, convert to global coordinates, and click with ``pyautogui``.

Safety: blocked while a game is active unless forced, destructive buttons
(Delete/Format/Send/Purchase) need Tier‑3 double confirmation, and the
vision model is unloaded (``keep_alive=0``) immediately after use.
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import io
import json
import os
import re
import sys
import time
import urllib.request
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import permissions

_CREATE_NO_WINDOW = 0x08000000
_DEFAULT_VISION_MODEL = "qwen3.5:2b"
_VISION_PREFERENCE = ("qwen3.5:2b", "qwen2.5vl:7b", "qwen2.5vl", "qwen3.5:9b", "gemma3:12b", "gemma3", "llava", "pixtral")
_MIN_FREE_VRAM_MB = 5500
_DPI_READY = False
_OCR_ENGINE: Any = None


def ensure_dpi_awareness() -> bool:
    """Opt the process into per-monitor DPI awareness (V2) once."""
    global _DPI_READY
    if _DPI_READY:
        return True
    _DPI_READY = True
    try:
        # PROCESS_PER_MONITOR_DPI_AWARE_V2 = -4 (Win10 1703+)
        return bool(ctypes.windll.user32.SetProcessDpiAwarenessContext(-4))
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return True
    except Exception:
        return False


@dataclass
class Candidate:
    cid: int = 0
    monitor_index: int = 1
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0
    name: str = ""
    source: str = "uia"
    control_type: str = ""
    pid: int = 0

    @property
    def center_global(self) -> tuple[int, int]:
        return self.x + self.w // 2, self.y + self.h // 2

    def to_dict(self) -> dict[str, Any]:
        cx, cy = self.center_global
        return {
            "id": self.cid,
            "monitor": self.monitor_index,
            "x": self.x, "y": self.y, "w": self.w, "h": self.h,
            "center_x": cx, "center_y": cy,
            "name": self.name, "source": self.source,
            "control_type": self.control_type, "pid": self.pid,
        }


@dataclass
class MonitorCapture:
    index: int
    left: int
    top: int
    width: int
    height: int
    image: Any = None  # PIL.Image
    primary: bool = False


def list_monitors() -> list[dict[str, Any]]:
    ensure_dpi_awareness()
    import mss

    with mss.MSS() as sct:
        monitors = []
        for index, mon in enumerate(sct.monitors[1:], start=1):
            monitors.append({
                "index": index,
                "left": int(mon["left"]), "top": int(mon["top"]),
                "width": int(mon["width"]), "height": int(mon["height"]),
                "primary": index == 1,
            })
        return monitors


def capture_monitors(indices: list[int] | None = None) -> list[MonitorCapture]:
    ensure_dpi_awareness()
    import mss
    from PIL import Image

    captures: list[MonitorCapture] = []
    with mss.MSS() as sct:
        all_monitors = sct.monitors
        wanted = indices or list(range(1, len(all_monitors)))
        for index in wanted:
            if index < 1 or index >= len(all_monitors):
                continue
            mon = all_monitors[index]
            shot = sct.grab(mon)
            image = Image.frombytes("RGB", shot.size, shot.rgb)
            captures.append(MonitorCapture(
                index=index,
                left=int(mon["left"]), top=int(mon["top"]),
                width=int(mon["width"]), height=int(mon["height"]),
                image=image, primary=index == 1,
            ))
    return captures


# ---------------------------------------------------------------------------
# Candidate detection (UIA first, OCR fallback)
# ---------------------------------------------------------------------------

_CLICKABLE_TYPES = {
    "Button", "Hyperlink", "MenuItem", "ListItem", "CheckBox",
    "RadioButton", "TabItem", "TreeItem", "SplitButton",
}


def _uia_candidates(
    capture: MonitorCapture, *, max_candidates: int = 48, query_hint: str = "", match_query: str = ""
) -> list[Candidate]:
    found: list[Candidate] = []
    for _attempt in range(2):
        try:
            found = _uia_candidates_once(
                capture, max_candidates=max_candidates, query_hint=query_hint,
                match_query=match_query,
            )
        except Exception:
            found = []
        if found:
            break
        time.sleep(0.3)
    return found


def _uia_candidates_once(
    capture: MonitorCapture, *, max_candidates: int = 48, query_hint: str = "", match_query: str = ""
) -> list[Candidate]:
    try:
        import uiautomation as auto
    except Exception:
        return []
    left, top = capture.left, capture.top
    right, bottom = left + capture.width, top + capture.height
    out: list[Candidate] = []
    seen: set[tuple[str, int, int, int, int]] = set()
    scanned = 0
    windows = []
    for _attempt in range(2):
        try:
            root = auto.GetRootControl()
            windows = root.GetChildren()
        except Exception:
            windows = []
        if windows:
            break
        time.sleep(0.3)
    if not windows:
        return out
    if query_hint:
        hint = _normalize(query_hint)

        def _hint_rank(window) -> int:
            try:
                title = _normalize(str(getattr(window, "Name", "") or ""))
            except Exception:
                return 1
            return 0 if hint and (hint in title or title in hint) else 1

        windows = sorted(windows, key=_hint_rank)
        ranks = [_hint_rank(w) for w in windows]
    else:
        ranks = [1] * len(windows)
    stop_all = False
    for wi, window in enumerate(windows):
        try:
            rect = getattr(window, "BoundingRectangle", None)
        except Exception:
            continue
        if rect is None:
            continue
        try:
            cx = (rect.left + rect.right) // 2
            cy = (rect.top + rect.bottom) // 2
        except Exception:
            continue
        if not (left <= cx < right and top <= cy < bottom):
            continue
        try:
            iterator = iter(auto.WalkControl(window, maxDepth=7))
        except Exception:
            continue
        while True:
            try:
                control, _depth = next(iterator)
            except StopIteration:
                break
            except Exception:
                break  # flaky COM tree (e.g. Electron): keep what we have
            scanned += 1
            if scanned > 3000 or len(out) >= max_candidates:
                break
            try:
                ctype = str(getattr(control, "ControlTypeName", "") or "")
                if ctype not in _CLICKABLE_TYPES:
                    continue
                crect = control.BoundingRectangle
                if crect is None:
                    continue
                x0 = max(left, int(crect.left)); y0 = max(top, int(crect.top))
                x1 = min(right, int(crect.right)); y1 = min(bottom, int(crect.bottom))
                w, h = x1 - x0, y1 - y0
                if w <= 2 or h <= 2 or x0 >= 2147483000:
                    continue
                name = str(getattr(control, "Name", "") or getattr(control, "HelpText", "") or "").strip()
                key = (name.lower(), x0, y0, w, h)
                if key in seen:
                    continue
                seen.add(key)
                try:
                    window_pid = int(getattr(window, "ProcessId", 0) or 0)
                except Exception:
                    window_pid = 0
                out.append(Candidate(
                    monitor_index=capture.index, x=x0, y=y0, w=w, h=h,
                    name=name, source="uia", control_type=ctype, pid=window_pid,
                ))
                if match_query and direct_score(match_query, out[-1]) >= 92:
                    stop_all = True
                    break
            except Exception:
                continue
        if stop_all:
            break
        if query_hint and ranks[wi] == 0 and (wi + 1 >= len(windows) or ranks[wi + 1] == 1):
            break  # hinted app window walked; scoped fast path complete
        if len(out) >= max_candidates:
            break
    return out


def _ocr_engine() -> Any:
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR

        _OCR_ENGINE = RapidOCR()
    return _OCR_ENGINE


def _ocr_candidates(
    capture: MonitorCapture,
    *,
    max_candidates: int = 80,
    region: tuple[int, int, int, int] | None = None,
) -> list[Candidate]:
    """OCR in overlapping native-res tiles, optionally within a global region.

    RapidOCR downscales full-screen images internally, which makes small
    button text undetectable; tiling at native resolution fixes that.
    ``region`` (global rect) restricts OCR to one window — far cheaper on
    text-heavy monitors.
    """
    try:
        import numpy as np

        engine = _ocr_engine()
    except Exception:
        return []
    image = capture.image.convert("RGB")
    origin_x = origin_y = 0
    if region is not None:
        gx0, gy0, gx1, gy1 = region
        lx0 = max(gx0, capture.left) - capture.left
        ly0 = max(gy0, capture.top) - capture.top
        lx1 = min(gx1, capture.left + capture.width) - capture.left
        ly1 = min(gy1, capture.top + capture.height) - capture.top
        if lx1 - lx0 < 40 or ly1 - ly0 < 30:
            return []
        origin_x, origin_y = lx0, ly0
        image = image.crop((lx0, ly0, lx1, ly1))
    width, height = image.size
    tile_w = min(width, 1024)
    tile_h = min(height, 1024)
    overlap = 96
    xs = list(range(0, max(width - tile_w, 0) + 1, max(tile_w - overlap, 1))) or [0]
    ys = list(range(0, max(height - tile_h, 0) + 1, max(tile_h - overlap, 1))) or [0]
    if xs[-1] != width - tile_w and width > tile_w:
        xs.append(width - tile_w)
    if ys[-1] != height - tile_h and height > tile_h:
        ys.append(height - tile_h)
    out: list[Candidate] = []
    seen_centers: list[tuple[int, int]] = []
    windows_snapshot = _visible_windows()

    def _pid_for_box(bx: int, by: int, bw: int, bh: int) -> int:
        best_key = None
        best_pid = 0
        for _hwnd, pid, (l, t, r, b) in windows_snapshot:
            overlap = max(0, min(bx + bw, r) - max(bx, l)) * max(0, min(by + bh, b) - max(by, t))
            if overlap <= 0:
                continue
            key = (overlap, -((r - l) * (b - t)))
            if best_key is None or key > best_key:
                best_key, best_pid = key, pid
        return best_pid

    for ty in ys:
        for tx in xs:
            crop = image.crop((tx, ty, tx + tile_w, ty + tile_h))
            try:
                result, _elapsed = engine(np.array(crop))
            except Exception:
                continue
            for item in result or []:
                try:
                    box, text = item[0], str(item[1]).strip()
                    if not text:
                        continue
                    bx = [int(p[0]) + tx + origin_x for p in box]
                    by = [int(p[1]) + ty + origin_y for p in box]
                    x0, y0 = min(bx), min(by)
                    x1, y1 = max(bx), max(by)
                    # Paragraph lines (chat/documents) are not clickable
                    # targets; button labels are compact.
                    if (x1 - x0) > 450 or (y1 - y0) > 90:
                        continue
                    cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
                    if any(abs(cx - sx) < 12 and abs(cy - sy) < 12 for sx, sy in seen_centers):
                        continue
                    seen_centers.append((cx, cy))
                    out.append(Candidate(
                        monitor_index=capture.index,
                        x=capture.left + x0, y=capture.top + y0,
                        w=max(2, x1 - x0), h=max(2, y1 - y0),
                        name=text, source="ocr", control_type="Text",
                        pid=_pid_for_box(capture.left + x0, capture.top + y0, x1 - x0, y1 - y0),
                    ))
                except Exception:
                    continue
                if len(out) >= max_candidates:
                    return out
    return out


_HINT_CACHE: dict[str, tuple[float, tuple[int, int, int, int] | None, int, int]] = {}


def _hint_window_info(hint: str) -> tuple[tuple[int, int, int, int] | None, int, int]:
    """(rect, pid, hwnd) of the top-level window matching the hint.

    Hits are cached for 1.5 s; misses and failures for 5 s so repeated
    lookups for a closed/absent app never re-enumerate every window.
    """
    if not hint:
        return None, 0, 0
    key = _normalize(hint)
    now = time.monotonic()
    cached = _HINT_CACHE.get(key)
    if cached is not None:
        ttl = 1.5 if cached[1] is not None else 5.0
        if now - cached[0] < ttl:
            return cached[1], cached[2], cached[3]
    result: tuple[tuple[int, int, int, int] | None, int, int] = (None, 0, 0)
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        for _attempt in range(3):
            found: list[tuple[tuple[int, int, int, int], int, int]] = []
            proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

            def _enum_cb(hwnd, _lparam):
                try:
                    if not user32.IsWindowVisible(hwnd):
                        return True
                    length = int(user32.GetWindowTextLengthW(hwnd))
                    if length <= 0:
                        return True
                    buffer = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buffer, length + 1)
                    title = _normalize(buffer.value)
                    pid = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    proc_name = ""
                    if key not in title:
                        try:
                            import psutil

                            proc_name = _normalize(psutil.Process(int(pid.value)).name())
                        except Exception:
                            proc_name = ""
                        if key not in proc_name:
                            return True
                    rect = wintypes.RECT()
                    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                        return True
                    found.append((
                        (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
                        int(pid.value),
                        int(hwnd),
                    ))
                    return False
                except Exception:
                    return True

            callback_ref = proc_type(_enum_cb)
            user32.EnumWindows(callback_ref, 0)
            if found:
                result = found[0]
                break
            time.sleep(0.4)  # cold enumeration flake: retry briefly
    except Exception:
        result = (None, 0, 0)
    if result[0] is None:
        try:
            result = _manifest_hint_result(hint)
        except Exception:
            pass
    if len(_HINT_CACHE) >= 64:
        for old_key in sorted(_HINT_CACHE, key=lambda k: _HINT_CACHE[k][0])[:16]:
            _HINT_CACHE.pop(old_key, None)
    _HINT_CACHE[key] = (now, result[0], result[1], result[2])
    return result


def _find_hint_window(captures: list[MonitorCapture], hint: str) -> tuple[int, int, int, int] | None:
    """Global rect of the top-level window whose title matches the hint."""
    return _hint_window_info(hint)[0]


def _find_hint_window_pid(hint: str) -> int:
    return _hint_window_info(hint)[1]


def _config_root() -> Path:
    home = os.environ.get("OPENJARVIS_HOME", "").strip()
    if home:
        return Path(home).expanduser().resolve()
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return (Path(xdg).expanduser() / "openjarvis").resolve()
    return (Path.home() / ".openjarvis").resolve()


def apps_manifest_path(path: str | Path | None = None) -> Path:
    if path:
        return Path(path).expanduser()
    override = os.environ.get("JARVIS_SCREEN_APPS", "").strip()
    if override:
        return Path(override).expanduser()
    return _config_root() / "screen_apps.json"


def _window_title(hwnd: int) -> str:
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        length = int(user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return ""
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        return buffer.value
    except Exception:
        return ""


def _proc_info(pid: int) -> tuple[str, str]:
    try:
        import psutil

        proc = psutil.Process(int(pid))
        return proc.name(), proc.exe() or ""
    except Exception:
        return "", ""


def scan_apps(
    out_path: str | Path | None = None,
    *,
    windows: list | None = None,
    monitors: list[dict[str, Any]] | None = None,
    proc_info: Callable[[int], tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Inventory visible app windows per monitor into the apps manifest.

    Runs in the background (listener thread, first pass 5 minutes after
    startup, then every 5 minutes) so click targeting knows which monitor
    each app lives on without re-walking every window per command.
    """
    from datetime import datetime

    if windows is None:
        windows = _visible_windows()
    if monitors is None:
        try:
            monitors = list_monitors()
        except Exception:
            monitors = []
    info_fn = proc_info or _proc_info
    cache: dict[int, tuple[str, str]] = {}
    apps: list[dict[str, Any]] = []
    for entry in windows:
        hwnd, pid, rect = entry[0], int(entry[1]), entry[2]
        title = str(entry[3]) if len(entry) > 3 else _window_title(int(hwnd))
        left, top, right, bottom = (int(v) for v in rect)
        width, height = right - left, bottom - top
        if width < 60 or height < 40:
            continue  # gadgets/overlays/tooltips are not clickable apps
        if pid not in cache:
            cache[pid] = info_fn(pid)
        exe_name, exe_path = cache[pid]
        cx, cy = (left + right) // 2, (top + bottom) // 2
        monitor_index = 0
        for mon in monitors:
            if mon["left"] <= cx < mon["left"] + mon["width"] and mon["top"] <= cy < mon["top"] + mon["height"]:
                monitor_index = int(mon["index"])
                break
        apps.append({
            "title": title,
            "exe_name": exe_name,
            "exe_path": exe_path,
            "pid": int(pid),
            "hwnd": int(hwnd),
            "monitor": monitor_index,
            "x": left, "y": top, "w": width, "h": height,
        })
    apps.sort(key=lambda a: (a["monitor"], a["title"].lower()))
    manifest: dict[str, Any] = {
        "scanned_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "monitors": monitors,
        "apps": apps,
    }
    target = apps_manifest_path(out_path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, target)
    except OSError:
        pass
    return manifest


def load_app_manifest(path: str | Path | None = None) -> dict[str, Any] | None:
    try:
        payload = json.loads(apps_manifest_path(path).read_text(encoding="utf-8"))
        if isinstance(payload, dict) and isinstance(payload.get("apps"), list):
            return payload
    except Exception:
        pass
    return None


def find_app_in_manifest(
    hint: str, manifest: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    if manifest is None:
        manifest = load_app_manifest()
    if not manifest:
        return None
    key = _normalize(hint)
    if not key:
        return None
    for app in manifest.get("apps", []):
        haystacks = [
            _normalize(str(app.get("title", ""))),
            _normalize(str(app.get("exe_name", ""))),
            _normalize(Path(str(app.get("exe_path", ""))).stem),
        ]
        if any(key and (key in h or h in key) for h in haystacks if h):
            return app
    return None


def _manifest_hint_result(hint: str) -> tuple[tuple[int, int, int, int] | None, int, int]:
    entry = find_app_in_manifest(hint)
    if not entry:
        return None, 0, 0
    x, y = int(entry.get("x", 0)), int(entry.get("y", 0))
    return (x, y, x + int(entry.get("w", 0)), y + int(entry.get("h", 0))), int(entry.get("pid", 0) or 0), int(entry.get("hwnd", 0) or 0)


def _icon_strip_region(
    capture: MonitorCapture, window_rect: tuple[int, int, int, int]
) -> tuple[int, int, int, int, int, int, int, int]:
    """(gx0, gy0, gx1, gy1, lx0, ly0, lx1, ly1) for a window's bottom strip."""
    left, top, right, bottom = window_rect
    strip_h = min(150, max(60, (bottom - top) // 6))
    region_w = min(right - left, 440)
    gx0, gy0 = left, bottom - strip_h
    gx1, gy1 = left + region_w, bottom
    lx0 = max(gx0, capture.left) - capture.left
    ly0 = max(gy0, capture.top) - capture.top
    lx1 = min(gx1, capture.left + capture.width) - capture.left
    ly1 = min(gy1, capture.top + capture.height) - capture.top
    return gx0, gy0, gx1, gy1, lx0, ly0, lx1, ly1


def _icon_candidates(
    capture: MonitorCapture,
    window_rect: tuple[int, int, int, int],
    *,
    max_candidates: int = 24,
) -> list[Candidate]:
    """Button-like icon boxes along the bottom strip of an app window.

    Electron apps (Discord) often expose no UIA buttons and their voice
    controls are icon-only; contour detection finds the icon rectangles so
    the vision model has something to choose between.
    """
    try:
        import cv2
        import numpy as np
    except Exception:
        return []
    _gx0, _gy0, _gx1, _gy1, lx0, ly0, lx1, ly1 = _icon_strip_region(capture, window_rect)
    if lx1 - lx0 < 40 or ly1 - ly0 < 30:
        return []
    crop = capture.image.convert("RGB").crop((lx0, ly0, lx1, ly1))
    gray = cv2.cvtColor(np.array(crop), cv2.COLOR_RGB2GRAY)
    gray = cv2.GaussianBlur(gray, (5, 5), 0)
    edges = cv2.Canny(gray, 50, 150)
    contours, _hierarchy = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    out: list[Candidate] = []
    centers: list[tuple[int, int]] = []
    rects = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if not (16 <= w <= 110 and 16 <= h <= 110):
            continue
        if not (0.4 <= w / max(1, h) <= 2.5):
            continue
        if cv2.contourArea(contour) < 0.25 * w * h:
            continue
        rects.append((x, y, w, h))
    rects.sort(key=lambda r: (r[0], r[1]))
    for x, y, w, h in rects:
        cx, cy = x + w // 2, y + h // 2
        if any(abs(cx - sx) < 14 and abs(cy - sy) < 14 for sx, sy in centers):
            continue
        centers.append((cx, cy))
        out.append(Candidate(
            monitor_index=capture.index,
            x=capture.left + lx0 + x, y=capture.top + ly0 + y,
            w=w, h=h, name="", source="icon", control_type="Icon",
        ))
        if len(out) >= max_candidates:
            break
    return out


_UIA_CACHE: dict[tuple[int, str, str], tuple[float, list[Candidate]]] = {}
_UIA_CACHE_SECONDS = 1.5


def _copy_candidate(cand: Candidate) -> Candidate:
    return Candidate(
        cid=cand.cid, monitor_index=cand.monitor_index, x=cand.x, y=cand.y,
        w=cand.w, h=cand.h, name=cand.name, source=cand.source,
        control_type=cand.control_type, pid=cand.pid,
    )


def _cached_uia_candidates(
    capture: MonitorCapture, query_hint: str, match_query: str = ""
) -> list[Candidate]:
    key = (capture.index, query_hint, match_query)
    now = time.monotonic()
    cached = _UIA_CACHE.get(key)
    if cached is not None and now - cached[0] < _UIA_CACHE_SECONDS:
        return [_copy_candidate(c) for c in cached[1]]
    found = _uia_candidates(capture, query_hint=query_hint, match_query=match_query)
    if found:
        _UIA_CACHE[key] = (now, [_copy_candidate(c) for c in found])
    return found


def collect_candidates(
    captures: list[MonitorCapture],
    *,
    use_ocr_fallback: bool = True,
    query_hint: str = "",
    match_query: str = "",
) -> list[Candidate]:
    candidates: list[Candidate] = []
    for capture in captures:
        found = _cached_uia_candidates(capture, query_hint, match_query)
        if not found and use_ocr_fallback:
            found = _ocr_candidates(capture)
        candidates.extend(found)
    for index, candidate in enumerate(candidates, start=1):
        candidate.cid = index
    return candidates


def _draw_boxes(image, capture: MonitorCapture, candidates: list[Candidate]):
    """Draw numbered candidate boxes on a copy of a monitor image."""
    from PIL import ImageDraw, ImageFont

    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.load_default(size=18)
    except TypeError:
        font = ImageFont.load_default()
    for cand in candidates:
        lx, ly = cand.x - capture.left, cand.y - capture.top
        draw.rectangle([lx, ly, lx + cand.w, ly + cand.h], outline=(255, 0, 0), width=3)
        label = f"[{cand.cid}]"
        tx, ty = lx + 2, max(0, ly - 22)
        try:
            bbox = draw.textbbox((tx, ty), label, font=font)
        except Exception:
            bbox = (tx, ty, tx + 34, ty + 18)
        draw.rectangle(bbox, fill=(255, 235, 0))
        draw.text((tx, ty), label, fill=(0, 0, 0), font=font)
    return image


def _capture_root() -> Path:
    base = os.environ.get("LOCALAPPDATA", "").strip()
    if base:
        return Path(base) / "JarvisPilot" / "screen_captures"
    return _config_root() / "screen_captures"


def _prune_capture_dir(root: Path, *, keep: int = 40, max_age: float = 86400.0) -> None:
    """Keep the default annotated-capture folder small and recent."""
    cutoff = time.time() - max_age
    entries: list[tuple[float, Path]] = []
    try:
        for entry in root.glob("monitor*_annotated.png"):
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            if mtime < cutoff:
                try:
                    entry.unlink()
                except OSError:
                    pass
            else:
                entries.append((mtime, entry))
        entries.sort(key=lambda item: item[0], reverse=True)
        for _mtime, entry in entries[keep:]:
            try:
                entry.unlink()
            except OSError:
                pass
    except OSError:
        pass


def annotate_captures(
    captures: list[MonitorCapture],
    candidates: list[Candidate],
    out_dir: str | Path | None = None,
) -> dict[int, str]:
    default_dir = out_dir is None
    root = Path(out_dir).expanduser() if out_dir else _capture_root()
    root.mkdir(parents=True, exist_ok=True)
    paths: dict[int, str] = {}
    for capture in captures:
        image = _draw_boxes(
            capture.image.copy(), capture,
            [c for c in candidates if c.monitor_index == capture.index],
        )
        target = root / f"monitor{capture.index}_annotated.png"
        image.save(str(target))
        paths[capture.index] = str(target)
    if default_dir:
        _prune_capture_dir(root)
    return paths


# ---------------------------------------------------------------------------
# Target resolution (direct text first, vision model fallback)
# ---------------------------------------------------------------------------


def _normalize(value: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", str(value or "").lower()).strip()


def _canonical_query_text(query: str) -> str:
    text = str(query or "")
    text = re.sub(r"\bdeath\s+and\b", "deafen", text, flags=re.IGNORECASE)
    text = re.sub(r"\bdefen\b", "deafen", text, flags=re.IGNORECASE)
    text = re.sub(r"\bdeaf\s+in\b", "deafen", text, flags=re.IGNORECASE)
    text = re.sub(r"\bdeefen\b", "deafen", text, flags=re.IGNORECASE)
    return text


def _core_query(query: str) -> str:
    """Strip location/app suffixes and filler words for direct matching."""
    text = _normalize(query)
    # STT mishears for Discord's Deafen control.
    text = re.sub(r"\bdeath\s+and\b", "deafen", text)
    text = re.sub(r"\bdefen\b", "deafen", text)
    text = re.sub(r"\bdeaf\s+in\b", "deafen", text)
    text = re.sub(r"\bdeefen\b", "deafen", text)
    text = re.sub(r"\bdeafened\b", "deafen", text)
    match = re.match(r"^(.*?)\s+on\s+(?:the\s+)?.{1,30}$", text)
    if match and match.group(1).strip():
        text = match.group(1).strip()
    tokens = [t for t in text.split() if t not in {"button", "btn", "icon", "click"}]
    return " ".join(tokens) if tokens else text


def direct_score(query: str, candidate: Candidate) -> float:
    wanted = _normalize(query)
    name = _normalize(candidate.name)
    if not wanted or not name:
        return 0.0
    if name == wanted:
        return 100.0
    if wanted in name:
        return 92.0
    if len(name) >= 3 and name in wanted:
        return 88.0
    wanted_tokens = set(wanted.split()); name_tokens = set(name.split())
    if wanted_tokens and name_tokens:
        overlap = len(wanted_tokens & name_tokens) / max(1, len(wanted_tokens | name_tokens))
        if overlap >= 0.5:
            return 70.0 + overlap * 20.0
    import difflib

    ratio = difflib.SequenceMatcher(None, wanted, name).ratio()
    if ratio >= 0.75:
        # STT mishears ("defen" for "deafen"): strong fuzzy matches count.
        return 80.0 + ratio * 20.0
    return ratio * 70.0


def resolve_direct(query: str, candidates: list[Candidate]) -> Candidate | None:
    scored = sorted(
        ((direct_score(query, c), c) for c in candidates), key=lambda pair: -pair[0]
    )
    if not scored or scored[0][0] < 85:
        return None
    if len(scored) > 1 and scored[0][0] - scored[1][0] < 8 and scored[1][0] >= 85:
        return None  # ambiguous: let the vision model decide
    return scored[0][1]


def _ollama_host() -> str:
    return os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")


_MODELS_CACHE: tuple[float, list[str]] | None = None
_MODELS_CACHE_TTL = 5.0


def _invalidate_model_cache() -> None:
    global _MODELS_CACHE
    _MODELS_CACHE = None


def ollama_model_names() -> list[str]:
    global _MODELS_CACHE
    now = time.monotonic()
    if _MODELS_CACHE is not None and now - _MODELS_CACHE[0] < _MODELS_CACHE_TTL:
        return list(_MODELS_CACHE[1])
    try:
        with urllib.request.urlopen(f"{_ollama_host()}/api/tags", timeout=5) as response:
            payload = json.load(response)
        names = [str(m.get("name")) for m in payload.get("models", []) if m.get("name")]
    except Exception:
        return []
    _MODELS_CACHE = (now, names)
    return list(names)


def select_vision_model() -> str:
    env_model = os.environ.get("JARVIS_VISION_MODEL", "").strip()
    if env_model:
        return env_model
    available = ollama_model_names()
    for pref in _VISION_PREFERENCE:
        for name in available:
            if name == pref or name.startswith(pref + ":") or name.startswith(pref):
                return name
    return _DEFAULT_VISION_MODEL


def vision_model_present(model: str | None = None) -> bool:
    chosen = model or select_vision_model()
    return any(name == chosen or name.startswith(chosen.split(":")[0] + ":") for name in ollama_model_names())


def ensure_vision_model(model: str | None = None, *, allow_pull: bool = True) -> dict[str, Any]:
    chosen = model or select_vision_model()
    if vision_model_present(chosen):
        return {"ok": True, "model": chosen, "present": True, "pulled": False}
    if not allow_pull:
        return {"ok": False, "model": chosen, "present": False, "message": f"Vision model {chosen} is not installed."}
    import shutil

    try:
        free_gb = shutil.disk_usage(str(Path.home())).free / 1e9
    except Exception:
        free_gb = 99.0
    if free_gb < 9:
        return {"ok": False, "model": chosen, "present": False,
                "message": f"Not enough disk space ({free_gb:.1f} GB free) to pull {chosen}."}
    import subprocess

    _invalidate_model_cache()
    try:
        completed = subprocess.run(
            ["ollama", "pull", chosen],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=600,
            creationflags=_CREATE_NO_WINDOW,
        )
    except Exception as exc:
        return {"ok": False, "model": chosen, "present": False, "message": f"Pull failed: {exc}"}
    finally:
        _invalidate_model_cache()
    if completed.returncode != 0:
        return {"ok": False, "model": chosen, "present": False,
                "message": f"Pull failed: {((completed.stderr or '').strip())[:300]}"}
    return {"ok": True, "model": chosen, "present": True, "pulled": True}


def _ollama_unload(model: str) -> None:
    try:
        body = json.dumps({"model": model, "prompt": "", "keep_alive": 0}).encode("utf-8")
        request = urllib.request.Request(
            f"{_ollama_host()}/api/generate", data=body,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            response.read()
    except Exception:
        pass


def _router_vision(images_b64: list[str], prompt: str, model: str) -> str:
    """Vision round-trip through the local hybrid router (Phase 4/5).

    Raises on any router problem so the caller can fall back to direct
    Ollama.  The router applies the tier chain and unloads local vision
    models itself (keep_alive=0 on Tier 3).
    """
    workspace = str(Path(__file__).resolve().parent)
    if workspace not in sys.path:
        sys.path.insert(0, workspace)
    import llm_router

    content_parts: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for image_b64 in images_b64:
        url = image_b64 if image_b64.startswith("data:") else f"data:image/jpeg;base64,{image_b64}"
        content_parts.append({"type": "image_url", "image_url": {"url": url}})
    payload = {
        "model": "jarvis-vision-auto",
        "vision": True,
        "stream": False,
        "max_tokens": 64,
        "temperature": 0,
        "messages": [{"role": "user", "content": content_parts}],
    }
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        f"{llm_router.router_base_url()}/v1/chat/completions",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=300) as response:
        data = json.load(response)
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("router returned no choices")
    text = str((choices[0].get("message") or {}).get("content") or "")
    if not text.strip():
        raise RuntimeError("router returned empty content")
    return text


def _vision_query(images_b64: list[str], prompt: str, model: str) -> str:
    """Vision via the hybrid router when available; direct Ollama fallback.

    The direct path unloads the model immediately afterwards (keep_alive=0);
    the router path unloads its local Tier‑3 vision model itself.
    """
    try:
        return _router_vision(images_b64, prompt, model)
    except Exception:
        pass
    try:
        payload = {
            "model": model,
            "stream": False,
            "keep_alive": 0,
            "options": {"temperature": 0},
            "messages": [{"role": "user", "content": prompt, "images": images_b64}],
        }
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            f"{_ollama_host()}/api/chat", data=body,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(request, timeout=600) as response:
            data = json.load(response)
        return str((data.get("message") or {}).get("content") or "")
    finally:
        _ollama_unload(model)


def resolve_vision(
    query: str,
    captures: list[MonitorCapture],
    candidates: list[Candidate],
    annotated_paths: dict[int, str],
    *,
    model: str | None = None,
) -> tuple[Candidate | None, str]:
    chosen_model = model or select_vision_model()
    images: list[str] = []
    for capture in captures:
        # In-memory annotated JPEG, max edge 1280px — no disk reads/writes
        # in the model path (annotated PNGs on disk are only for reporting).
        image = _draw_boxes(
            capture.image.copy(), capture,
            [c for c in candidates if c.monitor_index == capture.index],
        )
        longest = max(image.width, image.height)
        if longest > 1280:
            scale = 1280 / longest
            image = image.resize((max(1, int(image.width * scale)), max(1, int(image.height * scale))))
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=80)
        images.append(base64.b64encode(buffer.getvalue()).decode("ascii"))
    if not images or not candidates:
        return None, chosen_model
    prompt = (
        f"You are given {len(images)} screen image(s) with numbered red boxes "
        f"[1]..[{len(candidates)}]. Which numbered box should be clicked to: {query}? "
        "Reply with ONLY the box number, or 0 if none of the boxes match."
    )
    answer = _vision_query(images, prompt, chosen_model)
    found = re.findall(r"\d+", answer or "")
    for token in found:
        number = int(token)
        if number == 0:
            return None, chosen_model
        if 1 <= number <= len(candidates):
            return candidates[number - 1], chosen_model
    return None, chosen_model


def _resolve_vision_crop(
    capture: MonitorCapture,
    window_rect: tuple[int, int, int, int],
    icons: list[Candidate],
    query: str,
    *,
    model: str,
) -> Candidate | None:
    """Ask the vision model over an enlarged crop of the app's control strip."""
    from PIL import ImageDraw, ImageFont

    if not icons:
        return None
    _gx0, _gy0, _gx1, _gy1, lx0, ly0, lx1, ly1 = _icon_strip_region(capture, window_rect)
    if lx1 - lx0 < 40 or ly1 - ly0 < 30:
        return None
    crop = capture.image.convert("RGB").crop((lx0, ly0, lx1, ly1))
    draw = ImageDraw.Draw(crop)
    try:
        font = ImageFont.load_default(size=18)
    except TypeError:
        font = ImageFont.load_default()
    for cand in icons:
        x0 = cand.x - capture.left - lx0
        y0 = cand.y - capture.top - ly0
        draw.rectangle([x0, y0, x0 + cand.w, y0 + cand.h], outline=(255, 0, 0), width=3)
        label = f"[{cand.cid}]"
        tx, ty = x0 + 2, max(0, y0 - 22)
        try:
            bbox = draw.textbbox((tx, ty), label, font=font)
        except Exception:
            bbox = (tx, ty, tx + 36, ty + 18)
        draw.rectangle(bbox, fill=(255, 235, 0))
        draw.text((tx, ty), label, fill=(0, 0, 0), font=font)
    if crop.width < 900:
        crop = crop.resize((crop.width * 2, crop.height * 2))
    buffer = io.BytesIO()
    crop.save(buffer, format="JPEG", quality=88)
    image_b64 = base64.b64encode(buffer.getvalue()).decode("ascii")
    prompt = (
        "This is an enlarged crop of the bottom control strip of an app window. "
        f"Numbered red boxes mark clickable controls; each box is labeled with "
        f"its number in brackets like [7]. Which numbered box best matches "
        f"this request: {query}? Reply with ONLY that bracket number, or 0 if none."
    )
    answer = _vision_query([image_b64], prompt, model)
    by_id = {c.cid: c for c in icons}
    for token in re.findall(r"\d+", answer or ""):
        number = int(token)
        if number == 0:
            return None
        if number in by_id:
            return by_id[number]
        # Models sometimes reply with the ordinal position instead of the
        # bracket label; map 1..len(icons) onto the sorted icon list.
        if 1 <= number <= len(icons):
            return icons[number - 1]
    return None


def _gpu_free_mb() -> int | None:
    try:
        import context_guard

        snapshot = context_guard.detect_game_mode()
        total, used = snapshot.get("gpu_vram_total_mb"), snapshot.get("gpu_vram_used_mb")
        if total is not None and used is not None:
            return int(total) - int(used)
    except Exception:
        pass
    return None


def _click_xy(x: int, y: int) -> None:
    import pyautogui

    pyautogui.click(int(x), int(y))


def _visible_windows() -> list[tuple[int, int, tuple[int, int, int, int]]]:
    """Visible top-level windows as (hwnd, pid, rect) in z-order."""
    out: list[tuple[int, int, tuple[int, int, int, int]]] = []
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def callback(hwnd, _lparam):
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                rect = wintypes.RECT()
                if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    return True
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                out.append((
                    int(hwnd), int(pid.value),
                    (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
                ))
            except Exception:
                pass
            return True

        callback_ref = proc_type(callback)
        user32.EnumWindows(callback_ref, 0)
    except Exception:
        pass
    return out


def _assign_pids(candidates: list[Candidate]) -> None:
    """Fill pid=0 candidates with the pid of the window at their center."""
    todo = [c for c in candidates if not c.pid]
    if not todo:
        return
    windows = _visible_windows()
    if not windows:
        return
    for cand in todo:
        best_key = None
        best_pid = 0
        for _hwnd, pid, (l, t, r, b) in windows:
            overlap = max(0, min(cand.x + cand.w, r) - max(cand.x, l)) * max(
                0, min(cand.y + cand.h, b) - max(cand.y, t)
            )
            if overlap <= 0:
                continue
            key = (overlap, -((r - l) * (b - t)))
            if best_key is None or key > best_key:
                best_key, best_pid = key, pid
        if best_pid:
            cand.pid = best_pid


def _find_window_by_pid(pid: int) -> int:
    """Largest visible top-level window owned by pid, or 0."""
    best_hwnd, best_area = 0, -1
    for hwnd, wpid, (l, t, r, b) in _visible_windows():
        if wpid == int(pid):
            area = (r - l) * (b - t)
            if area > best_area:
                best_hwnd, best_area = hwnd, area
    return best_hwnd


def _window_at_point(x: int, y: int) -> tuple[int, int]:
    """Topmost visible top-level window containing the point (EnumWindows
    returns z-order, so the first containing window wins).  Reliable with
    negative multi-monitor coordinates, unlike WindowFromPoint here."""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        found: list[tuple[int, int]] = []
        proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def callback(hwnd, _lparam):
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                rect = wintypes.RECT()
                if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    return True
                if rect.left <= x < rect.right and rect.top <= y < rect.bottom:
                    pid = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    found.append((int(hwnd), int(pid.value)))
                    return False
            except Exception:
                pass
            return True

        callback_ref = proc_type(callback)
        user32.EnumWindows(callback_ref, 0)
        if found:
            return found[0]
        # Fallback: WindowFromPoint with explicit argtypes.
        try:
            user32.WindowFromPoint.argtypes = [wintypes.POINT]
            user32.WindowFromPoint.restype = wintypes.HWND
            hwnd = int(user32.WindowFromPoint(wintypes.POINT(int(x), int(y))) or 0)
            if hwnd:
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                return hwnd, int(pid.value)
        except Exception:
            pass
        return (0, 0)
    except Exception:
        return (0, 0)


def _set_foreground(hwnd: int) -> None:
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.15)
        if user32.GetForegroundWindow() != hwnd:
            # Background-process foreground lock: attach our thread's input
            # to the *foreground* window's thread, retry, then detach.
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            current_thread = int(kernel32.GetCurrentThreadId())
            fg_thread = int(
                user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None) or 0
            )
            attached = False
            try:
                if fg_thread and fg_thread != current_thread:
                    attached = bool(
                        user32.AttachThreadInput(current_thread, fg_thread, True)
                    )
                user32.SetForegroundWindow(hwnd)
                time.sleep(0.15)
            finally:
                if attached:
                    user32.AttachThreadInput(current_thread, fg_thread, False)
    except Exception:
        pass


def _foreground_hwnd() -> int:
    try:
        return int(ctypes.WinDLL("user32", use_last_error=True).GetForegroundWindow() or 0)
    except Exception:
        return 0


def _foreground_pid() -> int:
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def _window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    try:
        rect = wintypes.RECT()
        if ctypes.WinDLL("user32", use_last_error=True).GetWindowRect(hwnd, ctypes.byref(rect)):
            return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:
        pass
    return None


def _post_click(hwnd: int, x: int, y: int) -> bool:
    """Deliver a click via WM_LBUTTONDOWN/UP posted to the window.

    Works even when the window is not foreground (no activation click is
    consumed), which makes it a good fallback for background processes."""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        pt = wintypes.POINT(int(x), int(y))
        if not user32.ScreenToClient(hwnd, ctypes.byref(pt)):
            return False
        lparam = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)
        user32.PostMessageW(hwnd, 0x0201, 1, lparam)  # WM_LBUTTONDOWN, MK_LBUTTON
        time.sleep(0.12)
        user32.PostMessageW(hwnd, 0x0202, 0, lparam)  # WM_LBUTTONUP
        return True
    except Exception:
        return False


def _activate_window_at(x: int, y: int, expected_pid: int = 0) -> bool:
    """Foreground the window at the click point so the click isn't swallowed
    by activation.  Returns False when a different process now covers the
    point (stale target), meaning nothing should be clicked."""
    hwnd, pid_at = _window_at_point(x, y)
    if expected_pid and pid_at and pid_at != int(expected_pid):
        return False
    if hwnd:
        _set_foreground(hwnd)
    return True


def _activate_hint_window(hint: str) -> bool:
    """Foreground the top-level window whose title matches the app hint."""
    _rect, _pid, hwnd = _hint_window_info(hint)
    if hwnd:
        _set_foreground(hwnd)
        time.sleep(0.4)
        return True
    return False


def _is_destructive(name: str) -> bool:
    words = set(re.findall(r"[a-z]+", str(name or "").lower()))
    return bool(words & permissions.DESTRUCTIVE_BUTTONS)


def click_target(
    query: str,
    *,
    dry_run: bool = False,
    confirm: Callable[[str], bool] | None = None,
    confirmed: bool = False,
    force: bool = False,
    in_game: bool | None = None,
    use_vision: bool = False,
    out_dir: str | Path | None = None,
    monitors: list[int] | None = None,
) -> dict[str, Any]:
    """Resolve ``query`` on screen and click it (or plan only in dry-run)."""
    result: dict[str, Any] = {
        "ok": False, "clicked": False, "dry_run": dry_run, "query": str(query),
        "method": "", "candidate": None, "global_x": None, "global_y": None,
        "tier": 1, "message": "", "annotated": {}, "vision_model": None,
        "monitors": [],
    }
    game_active = in_game
    if game_active is None:
        try:
            import context_guard

            game_active = bool(context_guard.detect_game_mode().get("in_game"))
        except Exception:
            game_active = False
    result["in_game"] = bool(game_active)
    if game_active and not force:
        result["blocked"] = True
        result["message"] = "Blocked."
        result["detail"] = "Screen clicking is blocked while a game is active."
        return result

    _pre_hint = re.search(r"\bon\s+(?:the\s+)?(.+)$", _normalize(str(query)))
    if _pre_hint:
        try:
            _activate_hint_window(_pre_hint.group(1).strip())
        except Exception:
            pass
    captures = capture_monitors(monitors)
    result["monitors"] = [
        {"index": c.index, "left": c.left, "top": c.top, "width": c.width, "height": c.height}
        for c in captures
    ]
    if not captures:
        result["message"] = "No monitors could be captured."
        return result
    core_query = _core_query(str(query))
    hint_match = re.search(r"\bon\s+(?:the\s+)?(.+)$", _normalize(str(query)))
    query_hint = hint_match.group(1).strip() if hint_match else ""
    hint_rect = None
    scoped_captures = captures
    if query_hint:
        try:
            hint_rect = _find_hint_window(captures, query_hint)
        except Exception:
            hint_rect = None
        if hint_rect:
            _hx, _hy = (hint_rect[0] + hint_rect[2]) // 2, (hint_rect[1] + hint_rect[3]) // 2
            _scoped = [
                c for c in captures
                if c.left <= _hx < c.left + c.width and c.top <= _hy < c.top + c.height
            ]
            if _scoped:
                scoped_captures = _scoped
    candidates = collect_candidates(
        scoped_captures, query_hint=query_hint, match_query=core_query,
        use_ocr_fallback=False,
    )
    result["candidate_count"] = len(candidates)
    annotated = annotate_captures(captures, candidates, out_dir=out_dir)
    result["annotated"] = annotated

    candidate = resolve_direct(core_query, candidates)
    method = "direct"
    icons_present = False
    vision_enabled = use_vision or os.environ.get("JARVIS_SCREEN_VISION", "").strip().lower() in {"1", "true", "yes"}
    if candidate is None and query_hint and hint_rect:
        # Icon-only controls (e.g. Discord's Deafen button) expose no UIA or
        # OCR candidates; detect icon boxes in the hinted app's bottom strip
        # up front so the crop-vision pass can run before expensive OCR.
        if True:
            icon_extra: list[Candidate] = []
            hint_pid = _find_hint_window_pid(query_hint)
            for capture in captures:
                found_icons = _icon_candidates(capture, hint_rect)
                for cand in found_icons:
                    cand.pid = hint_pid
                icon_extra.extend(found_icons)
            if icon_extra:
                icons_present = True
                candidates = candidates + icon_extra
                for index, cand in enumerate(candidates, start=1):
                    cand.cid = index
                result["candidate_count"] = len(candidates)
                annotated = annotate_captures(captures, candidates, out_dir=out_dir)
                result["annotated"] = annotated
    if candidate is None and not (icons_present and vision_enabled):
        # OCR merge: UIA found candidates on this desktop, so the per-monitor
        # OCR fallback never ran — text targets (window titles, labeled
        # buttons) may still be visible to OCR.  Merge and retry direct.
        ocr_extra: list[Candidate] = []
        ocr_caps = captures
        if hint_rect:
            _hx, _hy = (hint_rect[0] + hint_rect[2]) // 2, (hint_rect[1] + hint_rect[3]) // 2
            _scoped = [
                c for c in captures
                if c.left <= _hx < c.left + c.width and c.top <= _hy < c.top + c.height
            ]
            if _scoped:
                ocr_caps = _scoped
        for capture in ocr_caps:
            if any(c.source == "ocr" and c.monitor_index == capture.index for c in candidates):
                continue
            ocr_found = _ocr_candidates(capture, region=hint_rect)
            for cand in ocr_found:
                cx, cy = cand.center_global
                duplicate = any(
                    abs(cand.x - other.x) < 12
                    and abs(cand.y - other.y) < 12
                    and cand.monitor_index == other.monitor_index
                    for other in candidates
                )
                if not duplicate:
                    ocr_extra.append(cand)
        if ocr_extra:
            candidates = candidates + ocr_extra
            for index, cand in enumerate(candidates, start=1):
                cand.cid = index
            result["candidate_count"] = len(candidates)
            annotated = annotate_captures(captures, candidates, out_dir=out_dir)
            result["annotated"] = annotated
            candidate = resolve_direct(core_query, candidates)
            if candidate is not None:
                method = "ocr-direct"
    if candidate is None and query_hint and not icons_present:
        # Icon-only controls (e.g. Discord's Deafen button) expose no UIA or
        # OCR candidates; detect icon boxes in the hinted app's bottom strip
        # so the vision model has something to choose between.
        try:
            hint_rect = _find_hint_window(captures, query_hint)
        except Exception:
            hint_rect = None
        if hint_rect:
            icon_extra: list[Candidate] = []
            hint_pid = _find_hint_window_pid(query_hint)
            for capture in captures:
                found_icons = _icon_candidates(capture, hint_rect)
                for cand in found_icons:
                    cand.pid = hint_pid
                icon_extra.extend(found_icons)
            if icon_extra:
                candidates = candidates + icon_extra
                for index, cand in enumerate(candidates, start=1):
                    cand.cid = index
                result["candidate_count"] = len(candidates)
                annotated = annotate_captures(captures, candidates, out_dir=out_dir)
                result["annotated"] = annotated
    if candidate is None and (use_vision or os.environ.get("JARVIS_SCREEN_VISION", "").strip().lower() in {"1", "true", "yes"}):
        free_mb = _gpu_free_mb()
        result["vram_free_mb"] = free_mb
        if free_mb is not None and free_mb < _MIN_FREE_VRAM_MB and not force:
            # Ollama runs one loaded model here: unload others (e.g. the
            # text model a previous LLM turn left loaded), then re-check.
            try:
                import context_guard

                context_guard.unload_idle_models(keep_model=select_vision_model())
                if hasattr(context_guard, "invalidate_caches"):
                    context_guard.invalidate_caches()
                context_guard._gpu_cache = None  # drop the stale snapshot
                time.sleep(1.0)
                free_mb = _gpu_free_mb()
                result["vram_free_mb"] = free_mb
            except Exception:
                pass
        if free_mb is not None and free_mb < _MIN_FREE_VRAM_MB and not force:
            result["message"] = "Not enough free VRAM for the vision model; direct matching only."
            return result
        ensured = ensure_vision_model(allow_pull=True)
        result["vision_model"] = ensured.get("model")
        if not ensured.get("ok"):
            result["message"] = ensured.get("message", "Vision model unavailable.")
            return result
        # Zoomed crop pass first when icon boxes exist in the hinted app's
        # control strip — far more reliable than picking from 150+ boxes.
        crop_attempted = False
        if hint_rect:
            for capture in captures:
                icons = [
                    c for c in candidates
                    if c.source == "icon" and c.monitor_index == capture.index
                ]
                if not icons:
                    continue
                crop_attempted = True
                picked = _resolve_vision_crop(
                    capture, hint_rect, icons, _canonical_query_text(str(query)), model=ensured["model"]
                )
                if picked is not None:
                    candidate = picked
                    method = "vision-icon"
                    break
        if candidate is None and not crop_attempted:
            candidate, model_used = resolve_vision(_canonical_query_text(str(query)), captures, candidates, annotated, model=ensured["model"])
            result["vision_model"] = model_used
            method = "vision"
            # Hallucination guard: a full-image vision pick that is OCR text
            # with no textual relation to the request is almost certainly a
            # misread of background text (chat lines etc.), not the target.
            if (
                candidate is not None
                and candidate.source == "ocr"
                and direct_score(core_query, candidate) < 50
            ):
                result["vision_rejected"] = candidate.to_dict()
                candidate = None
    if candidate is None and query_hint and hint_rect:
        # Expansion (last resort): scoped app didn't contain it; widen the
        # search to the remaining monitors/windows, then OCR there.
        _remaining = [c for c in captures if c not in scoped_captures]
        if _remaining:
            try:
                extra = collect_candidates(
                    _remaining, query_hint="", match_query=core_query,
                    use_ocr_fallback=False,
                )
            except Exception:
                extra = []
            merged = [
                cand for cand in extra
                if not any(
                    abs(cand.x - o.x) < 12 and abs(cand.y - o.y) < 12
                    and cand.monitor_index == o.monitor_index
                    for o in candidates
                )
            ]
            if merged:
                candidates = candidates + merged
                for index, cand in enumerate(candidates, start=1):
                    cand.cid = index
                result["candidate_count"] = len(candidates)
                annotated = annotate_captures(captures, candidates, out_dir=out_dir)
                result["annotated"] = annotated
                candidate = resolve_direct(core_query, candidates)
                if candidate is not None:
                    method = "direct-expansion"
            if candidate is None:
                ocr_extra = []
                for capture in _remaining:
                    if any(c.source == "ocr" and c.monitor_index == capture.index for c in candidates):
                        continue
                    for cand in _ocr_candidates(capture):
                        if not any(
                            abs(cand.x - o.x) < 12 and abs(cand.y - o.y) < 12
                            and cand.monitor_index == o.monitor_index
                            for o in candidates
                        ):
                            ocr_extra.append(cand)
                if ocr_extra:
                    candidates = candidates + ocr_extra
                    for index, cand in enumerate(candidates, start=1):
                        cand.cid = index
                    result["candidate_count"] = len(candidates)
                    annotated = annotate_captures(captures, candidates, out_dir=out_dir)
                    result["annotated"] = annotated
                    candidate = resolve_direct(core_query, candidates)
                    if candidate is not None:
                        method = "ocr-direct"
    if candidate is None:
        result["message"] = f"I couldn't find '{query}' on any monitor."
        return result

    _assign_pids(candidates)
    result["method"] = method
    result["candidate"] = candidate.to_dict()
    cx, cy = candidate.center_global
    result["global_x"], result["global_y"] = cx, cy

    destructive = _is_destructive(candidate.name) or _is_destructive(query)
    decision = permissions.classify(
        "screen_click", details={"target": candidate.name, "query": str(query), "destructive": destructive}
    )
    result["tier"] = int(decision.tier)
    label = candidate.name or str(query)
    readback = f"Click {label} at ({cx}, {cy}) on monitor {candidate.monitor_index}?"
    prompt = permissions.confirmation_prompt(decision, readback)
    result["prompt"] = prompt
    if dry_run:
        result["ok"] = True
        result["message"] = (
            f"Dry run: would click {label} at global ({cx}, {cy}) via {method}."
            + (f" {prompt}" if decision.tier >= 3 else "")
        )
        return result
    if decision.tier >= 3:
        if not permissions.authorize(decision, confirm=confirm, readback=readback, confirmed=confirmed):
            if confirm is None and not confirmed:
                result["needs_confirmation"] = True
                result["message"] = prompt
            else:
                result["message"] = "Cancelled."
            return result
    hwnd_at, pid_at = _window_at_point(cx, cy)
    covered = bool(candidate.pid and pid_at and pid_at != int(candidate.pid))
    if covered:
        # Covered since capture: foreground the candidate's own window and
        # re-check before clicking anything.
        hwnd2 = _find_window_by_pid(int(candidate.pid))
        if hwnd2:
            _set_foreground(hwnd2)
            time.sleep(0.3)
            hwnd_at, pid_at = _window_at_point(cx, cy)
            covered = bool(pid_at and pid_at != int(candidate.pid))
    if covered:
        # Still covered: post the click directly to the target window
        # (single delivery, bypasses activation/cover entirely).
        target_hwnd = _find_window_by_pid(int(candidate.pid)) if candidate.pid else 0
        if target_hwnd and _post_click(target_hwnd, cx, cy):
            result["ok"] = True
            result["clicked"] = True
            result["message"] = f"Clicked {label} at ({cx}, {cy})."
            return result
        result["message"] = "The target window moved or was covered; nothing was clicked."
        return result
    activated = bool(pid_at) and _foreground_pid() == pid_at
    if hwnd_at and not activated:
        _set_foreground(hwnd_at)
        activated = bool(pid_at) and _foreground_pid() == pid_at
    try:
        if hwnd_at and not activated:
            # Foreground lock won: spend the activation click on the title
            # bar (harmless), then verify before touching the target.
            rect = _window_rect(hwnd_at)
            if rect:
                _click_xy((rect[0] + rect[2]) // 2, rect[1] + 10)
                time.sleep(0.4)
                activated = bool(pid_at) and _foreground_pid() == pid_at
        if not activated and hwnd_at:
            # Still not foreground: deliver one posted click instead of a
            # second SendInput click (which could double-toggle buttons).
            if not _post_click(hwnd_at, cx, cy):
                _click_xy(cx, cy)
        else:
            _click_xy(cx, cy)
    except Exception as exc:
        result["message"] = f"Click failed: {exc}"
        return result
    result["ok"] = True
    result["clicked"] = True
    result["message"] = f"Clicked {label} at ({cx}, {cy})."
    return result


def _main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis dual-monitor scan & click (Phase 3)")
    parser.add_argument("query", nargs="*", help='target text, e.g. "Settings button"')
    parser.add_argument("--monitor", type=int, action="append", default=None, help="monitor index (repeatable; default: all)")
    parser.add_argument("--dry-run", action="store_true", help="capture/annotate/resolve only; never click")
    parser.add_argument("--vision", action="store_true", help="allow the Ollama vision model fallback")
    parser.add_argument("--force", action="store_true", help="bypass the in-game block")
    parser.add_argument("--yes", action="store_true", help="auto-approve confirmations (CLI only)")
    parser.add_argument("--out-dir", default=None)
    parser.add_argument("--scan-apps", action="store_true", help="scan both monitors for apps and write the manifest")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.scan_apps:
        manifest = scan_apps()
        counts: dict[int, int] = {}
        for app in manifest.get("apps", []):
            counts[int(app.get("monitor", 0))] = counts.get(int(app.get("monitor", 0)), 0) + 1
        payload = {"ok": True, "apps": len(manifest.get("apps", [])), "by_monitor": counts,
                   "path": str(apps_manifest_path())}
        print(json.dumps(payload, indent=2) if args.json else f"Scanned manifest: {payload['apps']} apps {counts} -> {payload['path']}")
        return 0
    query = " ".join(args.query).strip()
    if not query and not args.monitor:
        parser.print_help()
        return 2

    def cli_confirm(prompt: str) -> bool:
        print(f"[confirm] {prompt}")
        if args.yes:
            return True
        try:
            answer = input(">>> ").strip().lower()
        except EOFError:
            return False
        return answer in {"yes", "confirm", "y"}

    started = time.time()
    try:
        if query:
            result = click_target(
                query,
                dry_run=args.dry_run,
                confirm=cli_confirm,
                confirmed=args.yes,
                force=args.force,
                use_vision=args.vision,
                out_dir=args.out_dir,
                monitors=args.monitor,
            )
        else:
            captures = capture_monitors(args.monitor)
            candidates = collect_candidates(captures)
            annotated = annotate_captures(captures, candidates, out_dir=args.out_dir)
            result = {
                "ok": True,
                "monitors": [{"index": c.index, "left": c.left, "top": c.top, "width": c.width, "height": c.height} for c in captures],
                "candidate_count": len(candidates),
                "annotated": annotated,
                "message": f"Captured {len(captures)} monitor(s), {len(candidates)} candidate(s).",
            }
    except Exception as exc:
        result = {"ok": False, "message": f"Screen scan failed: {exc}"}
    result["elapsed_s"] = round(time.time() - started, 2)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(result.get("message", ""))
        for mon in result.get("monitors", []):
            print(f"  monitor {mon['index']}: {mon['width']}x{mon['height']} at ({mon['left']}, {mon['top']})")
        if result.get("annotated"):
            for idx, path in result["annotated"].items():
                print(f"  annotated monitor {idx}: {path}")
        if result.get("candidate"):
            print(f"  target: {result['candidate']}")
        if result.get("global_x") is not None:
            print(f"  global coords: ({result['global_x']}, {result['global_y']})")
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(_main())
