"""Discord integration for Jarvis Pilot: local hotkeys, full RPC control, and bot actions.

Three layers, each strictly optional:

* **Baseline hotkey control** (always available, no token needed): Jarvis
  focuses the Discord desktop window (launching it if necessary) and presses
  the user's mute or deafen hotkey.  Discord's defaults are Ctrl+Shift+M
  (mute) and Ctrl+Shift+D (deafen); they can be overridden in Settings (env
  ``JARVIS_DISCORD_MUTE_HOTKEY`` / ``JARVIS_DISCORD_DEAFEN_HOTKEY``).
* **Full RPC control** (opt-in, needs the user's own Discord application
  Client ID): a persistent local bridge (``discord_rpc_service.py``) keeps an
  authenticated Discord RPC connection open for state-aware mute/deafen,
  joining/leaving voice channels, volume, push-to-talk, camera, screenshare
  and soundboard sounds.  If the bridge or Discord is unavailable, mute and
  deafen fall back to the hotkeys above.
* **Bot actions** (opt-in, needs a bot token stored privately by the Settings
  app): send/read messages, invites, channel creation and server listings go
  through Discord's REST API via ``discord_bot.py``.

Discord's RPC only lets one app modify voice settings at a time and resets
them when that app disconnects, which is why the bridge stays running while
RPC control is enabled.  OAuth tokens live in ``discord_token.json`` and the
bot token in ``discord_bot_token.json``; neither file is ever written to
``integrations.json``, the repository, logs, or spoken replies.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import re
import secrets
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

DEFAULT_MUTE_HOTKEY = "ctrl+shift+m"
DEFAULT_DEAFEN_HOTKEY = "ctrl+shift+d"
ENV_MUTE_HOTKEY = "JARVIS_DISCORD_MUTE_HOTKEY"
ENV_DEAFEN_HOTKEY = "JARVIS_DISCORD_DEAFEN_HOTKEY"

TOKEN_URL = "https://discord.com/api/oauth2/token"
TOKEN_FILE = "discord_token.json"
BOT_TOKEN_FILE = "discord_bot_token.json"
RPC_SCOPES = (
    "rpc",
    "rpc.voice.read",
    "rpc.voice.write",
    "rpc.video.write",
    "rpc.screenshare.write",
)
# The RPC AUTHORIZE call over IPC must not send redirect_uri; Discord uses the
# application's first registered redirect, and the token exchange must name
# that same URI. Register exactly this (no trailing slash, no port) first.
RPC_REDIRECT_URI = "http://127.0.0.1"
DEFAULT_TIMEOUT = 15.0
TOKEN_REFRESH_MARGIN = 90.0
DEFAULT_AUTHORIZE_TIMEOUT = 180.0
CLIENT_ID_RE = re.compile(r"^\d{15,25}$")
_SNOWFLAKE_RE = re.compile(r"^\d{15,25}$")
_VOICE_CHANNEL_TYPES = frozenset({2, 13})

_FALSE_VALUES = {"0", "false", "no", "off", "disabled"}


class DiscordError(RuntimeError):
    """User-facing Discord failure (never contains tokens or secrets)."""


class OAuthFlowError(DiscordError):
    """Failure while authorizing or exchanging Discord OAuth tokens."""


# ---------------------------------------------------------------------------
# local configuration + private token storage
# ---------------------------------------------------------------------------


def config_home(home: str | Path | None = None) -> Path:
    if home is not None:
        return Path(home).expanduser()
    override = os.environ.get("OPENJARVIS_HOME", "").strip()
    return Path(override).expanduser() if override else Path.home() / ".openjarvis"


def _flag(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if not text:
        return default
    return text not in _FALSE_VALUES


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


_WRITE_LOCK = threading.RLock()


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    with _WRITE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        temporary = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(payload, indent=2) + "\n")
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            try:
                os.chmod(temporary, 0o600)
            except OSError:
                pass
            if os.name == "nt":
                user = os.environ.get("USERNAME", "").strip()
                if user:
                    try:
                        subprocess.run(
                            [
                                "icacls",
                                str(temporary),
                                "/inheritance:r",
                                "/grant:r",
                                f"{user}:F",
                            ],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=10,
                            creationflags=0x08000000,
                            check=False,
                        )
                    except Exception:
                        pass
            os.replace(temporary, path)
        except Exception:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise


def load_discord_config(home: str | Path | None = None) -> dict[str, Any]:
    """Read non-secret Discord preferences from ``integrations.json``."""
    path = config_home(home) / "integrations.json"
    payload = _read_json(path)
    enabled = True
    if "discord_enabled" in payload:
        raw = payload.get("discord_enabled")
        if isinstance(raw, bool):
            enabled = raw
        elif raw is not None:
            enabled = str(raw).strip().lower() not in _FALSE_VALUES
    client_id = re.sub(r"\s+", "", str(payload.get("discord_client_id") or ""))
    return {
        "enabled": enabled,
        "rpc_enabled": _flag(payload.get("discord_rpc_enabled"), False),
        "client_id": client_id,
        "bot_enabled": _flag(payload.get("discord_bot_enabled"), False),
        "default_guild": str(payload.get("discord_default_guild") or "").strip(),
    }


def _persist_integrations(home: str | Path | None, updates: dict[str, Any]) -> None:
    """Merge a few non-secret keys into integrations.json (connect flow)."""
    path = config_home(home) / "integrations.json"
    payload = _read_json(path)
    changed = False
    for key, value in updates.items():
        if payload.get(key) != value:
            payload[key] = value
            changed = True
    if changed:
        _write_private_json(path, payload)


def client_id_error(client_id: Any) -> str | None:
    """Human-readable problem with a pasted Discord Application ID, or None."""
    cid = re.sub(r"\s+", "", str(client_id or ""))
    if not cid:
        return "Enter your Discord Client ID (Application ID) before connecting."
    if not CLIENT_ID_RE.match(cid):
        return (
            "That doesn't look like a Discord Client ID. Copy the Application ID from "
            "the Discord Developer Portal (it is a long number)."
        )
    return None


def _token_path(home: str | Path | None = None) -> Path:
    return config_home(home) / TOKEN_FILE


def read_tokens(home: str | Path | None = None) -> dict[str, Any] | None:
    payload = _read_json(_token_path(home))
    return payload or None


def write_tokens(home: str | Path | None, tokens: dict[str, Any]) -> None:
    _write_private_json(_token_path(home), dict(tokens))


def clear_tokens(home: str | Path | None = None) -> None:
    try:
        _token_path(home).unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def has_tokens(home: str | Path | None = None) -> bool:
    tokens = read_tokens(home) or {}
    return bool(
        str(tokens.get("refresh_token") or "").strip()
        or str(tokens.get("access_token") or "").strip()
    )


def has_bot_token(home: str | Path | None = None) -> bool:
    payload = _read_json(config_home(home) / BOT_TOKEN_FILE)
    return bool(str(payload.get("token") or "").strip())


def redact_secrets(text: Any, home: str | Path | None = None) -> str:
    """Replace any stored Discord token that appears in ``text``."""
    result = str(text or "")
    values: list[str] = []
    tokens = read_tokens(home) or {}
    values.append(str(tokens.get("access_token") or ""))
    values.append(str(tokens.get("refresh_token") or ""))
    bot = _read_json(config_home(home) / BOT_TOKEN_FILE)
    values.append(str(bot.get("token") or ""))
    for value in values:
        value = value.strip()
        if value and value in result:
            result = result.replace(value, "[redacted]")
    return result


def hotkey_for_action(action: str) -> str:
    name = str(action or "").strip().lower()
    if name in {"deafen", "undeafen"}:
        raw = os.environ.get(ENV_DEAFEN_HOTKEY, "").strip()
        return raw or DEFAULT_DEAFEN_HOTKEY
    raw = os.environ.get(ENV_MUTE_HOTKEY, "").strip()
    return raw or DEFAULT_MUTE_HOTKEY


# ---------------------------------------------------------------------------
# OAuth helpers (Authorization Code + PKCE, public client)
# ---------------------------------------------------------------------------


def _default_open(request: urllib.request.Request, timeout: float):
    return urllib.request.urlopen(request, timeout=timeout)


_open = _default_open


def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[int, Any]:
    """One HTTP request returning ``(status, decoded_json)``; errors stay token-free."""
    request = urllib.request.Request(
        url, data=body, headers=headers or {}, method=method
    )
    try:
        with _open(request, timeout) as response:
            raw = response.read()
            status = int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        try:
            raw = exc.read()
        except Exception:
            raw = b""
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        raise DiscordError(
            f"Could not reach Discord ({str(reason)[:120]}). Check your internet connection."
        ) from None
    except TimeoutError:
        raise DiscordError("Discord did not respond in time. Try again.") from None
    except OSError as exc:
        raise DiscordError(f"Could not reach Discord ({str(exc)[:120]}).") from None
    decoded: Any = None
    if raw:
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except Exception:
            decoded = None
    return status, decoded


def _form_request(
    method: str,
    url: str,
    fields: dict[str, str],
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[int, Any]:
    body = urllib.parse.urlencode(fields).encode("utf-8")
    return _http_request(
        method,
        url,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": "JarvisPilot/1.0",
        },
        body=body,
        timeout=timeout,
    )


def _oauth_error(payload: Any, status: int) -> str:
    if isinstance(payload, dict):
        code = str(payload.get("error") or "").strip()
        description = str(payload.get("error_description") or "").strip()
        if "redirect" in f"{code} {description}".lower():
            return (
                "Discord rejected the redirect URI. In the Discord Developer Portal "
                "\u2192 OAuth2 \u2192 Redirects, add http://127.0.0.1 and put it first "
                "in the list, then click Connect Discord again."
            )
        if description:
            return f"Discord authorization failed ({code or status}): {description[:160]}"
        if code:
            return f"Discord authorization failed ({code}, HTTP {status})."
    return f"Discord authorization failed (HTTP {status})."


def _with_timing(payload: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
    result = dict(payload)
    stamp = time.time() if now is None else float(now)
    result["obtained_at"] = stamp
    try:
        expires_in = float(result.get("expires_in") or 604800)
    except (TypeError, ValueError):
        expires_in = 604800.0
    result["expires_at"] = stamp + max(60.0, expires_in)
    return result


def create_pkce_pair() -> tuple[str, str]:
    """Return ``(code_verifier, code_challenge)`` for the PKCE S256 method."""
    verifier = secrets.token_urlsafe(64)[:96]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def exchange_code(
    client_id: str,
    code: str,
    code_verifier: str,
    redirect_uri: str = "",
    *,
    timeout: float = DEFAULT_TIMEOUT,
    now: float | None = None,
) -> dict[str, Any]:
    """Exchange the RPC AUTHORIZE code for OAuth tokens (public client, no secret)."""
    fields = {
        "client_id": str(client_id or "").strip(),
        "grant_type": "authorization_code",
        "code": str(code or "").strip(),
        "code_verifier": str(code_verifier or "").strip(),
    }
    redirect = str(redirect_uri or "").strip()
    if redirect:
        fields["redirect_uri"] = redirect
    status, payload = _form_request("POST", TOKEN_URL, fields, timeout=timeout)
    if status != 200 or not isinstance(payload, dict) or not payload.get("access_token"):
        raise OAuthFlowError(_oauth_error(payload, status))
    return _with_timing(payload, now=now)


def refresh_access_token(
    client_id: str,
    refresh_token: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    now: float | None = None,
) -> dict[str, Any]:
    status, payload = _form_request(
        "POST",
        TOKEN_URL,
        {
            "client_id": str(client_id or "").strip(),
            "grant_type": "refresh_token",
            "refresh_token": str(refresh_token or "").strip(),
        },
        timeout=timeout,
    )
    if status != 200 or not isinstance(payload, dict) or not payload.get("access_token"):
        raise OAuthFlowError(
            "Discord authorization expired. Reconnect Discord in Jarvis Pilot Settings."
        )
    return _with_timing(payload, now=now)


def ensure_access_token(
    home: str | Path | None = None,
    *,
    force_refresh: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
) -> str:
    """Return a fresh RPC access token, refreshing and saving it when needed."""
    tokens = read_tokens(home) or {}
    access = str(tokens.get("access_token") or "").strip()
    try:
        expires_at = float(tokens.get("expires_at") or 0.0)
    except (TypeError, ValueError):
        expires_at = 0.0
    fresh = bool(access) and expires_at > time.time() + TOKEN_REFRESH_MARGIN
    if fresh and not force_refresh:
        return access
    refresh_token = str(tokens.get("refresh_token") or "").strip()
    if not refresh_token:
        raise OAuthFlowError(
            "Discord authorization expired. Reconnect Discord in Jarvis Pilot Settings."
        )
    cfg = load_discord_config(home)
    client_id = str(cfg.get("client_id") or "").strip()
    if not client_id:
        raise OAuthFlowError(
            "Discord is missing its Client ID. Open Jarvis Pilot Settings under Integrations."
        )
    refreshed = refresh_access_token(client_id, refresh_token, timeout=timeout)
    merged = dict(tokens)
    merged.update(refreshed)
    if not merged.get("refresh_token"):
        merged["refresh_token"] = refresh_token
    write_tokens(home, merged)
    return str(merged["access_token"])


# ---------------------------------------------------------------------------
# Windows window discovery / focus
# ---------------------------------------------------------------------------


def _user32():
    from ctypes import wintypes

    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_void_p]
    user32.keybd_event.restype = None
    return user32


_PROC_NAME_CACHE: dict[int, tuple[float, str]] = {}


def _process_name(pid: int) -> str:
    if pid <= 0:
        return ""
    now = time.monotonic()
    cached = _PROC_NAME_CACHE.get(pid)
    if cached is not None:
        ttl = 15.0 if cached[1] else 5.0
        if now - cached[0] < ttl:
            return cached[1]
    try:
        import psutil

        name = psutil.Process(pid).name().lower()
    except Exception:
        name = ""
    if len(_PROC_NAME_CACHE) >= 256:
        _PROC_NAME_CACHE.clear()
    _PROC_NAME_CACHE[pid] = (now, name)
    return name


def list_discord_windows() -> list[dict[str, Any]]:
    """Visible top-level windows whose title or process looks like Discord."""
    if os.name != "nt":
        return []
    user32 = _user32()
    from ctypes import wintypes

    found: list[dict[str, Any]] = []
    proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def collect(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = int(user32.GetWindowTextLengthW(hwnd))
            if length <= 0:
                return True
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buffer, length + 1)
            title = buffer.value.strip()
            if not title:
                return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            exe = _process_name(int(pid.value))
            title_match = bool(re.search(r"\bdiscord\b", title, re.IGNORECASE))
            process_match = exe == "discord.exe" or exe.startswith("discord")
            if title_match or process_match:
                score = 0
                if process_match:
                    score += 10
                if title.strip().lower() == "discord":
                    score += 5
                if title_match:
                    score += 3
                found.append(
                    {
                        "hwnd": int(hwnd),
                        "pid": int(pid.value),
                        "title": title,
                        "process": exe,
                        "score": score,
                    }
                )
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(proc_type(collect), 0)
    except Exception:
        return []
    found.sort(key=lambda item: item["score"], reverse=True)
    return found


def find_discord_window() -> int | None:
    windows = list_discord_windows()
    return int(windows[0]["hwnd"]) if windows else None


def focus_window(hwnd: int) -> bool:
    if os.name != "nt" or not hwnd:
        return False
    try:
        user32 = _user32()
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        else:
            user32.ShowWindow(hwnd, 5)  # SW_SHOW
        # A tap of Alt lets a background process take the foreground.
        user32.keybd_event(0x12, 0, 0, None)
        user32.keybd_event(0x12, 0, 0x0002, None)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.05)
        return int(user32.GetForegroundWindow() or 0) == int(hwnd)
    except Exception:
        return False


def launch_discord() -> bool:
    """Best-effort launch via the app catalog, then the discord: protocol."""
    try:
        import process_manager

        outcome = process_manager.open_app("Discord")
        if outcome.get("ok"):
            return True
    except Exception:
        pass
    try:
        if os.name == "nt":
            os.startfile("discord:")  # type: ignore[attr-defined]
            return True
    except Exception:
        pass
    return False


# ---------------------------------------------------------------------------
# baseline hotkey control
# ---------------------------------------------------------------------------


def _send_hotkey_control(
    name: str,
    *,
    finder: Callable[[], int | None] | None = None,
    focuser: Callable[[int], bool] | None = None,
    launcher: Callable[[], bool] | None = None,
    hotkey_sender: Callable[[str], bool] | None = None,
    sleep: Callable[[float], Any] = time.sleep,
    launch_attempts: int = 10,
    launch_wait: float = 0.4,
) -> dict[str, Any]:
    """Focus Discord and toggle mute or deafen through its hotkey."""
    hotkey = hotkey_for_action(name)
    readable_hotkey = " + ".join(part.upper() for part in hotkey.split("+") if part.strip())
    group = "deafen" if name in {"deafen", "undeafen"} else "mute"
    find = finder or find_discord_window
    focus = focuser or focus_window
    launch = launcher or launch_discord
    sender = hotkey_sender
    if sender is None:
        try:
            from fast_actions import _send_hotkey as sender  # type: ignore[assignment]
        except Exception:
            sender = None
    hwnd = None
    try:
        hwnd = find()
    except Exception:
        hwnd = None
    launched = False
    if not hwnd:
        try:
            launched = bool(launch())
        except Exception:
            launched = False
        if not launched:
            return {
                "ok": False,
                "action": name,
                "message": "Discord isn't open and could not be launched automatically.",
            }
        for _ in range(max(1, int(launch_attempts))):
            sleep(launch_wait)
            try:
                hwnd = find()
            except Exception:
                hwnd = None
            if hwnd:
                break
        if not hwnd:
            return {
                "ok": False,
                "action": name,
                "message": "Discord was launched but its window did not appear in time. Try again in a moment.",
            }
    try:
        focused = bool(focus(int(hwnd)))
    except Exception:
        focused = False
    if not focused:
        return {
            "ok": False,
            "action": name,
            "message": "Could not bring the Discord window to the front. Click Discord once, then try again.",
        }
    sleep(0.25)
    if sender is None:
        return {
            "ok": False,
            "action": name,
            "message": "Discord hotkeys are unavailable on this system.",
        }
    try:
        sent = bool(sender(hotkey))
    except Exception:
        sent = False
    if not sent:
        return {
            "ok": False,
            "action": name,
            "message": f"Could not send the Discord {group} hotkey ({readable_hotkey}).",
            "hotkey": hotkey,
        }
    verb = "Deafen" if group == "deafen" else "Mute"
    return {
        "ok": True,
        "action": name,
        "hotkey": hotkey,
        "launched": launched,
        "message": f"{verb} toggled in Discord ({readable_hotkey}).",
    }


# ---------------------------------------------------------------------------
# full RPC control
# ---------------------------------------------------------------------------


def _service_module():
    import discord_rpc_service

    return discord_rpc_service


def _rpc_configured(home: str | Path | None = None) -> bool:
    cfg = load_discord_config(home)
    return bool(cfg["enabled"] and cfg["rpc_enabled"] and cfg["client_id"])


def _require_rpc_enabled(home: str | Path | None = None) -> dict[str, Any]:
    cfg = load_discord_config(home)
    if not cfg["enabled"]:
        raise DiscordError(
            "Discord commands are turned off in Jarvis Pilot Settings under Integrations."
        )
    if not cfg["rpc_enabled"] or not cfg["client_id"]:
        raise DiscordError(
            "Full Discord control (RPC) is turned off. Turn it on in Jarvis Pilot "
            "Settings under Integrations and click Connect Discord."
        )
    return cfg


def _rpc_call(
    cmd: str,
    args: dict[str, Any] | None = None,
    *,
    home: str | Path | None = None,
    timeout: float | None = None,
) -> Any:
    service = _service_module()
    try:
        running = service.ensure_running(home)
    except Exception:
        running = False
    if not running:
        raise service.DiscordServiceUnavailable(
            "Discord isn't connected yet. Open Jarvis Pilot Settings under Integrations "
            "and click Connect Discord."
        )
    if timeout is None:
        return service.call(cmd, args or {}, home=home)
    return service.call(cmd, args or {}, home=home, timeout=float(timeout))


def _friendly_rpc_error(exc: Any, home: str | Path | None = None) -> str:
    raw = redact_secrets(str(exc) or exc.__class__.__name__, home)
    if isinstance(exc, DiscordError):
        return raw
    code = getattr(exc, "code", None)
    try:
        code = int(code) if code is not None else None
    except (TypeError, ValueError):
        code = None
    name = str(getattr(exc, "name", "") or "")
    if code == 4003 or name == "INVALID_GUILD":
        return "Discord couldn't find that server."
    if code == 4005 or name == "INVALID_CHANNEL":
        return "Discord couldn't find that channel."
    if code == 4006 or name == "INVALID_PERMISSIONS":
        return (
            "Discord didn't allow that command. Reconnect Discord in Jarvis Pilot "
            "Settings under Integrations, or check the bot's server permissions."
        )
    if code == 4007 or name == "INVALID_CLIENTID":
        return (
            "Discord rejected the Client ID. Check the Application ID in the "
            "Discord Developer Portal."
        )
    if code == 4009 or name == "INVALID_TOKEN":
        return (
            "Discord authorization is no longer valid. Reconnect Discord in Jarvis "
            "Pilot Settings under Integrations."
        )
    if code == 4011 or name == "INVALID_INVITE":
        return "Discord couldn't create an invite for that channel."
    if code == 4018 or name == "INVALID_SOUND":
        return "Discord couldn't find that soundboard sound."
    if code == 5001 or name == "SELECT_CHANNEL_TIMED_OUT":
        return "Discord timed out switching voice channels. Try again."
    if code == 5003 or name == "SELECT_VOICE_FORCE_REQUIRED":
        return "Discord needs confirmation to switch voice channels. Try again."
    if code == 5011 or name == "RATE_LIMITED":
        return "Discord is rate limiting requests. Try again in a moment."
    return raw or "Discord request failed."


def _voice_state_text(field: str, desired: bool) -> str:
    if field == "deaf":
        return "Deafened in Discord." if desired else "Undeafened in Discord."
    return "Muted in Discord." if desired else "Unmuted in Discord."


def _already_state_text(field: str, desired: bool) -> str:
    if field == "deaf":
        return (
            "You're already deafened in Discord."
            if desired
            else "You're already undeafened in Discord."
        )
    return (
        "Your microphone is already muted in Discord."
        if desired
        else "Your microphone is already unmuted in Discord."
    )


def _rpc_voice_control(name: str, home: str | Path | None = None) -> dict[str, Any]:
    """State-aware mute/unmute/deafen/undeafen through the RPC bridge."""
    service = _service_module()
    settings = service.call("GET_VOICE_SETTINGS", home=home)
    if not isinstance(settings, dict):
        raise DiscordError("Discord did not return its voice settings.")
    field = "deaf" if name in {"deafen", "undeafen"} else "mute"
    group = "deafen" if field == "deaf" else "mute"
    desired = name in {"mute", "deafen"}
    current = bool(settings.get(field))
    if current == desired:
        return {
            "ok": True,
            "action": name,
            "group": group,
            "via": "rpc",
            "state": desired,
            "changed": False,
            "message": _already_state_text(field, desired),
        }
    service.call("SET_VOICE_SETTINGS", {field: desired}, home=home)
    return {
        "ok": True,
        "action": name,
        "group": group,
        "via": "rpc",
        "state": desired,
        "changed": True,
        "message": _voice_state_text(field, desired),
    }


_RPC_DRY_PREVIEWS = {
    "mute": "Dry run: mute your microphone in Discord via RPC.",
    "unmute": "Dry run: unmute your microphone in Discord via RPC.",
    "deafen": "Dry run: deafen in Discord via RPC.",
    "undeafen": "Dry run: undeafen in Discord via RPC.",
}


def send_control(
    action: str,
    *,
    dry_run: bool = False,
    home: str | Path | None = None,
    finder: Callable[[], int | None] | None = None,
    focuser: Callable[[int], bool] | None = None,
    launcher: Callable[[], bool] | None = None,
    hotkey_sender: Callable[[str], bool] | None = None,
    sleep: Callable[[float], Any] = time.sleep,
    launch_attempts: int = 10,
    launch_wait: float = 0.4,
) -> dict[str, Any]:
    """Mute/unmute or deafen/undeafen in Discord.

    With full RPC control enabled and connected, the state is read first and
    set directly (so “mute” always ends muted).  When RPC is off, not
    configured, or the bridge/Discord is unavailable, the original hotkey
    toggle is used instead.
    """
    name = str(action or "").strip().lower()
    if name not in {"mute", "unmute", "deafen", "undeafen"}:
        return {"ok": False, "message": f"Unknown Discord control: {action}"}
    cfg = load_discord_config(home)
    if not cfg["enabled"]:
        return {
            "ok": False,
            "message": "Discord commands are turned off in Jarvis Pilot Settings under Integrations.",
        }
    rpc_ready = bool(cfg["rpc_enabled"] and cfg["client_id"])
    group = "deafen" if name in {"deafen", "undeafen"} else "mute"

    if dry_run:
        if rpc_ready:
            return {
                "ok": True,
                "dry_run": True,
                "action": name,
                "via": "rpc",
                "group": group,
                "message": _RPC_DRY_PREVIEWS[name],
            }
        hotkey = hotkey_for_action(name)
        readable_hotkey = " + ".join(part.upper() for part in hotkey.split("+") if part.strip())
        return {
            "ok": True,
            "dry_run": True,
            "action": name,
            "hotkey": hotkey,
            "message": f"Dry run: focus Discord and toggle {group} ({readable_hotkey}).",
        }

    hotkey_kwargs = {
        "finder": finder,
        "focuser": focuser,
        "launcher": launcher,
        "hotkey_sender": hotkey_sender,
        "sleep": sleep,
        "launch_attempts": launch_attempts,
        "launch_wait": launch_wait,
    }
    if not rpc_ready:
        return _send_hotkey_control(name, **hotkey_kwargs)

    service = None
    try:
        service = _service_module()
        running = bool(service.ensure_running(home))
    except Exception:
        running = False
    if running and service is not None:
        try:
            return _rpc_voice_control(name, home)
        except (service.DiscordServiceUnavailable, service.DiscordRPCConnectionError):
            pass
        except service.DiscordRPCError as exc:
            return {
                "ok": False,
                "action": name,
                "group": group,
                "via": "rpc",
                "message": _friendly_rpc_error(exc, home),
            }
        except Exception:
            pass
    result = dict(_send_hotkey_control(name, **hotkey_kwargs))
    result["via"] = "hotkey"
    result["fallback"] = True
    return result


def rpc_status(home: str | Path | None = None) -> dict[str, Any]:
    """Summarize RPC configuration, stored tokens, and bridge state (no secrets)."""
    cfg = load_discord_config(home)
    out: dict[str, Any] = {
        "enabled": bool(cfg["enabled"]),
        "rpc_enabled": bool(cfg["rpc_enabled"]),
        "client_id_set": bool(cfg["client_id"]),
        "tokens_present": has_tokens(home),
        "service_running": False,
        "ready": False,
        "user": None,
        "last_error": "",
        "bot_enabled": bool(cfg["bot_enabled"]),
        "bot_token_set": has_bot_token(home),
    }
    try:
        service = _service_module()
        if service.health(home) is not None:
            out["service_running"] = True
            info = service.status(home)
            status_obj = info.get("status") if isinstance(info, dict) else None
            if isinstance(status_obj, dict):
                out["ready"] = bool(status_obj.get("ready"))
                out["user"] = status_obj.get("user")
                out["last_error"] = str(status_obj.get("last_error") or "")
    except Exception:
        pass
    return out


def connect_rpc(
    home: str | Path | None = None,
    *,
    client_id: str = "",
    timeout: float = DEFAULT_AUTHORIZE_TIMEOUT,
    ensure_runner: Callable[..., bool] | None = None,
    reloader: Callable[..., bool] | None = None,
    status_probe: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run the Discord RPC AUTHORIZE flow, exchange the code, and save tokens.

    Discord shows an authorization prompt inside the desktop app; the user
    clicks Authorize there.  The public client exchanges the one-time code
    with PKCE (no client secret).  Returns the saved token payload.
    """
    cfg = load_discord_config(home)
    if not cfg["enabled"]:
        raise OAuthFlowError(
            "Discord commands are turned off in Jarvis Pilot Settings under Integrations."
        )
    cid = re.sub(r"\s+", "", str(client_id or cfg.get("client_id") or ""))
    problem = client_id_error(cid)
    if problem:
        raise OAuthFlowError(problem)
    # Persist the RPC toggle + Client ID so the bridge can start even if the
    # user clicked Connect before Save.
    _persist_integrations(
        home, {"discord_rpc_enabled": True, "discord_client_id": cid}
    )
    service = _service_module()
    runner = ensure_runner or service.ensure_running
    try:
        started = bool(runner(home, allow_unauthenticated=True, timeout=8.0))
    except Exception as exc:
        raise OAuthFlowError(
            "Could not start the Discord bridge: "
            + redact_secrets(str(exc)[:160], home)
        ) from None
    if not started:
        raise OAuthFlowError(
            "Could not start the Discord bridge. Make sure the Discord desktop app "
            "is running, then try again."
        )
    reload_fn = reloader or service.reload_service
    try:
        reload_fn(home)
    except Exception:
        pass

    verifier, challenge = create_pkce_pair()
    state = secrets.token_urlsafe(24)
    args = {
        "client_id": cid,
        "scopes": list(RPC_SCOPES),
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "timeout": float(timeout),
    }
    try:
        code = service.authorize_code(args, home=home, timeout=float(timeout))
    except Exception as exc:
        raise OAuthFlowError(_friendly_rpc_error(exc, home)) from None
    tokens = exchange_code(cid, code, verifier, RPC_REDIRECT_URI)
    if not isinstance(tokens, dict) or not str(tokens.get("access_token") or "").strip():
        raise OAuthFlowError("Discord did not return an access token.")
    write_tokens(home, tokens)
    try:
        reload_fn(home)
    except Exception:
        pass

    probe = status_probe or service.status
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        info = None
        try:
            info = probe(home, timeout=0.8)
        except TypeError:
            try:
                info = probe(home)
            except Exception:
                info = None
        except Exception:
            info = None
        status_obj = info.get("status") if isinstance(info, dict) else None
        if isinstance(status_obj, dict) and status_obj.get("ready"):
            break
        time.sleep(0.25)
    return tokens


def disconnect_rpc(
    home: str | Path | None = None,
    *,
    shutdown: Callable[..., bool] | None = None,
) -> None:
    """Forget stored RPC tokens and stop the local bridge."""
    clear_tokens(home)
    if shutdown is None:
        try:
            shutdown = _service_module().shutdown_service
        except Exception:
            shutdown = None
    if shutdown is not None:
        try:
            shutdown(home)
        except Exception:
            pass


# -- name matching helpers --------------------------------------------------


def _match_key(name: Any) -> str:
    text = str(name or "").strip()
    mention = re.fullmatch(r"<#(\d+)>", text)
    if mention:
        return mention.group(1)
    return re.sub(r"[^a-z0-9]+", "", text.lstrip("#").lower())


def _resolve_rpc_guild(guilds: list[dict[str, Any]], server: str) -> dict[str, Any] | None:
    raw = str(server or "").strip()
    if not raw:
        return None
    if _SNOWFLAKE_RE.match(raw):
        for guild in guilds:
            if str(guild.get("id") or "") == raw:
                return guild
        return {"id": raw, "name": raw}
    low = raw.lstrip("@").strip().lower()
    key = _match_key(raw)
    exact = [g for g in guilds if str(g.get("name") or "").strip().lower() == low]
    matches = exact or [g for g in guilds if key and _match_key(g.get("name")) == key]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = ", ".join(str(g.get("name") or g.get("id")) for g in matches[:4])
        raise DiscordError(
            f"More than one Discord server matches '{raw[:60]}' ({names}). "
            "Use the server ID or set a default server in Settings."
        )
    names = ", ".join(str(g.get("name") or g.get("id")) for g in guilds[:6])
    hint = f" Available servers: {names}." if names else ""
    raise DiscordError(f"I couldn't find a Discord server called '{raw[:60]}'.{hint}")


# -- RPC voice / call actions -----------------------------------------------


def join_voice(
    server: str = "", channel: str = "", *, home: str | Path | None = None
) -> dict[str, Any]:
    """Join a Discord voice channel by name or ID (state-aware via RPC)."""
    target = str(channel or "").strip()
    if not target:
        return {"ok": False, "message": "Tell me which Discord voice channel to join."}
    try:
        cfg = _require_rpc_enabled(home)
        mention = re.fullmatch(r"<#(\d+)>", target)
        bare = mention.group(1) if mention else target.lstrip("#").strip()
        if _SNOWFLAKE_RE.match(bare):
            _rpc_call(
                "SELECT_VOICE_CHANNEL",
                {
                    "channel_id": bare,
                    "timeout": 15,
                    "force": False,
                    "navigate": False,
                },
                home=home,
                timeout=25.0,
            )
            return {
                "ok": True,
                "channel_id": bare,
                "channel_name": bare,
                "guild_id": "",
                "guild_name": "",
                "message": "Joined the Discord voice channel.",
            }
        guilds_raw = _rpc_call("GET_GUILDS", home=home) or []
        guilds = [g for g in guilds_raw if isinstance(g, dict)] if isinstance(guilds_raw, list) else []
        server_raw = str(server or "").strip() or str(cfg.get("default_guild") or "").strip()
        if server_raw:
            guild = _resolve_rpc_guild(guilds, server_raw)
            candidates = [guild] if guild is not None else []
        else:
            candidates = guilds
        if not candidates:
            return {
                "ok": False,
                "message": "Discord didn't return any servers. Make sure Discord is open and connected.",
            }
        low = target.lstrip("#").strip().lower()
        key = _match_key(target)
        exact: list[dict[str, Any]] = []
        loose: list[dict[str, Any]] = []
        available: list[str] = []
        for guild in candidates:
            gid = str(guild.get("id") or "")
            if not gid:
                continue
            data = _rpc_call("GET_CHANNELS", {"guild_id": gid}, home=home) or {}
            channels = data.get("channels") if isinstance(data, dict) else data
            if not isinstance(channels, list):
                channels = []
            gname = str(guild.get("name") or gid)
            for entry in channels:
                if not isinstance(entry, dict):
                    continue
                try:
                    ctype = int(entry.get("type")) if entry.get("type") is not None else 2
                except (TypeError, ValueError):
                    ctype = 2
                if ctype not in _VOICE_CHANNEL_TYPES:
                    continue
                cid = str(entry.get("id") or "").strip()
                cname = str(entry.get("name") or "")
                if not cid:
                    continue
                available.append(cname)
                item = {"id": cid, "name": cname, "guild_id": gid, "guild_name": gname}
                if cname.strip().lower() == low:
                    exact.append(item)
                elif key and _match_key(cname) == key:
                    loose.append(item)
        matches = exact or loose
        if not matches:
            where = f" in {server_raw}" if server_raw else ""
            hint = (
                " Available voice channels: " + ", ".join(available[:10]) + "."
                if available
                else ""
            )
            return {
                "ok": False,
                "message": f"I couldn't find a Discord voice channel called '{target[:60]}'{where}.{hint}",
            }
        if len(matches) > 1:
            servers = ", ".join(sorted({str(m["guild_name"]) for m in matches}))
            return {
                "ok": False,
                "message": f"More than one Discord voice channel matches '{target[:60]}' (in {servers}). "
                "Include the server name or set a default server in Settings.",
            }
        chosen = matches[0]
        _rpc_call(
            "SELECT_VOICE_CHANNEL",
            {
                "channel_id": chosen["id"],
                "timeout": 15,
                "force": False,
                "navigate": False,
            },
            home=home,
            timeout=25.0,
        )
        return {
            "ok": True,
            "channel_id": chosen["id"],
            "channel_name": chosen["name"],
            "guild_id": chosen["guild_id"],
            "guild_name": chosen["guild_name"],
            "message": f"Joined voice channel #{chosen['name']} in {chosen['guild_name']} on Discord.",
        }
    except Exception as exc:
        return {"ok": False, "message": _friendly_rpc_error(exc, home)}


def leave_voice(*, home: str | Path | None = None) -> dict[str, Any]:
    try:
        _require_rpc_enabled(home)
        selected = _rpc_call("GET_SELECTED_VOICE_CHANNEL", home=home)
        if not selected:
            return {
                "ok": True,
                "already_left": True,
                "message": "You're not in a Discord voice call.",
            }
        _rpc_call(
            "SELECT_VOICE_CHANNEL",
            {"channel_id": None, "timeout": 15, "force": False, "navigate": False},
            home=home,
            timeout=25.0,
        )
        return {"ok": True, "message": "Left the Discord voice call."}
    except Exception as exc:
        return {"ok": False, "message": _friendly_rpc_error(exc, home)}


def set_volume(
    percent: int | float,
    *,
    target: str = "output",
    home: str | Path | None = None,
) -> dict[str, Any]:
    """Set Discord output volume (or microphone input volume) from 0 to 200%."""
    try:
        value = int(round(float(percent)))
    except (TypeError, ValueError):
        return {"ok": False, "message": "Tell me the Discord volume as a percentage."}
    value = max(0, min(200, value))
    kind = (
        "input"
        if str(target or "").strip().lower() in {"input", "mic", "microphone"}
        else "output"
    )
    try:
        _require_rpc_enabled(home)
        _rpc_call("SET_VOICE_SETTINGS", {kind: {"volume": float(value)}}, home=home)
    except Exception as exc:
        return {"ok": False, "message": _friendly_rpc_error(exc, home)}
    label = "microphone" if kind == "input" else "output"
    return {
        "ok": True,
        "target": kind,
        "volume": value,
        "message": f"Discord {label} volume set to {value}%.",
    }


def push_to_talk(active: bool, *, home: str | Path | None = None) -> dict[str, Any]:
    try:
        _require_rpc_enabled(home)
        _rpc_call("PUSH_TO_TALK", {"active": bool(active)}, home=home)
    except Exception as exc:
        return {"ok": False, "message": _friendly_rpc_error(exc, home)}
    return {
        "ok": True,
        "active": bool(active),
        "message": (
            "Push-to-talk is transmitting in Discord."
            if active
            else "Push-to-talk released in Discord."
        ),
    }


def toggle_video(*, home: str | Path | None = None) -> dict[str, Any]:
    try:
        _require_rpc_enabled(home)
        _rpc_call("TOGGLE_VIDEO", {}, home=home)
    except Exception as exc:
        return {"ok": False, "message": _friendly_rpc_error(exc, home)}
    return {"ok": True, "message": "Toggled your camera in Discord."}


def toggle_screenshare(*, home: str | Path | None = None) -> dict[str, Any]:
    try:
        _require_rpc_enabled(home)
        _rpc_call("TOGGLE_SCREENSHARE", {}, home=home)
    except Exception as exc:
        return {"ok": False, "message": _friendly_rpc_error(exc, home)}
    return {
        "ok": True,
        "message": "Toggled screen share in Discord. If you aren't sharing yet, "
        "Discord will open its screen-share picker.",
    }


def play_soundboard(
    sound: str, *, guild: str = "", home: str | Path | None = None
) -> dict[str, Any]:
    """Play a Discord soundboard sound by name or ID via RPC."""
    target = str(sound or "").strip()
    if not target:
        return {"ok": False, "message": "Tell me which soundboard sound to play."}
    try:
        cfg = _require_rpc_enabled(home)
        sounds_raw = _rpc_call("GET_SOUNDBOARD_SOUNDS", home=home) or []
        if isinstance(sounds_raw, dict):
            sounds_raw = sounds_raw.get("sounds") or []
        sounds = [s for s in sounds_raw if isinstance(s, dict)] if isinstance(sounds_raw, list) else []
        chosen: dict[str, Any] | None = None
        if _SNOWFLAKE_RE.match(target):
            chosen = next(
                (
                    s
                    for s in sounds
                    if str(s.get("sound_id") or s.get("id") or "") == target
                ),
                {"sound_id": target, "name": target},
            )
        else:
            low = target.lstrip("#").strip().lower()
            key = _match_key(target)
            exact = [s for s in sounds if str(s.get("name") or "").strip().lower() == low]
            loose = (
                [s for s in sounds if key and _match_key(s.get("name")) == key]
                if not exact
                else []
            )
            matches = exact or loose
            guild_hint = str(guild or "").strip() or str(cfg.get("default_guild") or "").strip()
            guild_id = ""
            if guild_hint:
                if _SNOWFLAKE_RE.match(guild_hint):
                    guild_id = guild_hint
                else:
                    try:
                        guilds_raw = _rpc_call("GET_GUILDS", home=home) or []
                        guilds = (
                            [g for g in guilds_raw if isinstance(g, dict)]
                            if isinstance(guilds_raw, list)
                            else []
                        )
                        resolved = _resolve_rpc_guild(guilds, guild_hint)
                        guild_id = str(resolved.get("id") or "") if resolved else ""
                    except Exception:
                        guild_id = ""
            if guild_id and len(matches) > 1:
                matches = [
                    s
                    for s in matches
                    if str(s.get("guild_id") or "") in {guild_id, "0", ""}
                ]
            if not matches:
                names = ", ".join(
                    str(s.get("name") or "") for s in sounds[:12] if s.get("name")
                )
                hint = f" Available sounds: {names}." if names else ""
                return {
                    "ok": False,
                    "message": f"I couldn't find a Discord soundboard sound called '{target[:60]}'.{hint}",
                }
            if len(matches) > 1:
                names = ", ".join(
                    str(s.get("name") or s.get("sound_id") or "") for s in matches[:6]
                )
                return {
                    "ok": False,
                    "message": f"More than one soundboard sound matches '{target[:60]}' ({names}). "
                    "Include the server name.",
                }
            chosen = matches[0]
        sound_id = str(chosen.get("sound_id") or chosen.get("id") or "").strip()
        if not sound_id:
            return {"ok": False, "message": "Discord didn't return a sound ID."}
        args: dict[str, Any] = {"sound_id": sound_id}
        chosen_guild = str(chosen.get("guild_id") or "").strip()
        if chosen_guild and chosen_guild not in {"0", "@me"}:
            args["guild_id"] = chosen_guild
        _rpc_call("PLAY_SOUNDBOARD_SOUND", args, home=home)
    except Exception as exc:
        return {"ok": False, "message": _friendly_rpc_error(exc, home)}
    name = str(chosen.get("name") or sound_id) if isinstance(chosen, dict) else sound_id
    return {
        "ok": True,
        "sound_id": sound_id,
        "sound_name": name,
        "message": f"Played soundboard sound {name} on Discord.",
    }


# ---------------------------------------------------------------------------
# bot REST actions
# ---------------------------------------------------------------------------


def _bot_client(home: str | Path | None = None):
    import discord_bot

    return discord_bot.DiscordBotClient(home=home)


def _friendly_bot_error(exc: Any, home: str | Path | None = None) -> str:
    text = str(exc) or exc.__class__.__name__
    try:
        import discord_bot

        text = discord_bot.redact_token(text, discord_bot.read_bot_token(home))
    except Exception:
        pass
    return redact_secrets(text, home)


def bot_invite_url(client_id: Any) -> str:
    """OAuth2 URL that adds the bot to a server with the needed permissions."""
    try:
        import discord_bot

        return discord_bot.bot_invite_url(str(client_id or ""))
    except Exception:
        return ""


def send_message(
    channel: str,
    content: str,
    *,
    guild: str = "",
    home: str | Path | None = None,
) -> dict[str, Any]:
    try:
        return _bot_client(home).send_message(channel, content, guild=guild)
    except Exception as exc:
        return {"ok": False, "message": _friendly_bot_error(exc, home)}


def read_messages(
    channel: str,
    *,
    guild: str = "",
    limit: int = 5,
    home: str | Path | None = None,
) -> dict[str, Any]:
    try:
        return _bot_client(home).read_messages(channel, guild=guild, limit=limit)
    except Exception as exc:
        return {"ok": False, "message": _friendly_bot_error(exc, home)}


def delete_last_message(
    channel: str, *, guild: str = "", home: str | Path | None = None
) -> dict[str, Any]:
    try:
        return _bot_client(home).delete_last_message(channel, guild=guild)
    except Exception as exc:
        return {"ok": False, "message": _friendly_bot_error(exc, home)}


def create_invite(
    channel: str, *, guild: str = "", home: str | Path | None = None
) -> dict[str, Any]:
    try:
        return _bot_client(home).create_invite(channel, guild=guild)
    except Exception as exc:
        return {"ok": False, "message": _friendly_bot_error(exc, home)}


def create_channel(
    name: str,
    *,
    guild: str = "",
    kind: str = "text",
    home: str | Path | None = None,
) -> dict[str, Any]:
    try:
        return _bot_client(home).create_channel(name, guild=guild, kind=kind)
    except Exception as exc:
        return {"ok": False, "message": _friendly_bot_error(exc, home)}


def list_servers(*, home: str | Path | None = None) -> dict[str, Any]:
    try:
        guilds = _bot_client(home).list_guilds()
    except Exception as exc:
        return {"ok": False, "message": _friendly_bot_error(exc, home)}
    if not guilds:
        return {
            "ok": True,
            "guilds": [],
            "message": "The Discord bot isn't in any servers yet. Copy the bot invite "
            "link in Jarvis Pilot Settings to add it.",
        }
    names = ", ".join(g["name"] for g in guilds[:12])
    more = f", and {len(guilds) - 12} more" if len(guilds) > 12 else ""
    return {
        "ok": True,
        "guilds": guilds,
        "message": f"Discord bot servers ({len(guilds)}): {names}{more}.",
    }


def list_channels(
    server: str = "", *, home: str | Path | None = None
) -> dict[str, Any]:
    try:
        client = _bot_client(home)
        raw = str(server or "").strip() or str(client.config().get("default_guild") or "").strip()
        if not raw:
            guilds = client.list_guilds()
            if len(guilds) == 1:
                resolved: dict[str, Any] | None = guilds[0]
            elif not guilds:
                return {
                    "ok": False,
                    "message": "The Discord bot isn't in any servers yet. Copy the bot "
                    "invite link in Jarvis Pilot Settings to add it.",
                }
            else:
                names = ", ".join(g["name"] for g in guilds[:8])
                return {
                    "ok": False,
                    "message": f"Tell me which Discord server to list channels for ({names}), "
                    "or set a default server in Settings.",
                }
        else:
            resolved = client.resolve_guild(raw)
        if resolved is None:
            return {"ok": False, "message": "I couldn't find that Discord server."}
        channels = client.list_channels(str(resolved["id"]))
    except Exception as exc:
        return {"ok": False, "message": _friendly_bot_error(exc, home)}
    text_channels = [c["name"] for c in channels if c.get("type") in {0, 5}]
    voice_channels = [c["name"] for c in channels if c.get("type") in {2, 13}]
    parts: list[str] = []
    if text_channels:
        parts.append("Text: " + ", ".join("#" + name for name in text_channels[:15]))
    if voice_channels:
        parts.append("Voice: " + ", ".join(voice_channels[:15]))
    guild_name = str(resolved.get("name") or resolved["id"])
    if not parts:
        message = f"No channels found in {guild_name} on Discord."
    else:
        message = f"Channels in {guild_name} on Discord — " + ". ".join(parts) + "."
    if len(message) > 900:
        message = message[:897] + "..."
    return {
        "ok": True,
        "guild_id": str(resolved["id"]),
        "guild_name": guild_name,
        "text_channels": text_channels,
        "voice_channels": voice_channels,
        "message": message,
    }


__all__ = [
    "BOT_TOKEN_FILE",
    "CLIENT_ID_RE",
    "DEFAULT_AUTHORIZE_TIMEOUT",
    "DEFAULT_DEAFEN_HOTKEY",
    "DEFAULT_MUTE_HOTKEY",
    "ENV_DEAFEN_HOTKEY",
    "ENV_MUTE_HOTKEY",
    "DiscordError",
    "OAuthFlowError",
    "RPC_REDIRECT_URI",
    "RPC_SCOPES",
    "TOKEN_FILE",
    "TOKEN_URL",
    "bot_invite_url",
    "clear_tokens",
    "client_id_error",
    "config_home",
    "connect_rpc",
    "create_channel",
    "create_invite",
    "create_pkce_pair",
    "delete_last_message",
    "disconnect_rpc",
    "ensure_access_token",
    "exchange_code",
    "find_discord_window",
    "focus_window",
    "has_bot_token",
    "has_tokens",
    "hotkey_for_action",
    "join_voice",
    "launch_discord",
    "leave_voice",
    "list_channels",
    "list_discord_windows",
    "list_servers",
    "load_discord_config",
    "play_soundboard",
    "push_to_talk",
    "read_messages",
    "read_tokens",
    "redact_secrets",
    "refresh_access_token",
    "rpc_status",
    "send_control",
    "send_message",
    "set_volume",
    "toggle_screenshare",
    "toggle_video",
    "write_tokens",
]
