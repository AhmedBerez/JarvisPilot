"""Persistent local Discord RPC bridge for Jarvis Pilot.

Discord's local RPC only lets one controlling app change voice settings, and
the settings reset when that app disconnects.  This module keeps one long-lived
authenticated RPC connection open so Jarvis can mute/unmute, deafen/undeafen,
join/leave voice channels, change volume, toggle camera/screenshare, use
push-to-talk and play soundboard sounds with state-aware commands.

It exposes a tiny loopback-only HTTP API (default ``127.0.0.1:11436``) guarded
by a random per-run token stored in ``discord_rpc_state.json`` (private file).
Tokens are never logged or returned by status endpoints.

Run manually for diagnostics::

    python discord_rpc_service.py --status
    python discord_rpc_service.py --serve
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import hmac
import json
import logging
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

_APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

import discord_integration  # noqa: E402
import discord_rpc  # noqa: E402
from discord_rpc import (  # noqa: E402
    DiscordRPCClient,
    DiscordRPCConnectionError,
    DiscordRPCError,
    DiscordRPCTimeout,
    DiscordServiceUnavailable,
    OP_CLOSE,
    OP_FRAME,
    OP_PING,
    OP_PONG,
)

DEFAULT_PORT = 11436
ENV_PORT = "JARVIS_DISCORD_RPC_PORT"
STATE_FILE = "discord_rpc_state.json"
LOG_FILE = "discord_rpc_service.log"
TOKEN_HEADER = "X-Jarvis-Token"
SERVICE_NAME = "jarvis-discord-rpc"
AUTH_TIMEOUT = 15.0
AUTHORIZE_TIMEOUT = 180.0
COMMAND_TIMEOUT = 20.0
REFRESH_MARGIN = 300.0
SUBSCRIBE_EVENTS = (
    "VOICE_CHANNEL_SELECT",
    "VOICE_SETTINGS_UPDATE",
    "VOICE_CONNECTION_STATUS",
)
ALLOWED_COMMANDS = frozenset(
    {
        "GET_VOICE_SETTINGS",
        "SET_VOICE_SETTINGS",
        "GET_SELECTED_VOICE_CHANNEL",
        "SELECT_VOICE_CHANNEL",
        "GET_GUILDS",
        "GET_CHANNELS",
        "GET_CHANNEL",
        "PUSH_TO_TALK",
        "TOGGLE_VIDEO",
        "TOGGLE_SCREENSHARE",
        "GET_SOUNDBOARD_SOUNDS",
        "PLAY_SOUNDBOARD_SOUND",
    }
)

_log = logging.getLogger("jarvis-discord-rpc")


# ---------------------------------------------------------------------------
# paths / config / small helpers
# ---------------------------------------------------------------------------


def config_home(home: str | Path | None = None) -> Path:
    if home is not None:
        return Path(home).expanduser()
    override = os.environ.get("OPENJARVIS_HOME", "").strip()
    return Path(override).expanduser() if override else Path.home() / ".openjarvis"


def state_path(home: str | Path | None = None) -> Path:
    return config_home(home) / STATE_FILE


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


_STATE_WRITE_LOCK = threading.RLock()
_SPAWN_LOCK_STALE_SECONDS = 12.0


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    with _STATE_WRITE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(payload, indent=2) + "\n")
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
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
                            creationflags=0x08000000,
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


def resolve_port(home: str | Path | None = None) -> int:
    raw = os.environ.get(ENV_PORT, "").strip()
    try:
        port = int(raw) if raw else DEFAULT_PORT
    except ValueError:
        port = DEFAULT_PORT
    if not (1 <= port <= 65535):
        port = DEFAULT_PORT
    return port


def _state_port(home: str | Path | None = None) -> int:
    state = _read_json(state_path(home))
    try:
        port = int(state.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    if 1 <= port <= 65535:
        return port
    return resolve_port(home)


def setup_logging(home: str | Path | None = None) -> logging.Logger:
    logger = logging.getLogger("jarvis-discord-rpc")
    logger.setLevel(logging.INFO)
    if not any(getattr(handler, "_jarvis_discord", False) for handler in logger.handlers):
        try:
            path = config_home(home) / LOG_FILE
            path.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                path, maxBytes=512 * 1024, backupCount=2, encoding="utf-8"
            )
            handler._jarvis_discord = True  # type: ignore[attr-defined]
            handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s %(message)s")
            )
            logger.addHandler(handler)
        except Exception:
            logger.addHandler(logging.NullHandler())
    return logger


# ---------------------------------------------------------------------------
# loopback HTTP client helpers (shared by the integration + CLI)
# ---------------------------------------------------------------------------


def _loopback_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(
    method: str,
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 2.0,
) -> tuple[int, Any]:
    data: bytes | None = None
    request_headers = {
        "Accept": "application/json",
        "User-Agent": "JarvisPilotDiscordRPC/1.0",
    }
    if headers:
        request_headers.update(headers)
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        url, data=data, headers=request_headers, method=method
    )
    try:
        with _loopback_opener().open(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            status = int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            raw = ""
    except Exception:
        return 0, None
    try:
        decoded = json.loads(raw) if raw else None
    except Exception:
        decoded = None
    return status, decoded


def health(home: str | Path | None = None, *, timeout: float = 0.8) -> dict[str, Any] | None:
    """Return the /health payload if our bridge is running, else None."""
    port = _state_port(home)
    status, payload = _http_json(
        "GET", f"http://127.0.0.1:{port}/health", timeout=timeout
    )
    if (
        status == 200
        and isinstance(payload, dict)
        and payload.get("ok")
        and payload.get("service") == SERVICE_NAME
    ):
        return payload
    return None


def _auth_headers(home: str | Path | None = None) -> tuple[int, dict[str, str]]:
    state = _read_json(state_path(home))
    try:
        port = int(state.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    token = str(state.get("token") or "")
    if not (1 <= port <= 65535) or not token:
        return 0, {}
    return port, {TOKEN_HEADER: token}


def _post_authed(
    path: str,
    payload: dict[str, Any] | None,
    *,
    home: str | Path | None = None,
    timeout: float = COMMAND_TIMEOUT,
) -> tuple[int, Any]:
    port, headers = _auth_headers(home)
    if not port:
        return 0, None
    return _http_json(
        "POST",
        f"http://127.0.0.1:{port}{path}",
        payload=payload or {},
        headers=headers,
        timeout=timeout,
    )


def _raise_for_payload(status: int, payload: Any) -> Any:
    if status == 401:
        raise DiscordServiceUnavailable(
            "The Discord bridge rejected the request. Restart Jarvis or reconnect "
            "Discord in Jarvis Pilot Settings."
        )
    if not isinstance(payload, dict):
        raise DiscordServiceUnavailable(
            "The Discord bridge is not reachable. Open Jarvis Pilot Settings under "
            "Integrations and click Connect Discord."
        )
    if payload.get("ok"):
        return payload.get("data")
    error = str(payload.get("error") or "Discord request failed.")
    if payload.get("unavailable"):
        raise DiscordServiceUnavailable(error)
    raise DiscordRPCError(
        error,
        code=payload.get("code") if isinstance(payload.get("code"), int) else None,
        name=str(payload.get("name") or ""),
    )


def call(
    cmd: str,
    args: dict[str, Any] | None = None,
    *,
    home: str | Path | None = None,
    timeout: float = COMMAND_TIMEOUT,
) -> Any:
    """Send one RPC command through the running bridge and return its data."""
    name = str(cmd or "").strip().upper()
    if name not in ALLOWED_COMMANDS:
        raise DiscordRPCError(f"Unknown Discord RPC command: {cmd}")
    status, payload = _post_authed(
        "/command",
        {"cmd": name, "args": dict(args or {})},
        home=home,
        timeout=timeout,
    )
    if status == 0:
        raise DiscordServiceUnavailable(
            "The Discord bridge is not running. Open Jarvis Pilot Settings under "
            "Integrations and click Connect Discord."
        )
    return _raise_for_payload(status, payload)


def authorize_code(
    args: dict[str, Any],
    *,
    home: str | Path | None = None,
    timeout: float = AUTHORIZE_TIMEOUT,
) -> str:
    """Run RPC AUTHORIZE through the bridge and return the OAuth code."""
    status, payload = _post_authed(
        "/authorize", dict(args or {}), home=home, timeout=float(timeout) + 20.0
    )
    if status == 0:
        raise DiscordServiceUnavailable(
            "The Discord bridge is not running. Open Jarvis Pilot Settings under "
            "Integrations and click Connect Discord."
        )
    data = _raise_for_payload(status, payload)
    code = str((data or {}).get("code") or "") if isinstance(data, dict) else ""
    if not code:
        raise DiscordRPCError("Discord did not return an authorization code.")
    return code


def status(home: str | Path | None = None, *, timeout: float = 1.5) -> dict[str, Any] | None:
    """Return the authenticated /status payload (bridge status), or None."""
    port, headers = _auth_headers(home)
    if not port:
        return None
    code, payload = _http_json(
        "GET", f"http://127.0.0.1:{port}/status", headers=headers, timeout=timeout
    )
    if code == 200 and isinstance(payload, dict) and payload.get("ok"):
        return payload
    return None


def reload_service(home: str | Path | None = None) -> bool:
    code, payload = _post_authed("/reload", {}, home=home, timeout=3.0)
    return bool(code == 200 and isinstance(payload, dict) and payload.get("ok"))


def shutdown_service(home: str | Path | None = None) -> bool:
    code, payload = _post_authed("/shutdown", {}, home=home, timeout=2.0)
    return bool(code == 200 and isinstance(payload, dict) and payload.get("ok"))


# ---------------------------------------------------------------------------
# start / ensure running
# ---------------------------------------------------------------------------


def configured(
    home: str | Path | None = None, *, require_tokens: bool = True
) -> bool:
    cfg = discord_integration.load_discord_config(home)
    if not (cfg["enabled"] and cfg["rpc_enabled"] and cfg["client_id"]):
        return False
    if not require_tokens:
        return True
    tokens = discord_integration.read_tokens(home) or {}
    return bool(
        str(tokens.get("access_token") or "").strip()
        or str(tokens.get("refresh_token") or "").strip()
    )


def _service_python() -> str:
    executable = Path(sys.executable)
    if os.name == "nt":
        sibling = executable.with_name("pythonw.exe")
        if sibling.is_file():
            return str(sibling)
    return str(executable)


def _acquire_spawn_lock(lock_path: Path) -> bool:
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        age = time.time() - lock_path.stat().st_mtime
        if age > _SPAWN_LOCK_STALE_SECONDS:
            lock_path.unlink(missing_ok=True)
    except OSError:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    except OSError:
        return True  # Lock file unavailable: do not block startup.
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f"{os.getpid()}\n")
    except OSError:
        pass
    return True


def _release_spawn_lock(lock_path: Path) -> None:
    try:
        lock_path.unlink(missing_ok=True)
    except OSError:
        pass


def ensure_running(
    home: str | Path | None = None,
    *,
    spawn: bool = True,
    timeout: float = 7.0,
    allow_unauthenticated: bool = False,
) -> bool:
    """Make sure the bridge is running; returns True when /health answers."""
    if health(home) is not None:
        return True
    if not configured(home, require_tokens=not allow_unauthenticated):
        return False
    if not spawn:
        return False
    home_path = config_home(home)
    lock_path = home_path / "discord_rpc_spawn.lock"
    lock_acquired = _acquire_spawn_lock(lock_path)
    if not lock_acquired:
        # Another caller is already launching the bridge; wait for it instead
        # of spawning a duplicate process.
        deadline = time.monotonic() + max(1.0, float(timeout))
        while time.monotonic() < deadline:
            if health(home, timeout=0.4) is not None:
                return True
            time.sleep(0.15)
        return health(home, timeout=0.4) is not None
    try:
        env = dict(os.environ)
        env["OPENJARVIS_HOME"] = str(home_path)
        env["PYTHONUTF8"] = "1"
        cmd = [
            _service_python(),
            "-X",
            "utf8",
            "-B",
            str(Path(__file__).resolve()),
            "--serve",
        ]
        kwargs: dict[str, Any] = {
            "cwd": str(_APP_DIR),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED | NEW_GROUP
        try:
            process = subprocess.Popen(cmd, **kwargs)
        except Exception:
            return False
        deadline = time.monotonic() + max(1.0, float(timeout))
        while time.monotonic() < deadline:
            if health(home, timeout=0.4) is not None:
                return True
            if process.poll() is not None:
                return False
            time.sleep(0.15)
        return health(home, timeout=0.4) is not None
    finally:
        _release_spawn_lock(lock_path)


# ---------------------------------------------------------------------------
# broker
# ---------------------------------------------------------------------------


class DiscordBroker:
    """Owns the long-lived Discord RPC connection and its state cache."""

    def __init__(
        self,
        home: str | Path | None = None,
        *,
        transport_factory: Callable[[], Any] | None = None,
        exit_when_unconfigured: bool = False,
        on_exit: Callable[[], None] | None = None,
    ) -> None:
        self.home = config_home(home)
        self._transport_factory = transport_factory
        self._exit_unconfigured = bool(exit_when_unconfigured)
        self._on_exit = on_exit
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._pending: dict[str, dict[str, Any]] = {}
        self._incoming: collections.deque[dict[str, Any]] = collections.deque()
        self._incoming_lock = threading.Lock()
        self._client: DiscordRPCClient | None = None
        self._config_sig: tuple[bool, str] = (False, "")
        self._connected = False
        self._authenticated = False
        self._needs_post_auth = False
        self._user: dict[str, Any] | None = None
        self._voice_settings: dict[str, Any] | None = None
        self._selected_channel: dict[str, Any] | None = None
        self._connection_state: dict[str, Any] | None = None
        self._last_error = ""
        self._last_event_at: float | None = None
        self._started_at = time.time()
        self._auth_cooldown_until = 0.0
        self._auth_failures = 0

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> "DiscordBroker":
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, name="discord-rpc-broker", daemon=True
        )
        self._thread.start()
        return self

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        self._fail_pending(
            DiscordServiceUnavailable("The Discord bridge is stopping.")
        )
        self._fail_incoming(
            DiscordServiceUnavailable("The Discord bridge is stopping.")
        )
        client = self._client
        self._client = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def reload(self) -> None:
        self._wake_event.set()

    @property
    def stopping(self) -> bool:
        return self._stop_event.is_set()

    # -- safe error / config helpers --------------------------------------

    def _safe_error(self, exc: Any) -> str:
        text = str(exc) or exc.__class__.__name__
        try:
            text = discord_integration.redact_secrets(text, self.home)
        except Exception:
            pass
        text = " ".join(text.split())
        return text[:300]

    def _config_state(self) -> tuple[tuple[bool, str], bool, dict[str, Any]]:
        cfg = discord_integration.load_discord_config(self.home)
        active = bool(cfg["enabled"] and cfg["rpc_enabled"] and cfg["client_id"])
        sig = (active, str(cfg["client_id"]))
        return sig, active, cfg

    def _has_tokens(self) -> bool:
        tokens = discord_integration.read_tokens(self.home) or {}
        return bool(
            str(tokens.get("access_token") or "").strip()
            or str(tokens.get("refresh_token") or "").strip()
        )

    def _token_needs_refresh(self) -> bool:
        tokens = discord_integration.read_tokens(self.home) or {}
        access = str(tokens.get("access_token") or "").strip()
        if not access:
            return True
        try:
            expires_at = float(tokens.get("expires_at") or 0.0)
        except (TypeError, ValueError):
            expires_at = 0.0
        return expires_at <= time.time() + REFRESH_MARGIN

    def config_summary(self) -> dict[str, Any]:
        cfg = discord_integration.load_discord_config(self.home)
        return {
            "discord_enabled": bool(cfg["enabled"]),
            "rpc_enabled": bool(cfg["rpc_enabled"]),
            "client_id_set": bool(cfg["client_id"]),
            "tokens_present": self._has_tokens(),
        }

    # -- public requests ---------------------------------------------------

    def request(
        self,
        cmd: str,
        args: dict[str, Any] | None = None,
        *,
        timeout: float = COMMAND_TIMEOUT,
        evt: str | None = None,
    ) -> Any:
        if self._stop_event.is_set():
            raise DiscordServiceUnavailable("The Discord bridge is stopping.")
        name = str(cmd or "").strip().upper()
        req: dict[str, Any] = {
            "cmd": name,
            "args": dict(args or {}),
            "evt": evt,
            "timeout": max(0.5, float(timeout)),
            "event": threading.Event(),
            "result": None,
            "error": None,
            "nonce": "",
            "deadline": 0.0,
            "internal": False,
            "on_done": None,
        }
        with self._incoming_lock:
            self._incoming.append(req)
        self._wake_event.set()
        if not req["event"].wait(req["timeout"] + 2.0):
            raise DiscordRPCConnectionError(
                f"Discord did not answer {name} in time."
            )
        if req["error"] is not None:
            raise req["error"]
        return req["result"]

    def execute(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        name = str(cmd or "").strip().upper()
        payload = dict(args or {})
        if name == "AUTHORIZE":
            scopes = payload.get("scopes") or []
            call_args: dict[str, Any] = {
                "client_id": str(payload.get("client_id") or "").strip(),
                "scopes": list(scopes) if not isinstance(scopes, str) else scopes,
                # Over IPC, Discord refuses redirect_uri ("Redirect URI cannot be used
                # in the RPC OAuth2 Authorization flow") and without response_type it
                # asks for one. Sending response_type=code uses the application's first
                # registered redirect, which the token exchange then names.
                "response_type": "code",
            }
            for key in ("code_challenge", "code_challenge_method", "state", "prompt"):
                if payload.get(key):
                    call_args[key] = payload[key]
            try:
                cap = float(payload.get("timeout") or AUTHORIZE_TIMEOUT)
            except (TypeError, ValueError):
                cap = AUTHORIZE_TIMEOUT
            cap = max(10.0, min(300.0, cap))
            data = self.request("AUTHORIZE", call_args, timeout=cap + 5.0)
            code = (
                str((data or {}).get("code") or "") if isinstance(data, dict) else ""
            )
            if not code:
                raise DiscordRPCError("Discord did not return an authorization code.")
            return {"code": code}
        if name not in ALLOWED_COMMANDS:
            raise ValueError(f"Unknown Discord RPC command: {cmd}")
        if name == "SELECT_VOICE_CHANNEL":
            try:
                requested_timeout = int(payload.get("timeout", 15) or 15)
            except (TypeError, ValueError):
                requested_timeout = 15
            requested_timeout = max(1, min(120, requested_timeout))
            call_args = {
                "channel_id": payload.get("channel_id"),
                "timeout": requested_timeout,
                "force": bool(payload.get("force", False)),
                "navigate": bool(payload.get("navigate", False)),
            }
            wait = max(20.0, float(call_args["timeout"]) + 5.0)
            try:
                data = self.request("SELECT_VOICE_CHANNEL", call_args, timeout=wait)
            except DiscordRPCError as exc:
                if exc.code == 5003 and not call_args["force"]:
                    call_args["force"] = True
                    data = self.request("SELECT_VOICE_CHANNEL", call_args, timeout=wait)
                else:
                    raise
            with self._lock:
                self._selected_channel = data if isinstance(data, dict) else None
            return data
        data = self.request(name, payload if payload else {})
        self._apply_command_cache(name, payload, data)
        return data

    def _apply_command_cache(self, name: str, args: dict[str, Any], data: Any) -> None:
        with self._lock:
            if name == "GET_VOICE_SETTINGS" and isinstance(data, dict):
                self._voice_settings = dict(data)
            elif name == "SET_VOICE_SETTINGS":
                merged = dict(self._voice_settings or {})
                if isinstance(data, dict):
                    merged.update(data)
                else:
                    merged.update(args)
                self._voice_settings = merged
            elif name == "GET_SELECTED_VOICE_CHANNEL":
                self._selected_channel = data if isinstance(data, dict) else None

    def status(self) -> dict[str, Any]:
        with self._lock:
            user = None
            if isinstance(self._user, dict):
                user = {
                    "id": str(self._user.get("id") or ""),
                    "username": str(self._user.get("username") or ""),
                    "global_name": str(self._user.get("global_name") or ""),
                }
            return {
                "service": SERVICE_NAME,
                "pid": os.getpid(),
                "ready": bool(self._connected and self._authenticated),
                "connected": bool(self._connected),
                "authenticated": bool(self._authenticated),
                "user": user,
                "voice_settings": self._voice_settings,
                "selected_channel": self._selected_channel,
                "connection": self._connection_state,
                "last_error": self._last_error,
                "last_event_at": self._last_event_at,
                "started_at": self._started_at,
            }

    # -- queues / pending --------------------------------------------------

    def _make_request(
        self,
        cmd: str,
        args: dict[str, Any] | None,
        *,
        timeout: float,
        internal: bool = False,
        on_done: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        return {
            "cmd": str(cmd or "").strip().upper(),
            "args": dict(args or {}),
            "evt": None,
            "timeout": max(0.5, float(timeout)),
            "event": threading.Event(),
            "result": None,
            "error": None,
            "nonce": "",
            "deadline": 0.0,
            "internal": internal,
            "on_done": on_done,
        }

    def _fail_incoming(self, exc: Exception) -> None:
        while True:
            with self._incoming_lock:
                if not self._incoming:
                    break
                req = self._incoming.popleft()
            if not req["event"].is_set():
                req["error"] = exc
                req["event"].set()

    def _fail_pending(self, exc: Exception) -> None:
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for req in pending:
            if not req["event"].is_set():
                req["error"] = exc
                req["event"].set()
            callback = req.get("on_done")
            if callback is not None:
                try:
                    callback(req)
                except Exception:
                    pass

    def _send_request(self, client: DiscordRPCClient, req: dict[str, Any]) -> None:
        nonce = uuid.uuid4().hex
        frame: dict[str, Any] = {
            "cmd": req["cmd"],
            "nonce": nonce,
            "args": req.get("args") or {},
        }
        if req.get("evt"):
            frame["evt"] = str(req["evt"])
        req["nonce"] = nonce
        req["deadline"] = time.monotonic() + float(req["timeout"])
        with self._lock:
            self._pending[nonce] = req
        try:
            client.send_frame(OP_FRAME, frame)
        except Exception:
            with self._lock:
                self._pending.pop(nonce, None)
            raise

    def _send_internal(
        self,
        client: DiscordRPCClient,
        cmd: str,
        args: dict[str, Any] | None,
        timeout: float,
        on_done: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        req = self._make_request(cmd, args, timeout=timeout, internal=True, on_done=on_done)
        self._send_request(client, req)

    def _expire_pending(self, now: float) -> None:
        expired: list[dict[str, Any]] = []
        with self._lock:
            for nonce, req in list(self._pending.items()):
                if req["deadline"] and now >= req["deadline"]:
                    expired.append(self._pending.pop(nonce))
        for req in expired:
            if not req["event"].is_set():
                req["error"] = DiscordRPCConnectionError(
                    f"Discord did not answer {req['cmd']} in time."
                )
                req["event"].set()
            callback = req.get("on_done")
            if callback is not None:
                try:
                    callback(req)
                except Exception:
                    pass

    def _handle_frame(self, client: DiscordRPCClient, payload: dict[str, Any]) -> None:
        nonce = str(payload.get("nonce") or "")
        evt = str(payload.get("evt") or "")
        if nonce:
            with self._lock:
                req = self._pending.pop(nonce, None)
            if req is not None:
                if evt == "ERROR":
                    req["error"] = discord_rpc._error_from_payload(payload)
                else:
                    req["result"] = payload.get("data")
                if not req["event"].is_set():
                    req["event"].set()
                callback = req.get("on_done")
                if callback is not None:
                    try:
                        callback(req)
                    except Exception:
                        pass
                return
            if evt != "DISPATCH":
                return
        if evt == "ERROR":
            return
        self._process_event(payload)

    def _process_event(self, payload: dict[str, Any]) -> None:
        evt = str(payload.get("evt") or "")
        data = payload.get("data")
        with self._lock:
            self._last_event_at = time.time()
            if evt == "VOICE_CHANNEL_SELECT":
                self._selected_channel = data if isinstance(data, dict) else None
            elif evt == "VOICE_SETTINGS_UPDATE" and isinstance(data, dict):
                merged = dict(self._voice_settings or {})
                merged.update(data)
                self._voice_settings = merged
            elif evt == "VOICE_CONNECTION_STATUS":
                self._connection_state = data if isinstance(data, dict) else None

    # -- authentication helpers -------------------------------------------

    def _try_authenticate_sync(self, client: DiscordRPCClient) -> bool:
        if not self._has_tokens():
            return False
        try:
            token = discord_integration.ensure_access_token(
                self.home, timeout=10.0
            )
            if not token:
                return False
            client.authenticate(token, timeout=AUTH_TIMEOUT)
        except Exception as exc:
            self._last_error = self._safe_error(exc)
            self._auth_failures += 1
            cooldown = min(60.0, 5.0 * (2 ** min(self._auth_failures, 4)))
            self._auth_cooldown_until = time.monotonic() + cooldown
            _log.warning("Discord RPC authentication failed: %s", self._last_error)
            return False
        with self._lock:
            self._authenticated = True
            self._last_error = ""
            self._auth_failures = 0
            self._auth_cooldown_until = 0.0
            self._needs_post_auth = True
        _log.info("authenticated with Discord RPC")
        return True

    def _on_reauth(self, req: dict[str, Any]) -> None:
        if req.get("error") is not None:
            self._last_error = self._safe_error(req["error"])
            _log.warning("Discord re-authentication failed: %s", self._last_error)
            return
        with self._lock:
            self._authenticated = True
            self._last_error = ""
            self._needs_post_auth = True
        _log.info("re-authenticated with Discord RPC")

    def _post_auth(self, client: DiscordRPCClient) -> None:
        """Best-effort subscriptions + state cache refresh after AUTHENTICATE."""
        for evt in SUBSCRIBE_EVENTS:
            try:
                client.command("SUBSCRIBE", {}, evt=evt, timeout=4.0)
            except DiscordRPCConnectionError:
                raise
            except Exception:
                pass
        try:
            settings = client.get_voice_settings()
            if isinstance(settings, dict):
                with self._lock:
                    self._voice_settings = dict(settings)
        except DiscordRPCConnectionError:
            raise
        except Exception:
            pass
        try:
            selected = client.get_selected_voice_channel()
            with self._lock:
                self._selected_channel = selected if isinstance(selected, dict) else None
        except DiscordRPCConnectionError:
            raise
        except Exception:
            pass

    def _open_client(self, client_id: str) -> DiscordRPCClient:
        kwargs: dict[str, Any] = {"on_event": self._process_event}
        if self._transport_factory is not None:
            kwargs["transport_factory"] = self._transport_factory
        client = DiscordRPCClient(client_id, **kwargs)
        client.connect(timeout=10.0)
        return client

    # -- event loop --------------------------------------------------------

    def _drain_incoming(
        self, client: DiscordRPCClient, *, offline_reason: str = ""
    ) -> None:
        while True:
            with self._incoming_lock:
                if not self._incoming:
                    break
                req = self._incoming.popleft()
            if offline_reason:
                req["error"] = DiscordServiceUnavailable(offline_reason)
                req["event"].set()
                continue
            if req["cmd"] != "AUTHORIZE" and not self._authenticated:
                req["error"] = DiscordServiceUnavailable(
                    "Discord is not connected yet. Open Jarvis Pilot Settings under "
                    "Integrations and click Connect Discord."
                )
                req["event"].set()
                continue
            self._send_request(client, req)

    def _event_loop(self, client: DiscordRPCClient) -> str:
        self._try_authenticate_sync(client)
        if self._authenticated:
            self._needs_post_auth = True
        next_config_check = 0.0
        next_refresh_check = time.monotonic() + 30.0
        next_token_check = 0.0
        while not self._stop_event.is_set():
            now = time.monotonic()
            if self._wake_event.is_set():
                self._wake_event.clear()
                next_config_check = 0.0
                next_refresh_check = 0.0
                self._auth_cooldown_until = 0.0
            if now >= next_config_check:
                next_config_check = now + 2.0
                sig, active, _cfg = self._config_state()
                if not active or sig != self._config_sig:
                    return "config"
            try:
                self._drain_incoming(client)
            except DiscordRPCConnectionError as exc:
                self._last_error = self._safe_error(exc)
                return "disconnected"
            self._expire_pending(now)
            if (
                self._authenticated
                and now >= next_refresh_check
                and not self._pending
                and not self._incoming
            ):
                next_refresh_check = now + 30.0
                if self._token_needs_refresh():
                    try:
                        token = discord_integration.ensure_access_token(
                            self.home, force_refresh=True, timeout=10.0
                        )
                    except Exception as exc:
                        self._last_error = self._safe_error(exc)
                        _log.warning(
                            "Discord token refresh failed: %s", self._last_error
                        )
                    else:
                        if token:
                            try:
                                self._send_internal(
                                    client,
                                    "AUTHENTICATE",
                                    {"access_token": token},
                                    AUTH_TIMEOUT,
                                    self._on_reauth,
                                )
                            except DiscordRPCConnectionError as exc:
                                self._last_error = self._safe_error(exc)
                                return "disconnected"
            if (
                not self._authenticated
                and not self._pending
                and not self._incoming
                and now >= self._auth_cooldown_until
                and now >= next_token_check
            ):
                next_token_check = now + 2.0
                try:
                    has_tokens = self._has_tokens()
                except Exception:
                    has_tokens = False
                if has_tokens:
                    try:
                        token = discord_integration.ensure_access_token(
                            self.home, timeout=10.0
                        )
                    except Exception as exc:
                        self._last_error = self._safe_error(exc)
                        self._auth_failures += 1
                        cooldown = min(60.0, 5.0 * (2 ** min(self._auth_failures, 4)))
                        self._auth_cooldown_until = time.monotonic() + cooldown
                        _log.warning(
                            "Discord token refresh failed: %s", self._last_error
                        )
                    else:
                        if token:
                            try:
                                self._send_internal(
                                    client,
                                    "AUTHENTICATE",
                                    {"access_token": token},
                                    AUTH_TIMEOUT,
                                    self._on_reauth,
                                )
                            except DiscordRPCConnectionError as exc:
                                self._last_error = self._safe_error(exc)
                                return "disconnected"
                        else:
                            self._auth_cooldown_until = time.monotonic() + 3.0
            if (
                self._authenticated
                and self._needs_post_auth
                and not self._pending
                and not self._incoming
            ):
                self._needs_post_auth = False
                try:
                    self._post_auth(client)
                except DiscordRPCConnectionError as exc:
                    self._last_error = self._safe_error(exc)
                    return "disconnected"
                except Exception:
                    pass
            if self._stop_event.is_set():
                return "stop"
            try:
                frame = client.poll_frame(0.08)
            except DiscordRPCConnectionError as exc:
                self._last_error = self._safe_error(exc)
                return "disconnected"
            if frame is None:
                continue
            opcode, payload = frame
            if opcode == OP_PING:
                try:
                    client.send_frame(OP_PONG, payload)
                except DiscordRPCConnectionError as exc:
                    self._last_error = self._safe_error(exc)
                    return "disconnected"
            elif opcode == OP_PONG:
                continue
            elif opcode == OP_CLOSE:
                self._last_error = self._safe_error(
                    discord_rpc._error_from_payload(payload)
                )
                return "disconnected"
            elif opcode == OP_FRAME and isinstance(payload, dict):
                self._handle_frame(client, payload)
        return "stop"

    def _reset_connection_state(self) -> None:
        with self._lock:
            self._connected = False
            self._authenticated = False
            self._needs_post_auth = False
            self._user = None
            self._voice_settings = None
            self._selected_channel = None
            self._connection_state = None

    def _close_client(self, client: DiscordRPCClient | None) -> None:
        if client is None:
            return
        try:
            client.close()
        except Exception:
            pass

    def _drain_offline(self, reason: str) -> None:
        """Fail queued commands while no Discord connection is open."""
        pending_requests: list[dict[str, Any]] = []
        with self._incoming_lock:
            while self._incoming:
                pending_requests.append(self._incoming.popleft())
        for req in pending_requests:
            if not req["event"].is_set():
                req["error"] = DiscordServiceUnavailable(
                    reason or "Discord desktop app is not running."
                )
                req["event"].set()

    def _run(self) -> None:
        next_connect_at = 0.0
        backoff = 2.0
        unconfigured_since: float | None = None
        client: DiscordRPCClient | None = None
        self._config_sig, self._active, _cfg = self._config_state()
        while not self._stop_event.is_set():
            if self._wake_event.is_set():
                self._wake_event.clear()
                next_connect_at = 0.0
            sig, active, cfg = self._config_state()
            if client is not None and (sig != self._config_sig or not active):
                self._fail_pending(
                    DiscordServiceUnavailable("Discord settings changed; reconnecting.")
                )
                self._close_client(client)
                client = None
                self._reset_connection_state()
                next_connect_at = 0.0
            self._config_sig = sig
            self._active = active
            if not active:
                if client is not None:
                    self._close_client(client)
                    client = None
                    self._reset_connection_state()
                reason = (
                    "Discord RPC control is turned off in Jarvis Pilot Settings."
                )
                self._drain_offline(reason)
                self._fail_pending(DiscordServiceUnavailable(reason))
                if unconfigured_since is None:
                    unconfigured_since = time.monotonic()
                elif (
                    self._exit_unconfigured
                    and time.monotonic() - unconfigured_since >= 6.0
                ):
                    break
                self._stop_event.wait(0.2)
                continue
            unconfigured_since = None
            if client is None:
                if time.monotonic() < next_connect_at:
                    self._drain_offline(
                        self._last_error or "Discord desktop app is not running."
                    )
                    self._stop_event.wait(0.2)
                    continue
                try:
                    client = self._open_client(str(cfg["client_id"]))
                except Exception as exc:
                    self._last_error = self._safe_error(exc)
                    _log.warning(
                        "could not connect to Discord RPC: %s", self._last_error
                    )
                    next_connect_at = time.monotonic() + backoff
                    backoff = min(30.0, backoff * 2.0)
                    self._drain_offline(self._last_error)
                    self._stop_event.wait(0.2)
                    continue
                with self._lock:
                    self._client = client
                    self._connected = True
                    self._user = client.user
                    self._authenticated = False
                self._last_error = ""
                self._auth_failures = 0
                self._auth_cooldown_until = 0.0
                backoff = 2.0
                _log.info("connected to Discord RPC")
            self._client = client
            reason = "disconnected"
            try:
                reason = self._event_loop(client)
            except Exception as exc:  # pragma: no cover - defensive
                self._last_error = self._safe_error(exc)
                _log.warning("Discord RPC loop error: %s", self._last_error)
                reason = "disconnected"
            self._fail_pending(
                DiscordServiceUnavailable(
                    self._last_error or "Discord connection was closed."
                )
            )
            self._close_client(client)
            client = None
            self._reset_connection_state()
            if self._stop_event.is_set():
                break
            if reason == "config":
                next_connect_at = 0.0
                _log.info("reconnecting to Discord RPC after settings change")
            elif reason == "stop":
                break
            else:
                next_connect_at = time.monotonic() + backoff
                backoff = min(30.0, backoff * 2.0)
                _log.warning(
                    "Discord RPC connection closed: %s",
                    self._last_error or "disconnected",
                )
                self._stop_event.wait(0.2)
        self._fail_incoming(
            DiscordServiceUnavailable("The Discord bridge is stopping.")
        )
        self._fail_pending(
            DiscordServiceUnavailable("The Discord bridge is stopping.")
        )
        self._close_client(client)
        self._client = None
        self._reset_connection_state()
        if self._on_exit is not None:
            try:
                self._on_exit()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# loopback HTTP server
# ---------------------------------------------------------------------------


def _friendly_authorize_error(exc: DiscordRPCError) -> str:
    code = exc.code
    if code == 5000 or exc.name == "OAUTH2_ERROR":
        text = str(exc).lower()
        if "cancel" in text or "denied" in text or "access_denied" in text:
            return "Discord authorization was cancelled or denied."
        if "redirect" in text:
            return (
                "Discord needs a redirect URI on your Discord application. Open the "
                "Discord Developer Portal \u2192 OAuth2 \u2192 Redirects, add "
                "http://127.0.0.1 as the first redirect URI, then click Connect Discord again."
            )
        return f"Discord authorization failed: {str(exc)[:160]}"
    if code == 4007 or exc.name == "INVALID_CLIENTID":
        return (
            "Discord rejected that Client ID. Check the Application ID in the "
            "Discord Developer Portal."
        )
    if code == 4006 or exc.name == "INVALID_PERMISSIONS":
        return str(exc)
    return str(exc) or "Discord authorization failed."


class LoopbackRpcServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(
        self,
        address: tuple[str, int],
        broker: DiscordBroker,
        token: str,
        home: Path,
    ) -> None:
        self.broker = broker
        self.token = token
        self.home = home
        super().__init__(address, RpcHttpHandler)

    def config_summary(self) -> dict[str, Any]:
        return self.broker.config_summary()


class RpcHttpHandler(BaseHTTPRequestHandler):
    server_version = "JarvisDiscordRPC/1.0"
    timeout = 10.0

    def log_message(self, _format: str, *args: Any) -> None:  # noqa: A003
        return None

    # -- helpers -----------------------------------------------------------

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        if length > 1024 * 1024:
            raise ValueError("Request body is too large.")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            raise ValueError("Invalid JSON body.") from None
        if not isinstance(data, dict):
            raise ValueError("Invalid JSON body.")
        return data

    def _authorized(self) -> bool:
        expected = str(getattr(self.server, "token", "") or "")
        provided = str(self.headers.get(TOKEN_HEADER) or "")
        return bool(expected) and hmac.compare_digest(
            provided.encode("utf-8"), expected.encode("utf-8")
        )

    def _safe(self, exc: Exception) -> str:
        broker: DiscordBroker = self.server.broker  # type: ignore[attr-defined]
        return broker._safe_error(exc)

    # -- routes ------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        path = urlparse(self.path).path
        if path == "/health":
            self._send(
                200,
                {"ok": True, "service": SERVICE_NAME, "pid": os.getpid()},
            )
            return
        if not self._authorized():
            self._send(401, {"ok": False, "error": "Unauthorized."})
            return
        if path == "/status":
            broker: DiscordBroker = self.server.broker  # type: ignore[attr-defined]
            self._send(
                200,
                {
                    "ok": True,
                    "status": broker.status(),
                    "config": self.server.config_summary(),  # type: ignore[attr-defined]
                },
            )
            return
        self._send(404, {"ok": False, "error": "Not found."})

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        path = urlparse(self.path).path
        if not self._authorized():
            self._send(401, {"ok": False, "error": "Unauthorized."})
            return
        try:
            body = self._read_json()
        except ValueError as exc:
            self._send(400, {"ok": False, "error": str(exc)})
            return
        if path == "/command":
            self._handle_command(body)
            return
        if path == "/authorize":
            self._handle_authorize(body)
            return
        if path == "/reload":
            broker: DiscordBroker = self.server.broker  # type: ignore[attr-defined]
            broker.reload()
            self._send(200, {"ok": True})
            return
        if path == "/shutdown":
            self._send(200, {"ok": True})
            server = self.server

            def trigger() -> None:
                try:
                    server.broker.stop()  # type: ignore[attr-defined]
                except Exception:
                    pass
                try:
                    server.shutdown()
                except Exception:
                    pass

            threading.Thread(
                target=trigger, name="discord-rpc-shutdown", daemon=True
            ).start()
            return
        self._send(404, {"ok": False, "error": "Not found."})

    def _handle_command(self, body: dict[str, Any]) -> None:
        broker: DiscordBroker = self.server.broker  # type: ignore[attr-defined]
        cmd = str(body.get("cmd") or "").strip().upper()
        args = body.get("args") if isinstance(body.get("args"), dict) else {}
        if not cmd:
            self._send(400, {"ok": False, "error": "Command is required."})
            return
        if cmd == "AUTHORIZE":
            self._handle_authorize(args)
            return
        if cmd not in ALLOWED_COMMANDS:
            self._send(400, {"ok": False, "error": "Unknown Discord RPC command."})
            return
        try:
            data = broker.execute(cmd, args)
        except DiscordServiceUnavailable as exc:
            self._send(200, {"ok": False, "unavailable": True, "error": self._safe(exc)})
            return
        except DiscordRPCConnectionError as exc:
            self._send(200, {"ok": False, "unavailable": True, "error": self._safe(exc)})
            return
        except DiscordRPCError as exc:
            self._send(
                200,
                {
                    "ok": False,
                    "error": self._safe(exc),
                    "code": exc.code,
                    "name": exc.name,
                },
            )
            return
        except ValueError as exc:
            self._send(400, {"ok": False, "error": self._safe(exc)})
            return
        except Exception as exc:  # pragma: no cover - defensive
            _log.warning("Discord RPC command %s failed: %s", cmd, self._safe(exc))
            self._send(
                200,
                {
                    "ok": False,
                    "unavailable": True,
                    "error": "The Discord bridge hit an unexpected error.",
                },
            )
            return
        self._send(200, {"ok": True, "data": data})

    def _handle_authorize(self, body: dict[str, Any]) -> None:
        broker: DiscordBroker = self.server.broker  # type: ignore[attr-defined]
        try:
            data = broker.execute("AUTHORIZE", body)
        except DiscordServiceUnavailable as exc:
            self._send(200, {"ok": False, "unavailable": True, "error": self._safe(exc)})
            return
        except DiscordRPCConnectionError as exc:
            self._send(200, {"ok": False, "unavailable": True, "error": self._safe(exc)})
            return
        except DiscordRPCError as exc:
            self._send(
                200,
                {
                    "ok": False,
                    "error": _friendly_authorize_error(exc),
                    "code": exc.code,
                    "name": exc.name,
                },
            )
            return
        except Exception as exc:  # pragma: no cover - defensive
            _log.warning("Discord RPC authorize failed: %s", self._safe(exc))
            self._send(
                200,
                {
                    "ok": False,
                    "unavailable": True,
                    "error": "Discord authorization failed unexpectedly.",
                },
            )
            return
        self._send(200, {"ok": True, "data": data})


# ---------------------------------------------------------------------------
# serve / CLI
# ---------------------------------------------------------------------------


def _remove_own_state(home_path: Path) -> None:
    path = state_path(home_path)
    try:
        state = _read_json(path)
        if int(state.get("pid") or 0) == os.getpid():
            path.unlink()
    except Exception:
        pass


def serve(home: str | Path | None = None, *, port: int | None = None) -> int:
    """Run the loopback bridge until stopped (blocking)."""
    home_path = config_home(home)
    setup_logging(home_path)
    port_value = int(port) if port is not None else resolve_port(home_path)
    probe_status, probe_payload = _http_json(
        "GET", f"http://127.0.0.1:{port_value}/health", timeout=0.6
    )
    if (
        probe_status == 200
        and isinstance(probe_payload, dict)
        and probe_payload.get("service") == SERVICE_NAME
    ):
        return 0
    token = secrets.token_urlsafe(32)
    server_holder: list[LoopbackRpcServer] = []

    def stop_server_when_broker_exits() -> None:
        if server_holder:
            try:
                server_holder[0].shutdown()
            except Exception:
                pass

    broker = DiscordBroker(
        home_path,
        exit_when_unconfigured=True,
        on_exit=stop_server_when_broker_exits,
    )
    try:
        server = LoopbackRpcServer(
            ("127.0.0.1", port_value), broker, token, home_path
        )
    except OSError:
        return 0
    server_holder.append(server)
    actual_port = int(server.server_address[1])
    _write_private_json(
        state_path(home_path),
        {
            "service": SERVICE_NAME,
            "port": actual_port,
            "token": token,
            "pid": os.getpid(),
            "started_at": time.time(),
        },
    )
    broker.start()
    _log.info("Discord RPC bridge listening on 127.0.0.1:%s", actual_port)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        broker.stop()
        try:
            server.server_close()
        except Exception:
            pass
        _remove_own_state(home_path)
        _log.info("Discord RPC bridge stopped")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="jarvis-discord-rpc",
        description="Persistent local Discord RPC bridge for Jarvis Pilot.",
    )
    parser.add_argument("--serve", action="store_true", help="run the bridge")
    parser.add_argument("--status", action="store_true", help="print bridge status")
    parser.add_argument("--stop", action="store_true", help="stop a running bridge")
    parser.add_argument("--home", default="", help="config folder override")
    args = parser.parse_args(argv)
    home = args.home or None
    if args.status:
        payload = {
            "health": health(home),
            "status": status(home),
        }
        print(json.dumps(payload, indent=2))
        return 0 if payload["health"] else 1
    if args.stop:
        stopped = shutdown_service(home)
        print("stopped" if stopped else "not running")
        return 0
    if args.serve:
        return serve(home)
    parser.print_help()
    return 2


__all__ = [
    "ALLOWED_COMMANDS",
    "AUTHORIZE_TIMEOUT",
    "COMMAND_TIMEOUT",
    "DEFAULT_PORT",
    "DiscordBroker",
    "ENV_PORT",
    "LoopbackRpcServer",
    "SERVICE_NAME",
    "STATE_FILE",
    "TOKEN_HEADER",
    "authorize_code",
    "call",
    "config_home",
    "configured",
    "ensure_running",
    "health",
    "reload_service",
    "resolve_port",
    "serve",
    "setup_logging",
    "shutdown_service",
    "state_path",
    "status",
]


if __name__ == "__main__":
    raise SystemExit(main())
