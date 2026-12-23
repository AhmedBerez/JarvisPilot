"""Minimal Discord local RPC client over the desktop app's IPC pipe.

Standard library only.  The wire format is the documented Discord RPC IPC
framing: an 8-byte little-endian header ``(opcode uint32, length uint32)``
followed by a UTF-8 JSON payload.  Opcodes: HANDSHAKE=0, FRAME=1, CLOSE=2,
PING=3, PONG=4.

The desktop client listens on ``\\\\.\\pipe\\discord-ipc-0`` through
``discord-ipc-9``.  Connections are rate limited to two per minute, so the
caller (``discord_rpc_service``) keeps one long-lived connection open instead
of reconnecting for every command.

Nothing in this module logs or returns OAuth tokens; callers pass tokens in
command arguments and are responsible for keeping them private.
"""

from __future__ import annotations

import json
import os
import select
import socket
import struct
import threading
import time
import uuid
from typing import Any, Callable

OP_HANDSHAKE = 0
OP_FRAME = 1
OP_CLOSE = 2
OP_PING = 3
OP_PONG = 4

HEADER = struct.Struct("<II")
MAX_FRAME_BYTES = 4 * 1024 * 1024
PIPE_PREFIX = r"\\.\pipe\discord-ipc-"
PIPE_INDICES = tuple(range(10))

#: Documented RPC error names (see Discord Developer Docs -> RPC -> RPC Errors).
RPC_ERROR_NAMES: dict[int, str] = {
    1000: "UNKNOWN_ERROR",
    1001: "SERVICE_UNAVAILABLE",
    1002: "TRANSACTION_ABORTED",
    4000: "INVALID_PAYLOAD",
    4002: "INVALID_COMMAND",
    4003: "INVALID_GUILD",
    4004: "INVALID_EVENT",
    4005: "INVALID_CHANNEL",
    4006: "INVALID_PERMISSIONS",
    4007: "INVALID_CLIENTID",
    4008: "INVALID_ORIGIN",
    4009: "INVALID_TOKEN",
    4010: "INVALID_USER",
    4011: "INVALID_INVITE",
    4018: "INVALID_SOUND",
    5000: "OAUTH2_ERROR",
    5001: "SELECT_CHANNEL_TIMED_OUT",
    5002: "GET_GUILD_TIMED_OUT",
    5003: "SELECT_VOICE_FORCE_REQUIRED",
    5011: "RATE_LIMITED",
}


class DiscordRPCError(RuntimeError):
    """A logical error returned by Discord's RPC server (``evt=ERROR``)."""

    def __init__(self, message: str, *, code: int | None = None, name: str = "") -> None:
        super().__init__(str(message))
        self.code = code
        self.name = name or (RPC_ERROR_NAMES.get(code, "") if code is not None else "")


class DiscordRPCConnectionError(DiscordRPCError):
    """Transport, handshake, or timeout failure (not a logical Discord error)."""

    def __init__(self, message: str) -> None:
        super().__init__(str(message), code=None, name="CONNECTION_ERROR")


class DiscordRPCTimeout(DiscordRPCConnectionError):
    """No frame arrived within the requested read timeout (connection is fine)."""

    def __init__(self, message: str = "Timed out waiting for Discord.") -> None:
        super().__init__(message)


class DiscordServiceUnavailable(RuntimeError):
    """The local RPC bridge or the Discord desktop app is not reachable."""


# ---------------------------------------------------------------------------
# framing
# ---------------------------------------------------------------------------


def encode_frame(opcode: int, payload: Any) -> bytes:
    """Encode one RPC frame (header + JSON body)."""
    body = json.dumps(
        payload if payload is not None else {}, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return HEADER.pack(int(opcode) & 0xFFFFFFFF, len(body)) + body


def decode_header(raw: bytes) -> tuple[int, int]:
    """Return ``(opcode, length)`` from an 8-byte header."""
    if len(raw) != HEADER.size:
        raise DiscordRPCConnectionError("Incomplete RPC frame header.")
    return HEADER.unpack(raw)


def _error_from_payload(payload: Any) -> DiscordRPCError:
    """Build a :class:`DiscordRPCError` from an ERROR frame or CLOSE payload."""
    code: int | None = None
    message = "Discord returned an RPC error."
    data = payload
    if isinstance(payload, dict) and "data" in payload:
        data = payload.get("data")
    if isinstance(data, dict):
        raw_code = data.get("code")
        try:
            code = int(raw_code) if raw_code is not None else None
        except (TypeError, ValueError):
            code = None
        text = str(data.get("message") or "").strip()
        if text:
            message = text
    elif isinstance(data, str) and data.strip():
        message = data.strip()
    name = RPC_ERROR_NAMES.get(code, "") if code is not None else ""
    if not message or message == "Discord returned an RPC error.":
        message = name or message
    return DiscordRPCError(message, code=code, name=name)


# ---------------------------------------------------------------------------
# transports
# ---------------------------------------------------------------------------


class SocketTransport:
    """Byte-stream transport over a connected socket (used by tests)."""

    def __init__(self, sock: socket.socket, *, name: str = "socket") -> None:
        self._sock = sock
        self.name = name
        self._send_lock = threading.Lock()
        self._closed = False

    def send_all(self, data: bytes) -> None:
        with self._send_lock:
            if self._closed:
                raise DiscordRPCConnectionError("Connection to Discord is closed.")
            try:
                self._sock.sendall(data)
            except OSError as exc:
                raise DiscordRPCConnectionError(f"Could not send to Discord ({exc}).") from None

    def read_some(self, max_bytes: int, timeout: float) -> bytes:
        """Read whatever arrives first (up to ``max_bytes``); never drops bytes."""
        if max_bytes <= 0:
            return b""
        if self._closed:
            raise DiscordRPCConnectionError("Connection to Discord is closed.")
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DiscordRPCTimeout()
            try:
                ready, _w, _x = select.select([self._sock], [], [], remaining)
            except (OSError, ValueError):
                raise DiscordRPCConnectionError("Discord closed the RPC connection.") from None
            if not ready:
                raise DiscordRPCTimeout()
            try:
                chunk = self._sock.recv(min(int(max_bytes), 65536))
            except OSError:
                raise DiscordRPCConnectionError("Discord closed the RPC connection.") from None
            if not chunk:
                raise DiscordRPCConnectionError("Discord closed the RPC connection.")
            return chunk

    def read_exact(self, count: int, timeout: float) -> bytes:
        if count <= 0:
            return b""
        deadline = time.monotonic() + max(0.0, float(timeout))
        chunks = bytearray()
        while len(chunks) < count:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DiscordRPCTimeout()
            chunks.extend(self.read_some(count - len(chunks), remaining))
        return bytes(chunks)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._sock.close()
        except OSError:
            pass


class PipeTransport:
    """Windows named-pipe transport using kernel32 directly (no extra deps)."""

    def __init__(self, handle: int, pipe_name: str) -> None:
        self._handle = int(handle)
        self.name = pipe_name
        self._send_lock = threading.Lock()
        self._closed = False

    @classmethod
    def connect(cls, index: int) -> "PipeTransport":
        if os.name != "nt":
            raise DiscordRPCConnectionError("Discord IPC pipes are only available on Windows.")
        pipe_name = f"{PIPE_PREFIX}{int(index)}"
        handle = _create_file(pipe_name)
        if not handle:
            raise DiscordRPCConnectionError(
                f"Could not open Discord RPC pipe {pipe_name}."
            )
        return cls(handle, pipe_name)

    def send_all(self, data: bytes) -> None:
        with self._send_lock:
            if self._closed:
                raise DiscordRPCConnectionError("Connection to Discord is closed.")
            view = memoryview(data)
            offset = 0
            while offset < len(view):
                chunk = bytes(view[offset:])
                written = _write_file(self._handle, chunk)
                if written <= 0:
                    raise DiscordRPCConnectionError("Could not send to Discord.")
                offset += written

    def read_some(self, max_bytes: int, timeout: float) -> bytes:
        """Read available bytes (up to ``max_bytes``), waiting up to ``timeout``."""
        if max_bytes <= 0:
            return b""
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            if self._closed:
                raise DiscordRPCConnectionError("Connection to Discord is closed.")
            try:
                available = _peek_named_pipe(self._handle)
            except OSError:
                raise DiscordRPCConnectionError("Discord closed the RPC connection.") from None
            if available > 0:
                try:
                    data = _read_file(self._handle, min(available, int(max_bytes), 65536))
                except OSError:
                    raise DiscordRPCConnectionError("Discord closed the RPC connection.") from None
                if not data:
                    raise DiscordRPCConnectionError("Discord closed the RPC connection.")
                return data
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DiscordRPCTimeout()
            time.sleep(min(0.02, max(0.005, remaining)))

    def read_exact(self, count: int, timeout: float) -> bytes:
        if count <= 0:
            return b""
        deadline = time.monotonic() + max(0.0, float(timeout))
        chunks = bytearray()
        while len(chunks) < count:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DiscordRPCTimeout()
            chunks.extend(self.read_some(count - len(chunks), remaining))
        return bytes(chunks)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        _close_handle(self._handle)


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _OPEN_EXISTING = 3
    _ERROR_MORE_DATA = 234

    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = ctypes.c_void_p
    _kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    _kernel32.ReadFile.restype = wintypes.BOOL
    _kernel32.WriteFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    _kernel32.WriteFile.restype = wintypes.BOOL
    _kernel32.PeekNamedPipe.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.PeekNamedPipe.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    def _create_file(pipe_name: str) -> int:
        handle = _kernel32.CreateFileW(
            pipe_name,
            _GENERIC_READ | _GENERIC_WRITE,
            0,
            None,
            _OPEN_EXISTING,
            0,
            None,
        )
        if not handle or handle == ctypes.c_void_p(-1).value:
            return 0
        return int(handle)

    def _peek_named_pipe(handle: int) -> int:
        available = wintypes.DWORD(0)
        ok = _kernel32.PeekNamedPipe(
            handle, None, 0, None, ctypes.byref(available), None
        )
        if not ok:
            raise OSError(ctypes.get_last_error(), "PeekNamedPipe failed")
        return int(available.value)

    def _read_file(handle: int, count: int) -> bytes:
        buffer = ctypes.create_string_buffer(count)
        read = wintypes.DWORD(0)
        ok = _kernel32.ReadFile(
            handle, buffer, count, ctypes.byref(read), None
        )
        if not ok:
            error = ctypes.get_last_error()
            if error == _ERROR_MORE_DATA and read.value > 0:
                return buffer.raw[: read.value]
            raise OSError(error, "ReadFile failed")
        return buffer.raw[: read.value]

    def _write_file(handle: int, data: bytes) -> int:
        written = wintypes.DWORD(0)
        ok = _kernel32.WriteFile(
            handle, data, len(data), ctypes.byref(written), None
        )
        if not ok:
            raise OSError(ctypes.get_last_error(), "WriteFile failed")
        return int(written.value)

    def _close_handle(handle: int) -> None:
        try:
            _kernel32.CloseHandle(handle)
        except Exception:
            pass
else:  # pragma: no cover - non-Windows development fallback

    def _create_file(pipe_name: str) -> int:
        return 0

    def _peek_named_pipe(handle: int) -> int:
        raise OSError("not available")

    def _read_file(handle: int, count: int) -> bytes:
        raise OSError("not available")

    def _write_file(handle: int, data: bytes) -> int:
        raise OSError("not available")

    def _close_handle(handle: int) -> None:
        return None


def default_transport_factory() -> Any:
    """Connect to the first available Discord IPC pipe (0..9)."""
    last_error: Exception | None = None
    for index in PIPE_INDICES:
        try:
            return PipeTransport.connect(index)
        except Exception as exc:  # try the next pipe slot
            last_error = exc
    raise DiscordRPCConnectionError(
        "Discord desktop app is not running (no Discord RPC pipe found)."
    ) from last_error


# ---------------------------------------------------------------------------
# RPC client
# ---------------------------------------------------------------------------


class DiscordRPCClient:
    """One Discord RPC connection with handshake, commands, and timeouts."""

    def __init__(
        self,
        client_id: str,
        *,
        transport_factory: Callable[[], Any] | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        max_frame_bytes: int = MAX_FRAME_BYTES,
    ) -> None:
        self.client_id = str(client_id or "").strip()
        self._transport_factory = transport_factory or default_transport_factory
        self._on_event = on_event
        self._max_frame_bytes = int(max_frame_bytes)
        self._transport: Any = None
        self._rx = bytearray()
        self.ready: dict[str, Any] = {}
        self.user: dict[str, Any] | None = None
        self.last_event: dict[str, Any] | None = None

    # -- lifecycle ---------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._transport is not None

    def connect(self, *, timeout: float = 10.0) -> dict[str, Any]:
        """Open the transport, send HANDSHAKE, and wait for READY."""
        if not self.client_id:
            raise DiscordRPCConnectionError("A Discord Client ID is required for RPC.")
        if self._transport is not None:
            self.close()
        self._rx.clear()
        try:
            self._transport = self._transport_factory()
        except DiscordRPCConnectionError:
            raise
        except Exception as exc:
            raise DiscordRPCConnectionError(
                f"Could not connect to Discord RPC ({exc})."
            ) from None
        try:
            self._send_frame(OP_HANDSHAKE, {"v": 1, "client_id": self.client_id})
            deadline = time.monotonic() + max(0.1, float(timeout))
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise DiscordRPCConnectionError(
                        "Discord did not finish the RPC handshake in time."
                    )
                opcode, payload = self._read_frame(remaining)
                if opcode == OP_PING:
                    self._send_frame(OP_PONG, payload)
                    continue
                if opcode == OP_PONG:
                    continue
                if opcode == OP_CLOSE:
                    raise _error_from_payload(payload)
                if opcode != OP_FRAME or not isinstance(payload, dict):
                    continue
                event = str(payload.get("evt") or "")
                if event == "READY":
                    data = payload.get("data")
                    self.ready = data if isinstance(data, dict) else {}
                    user = self.ready.get("user")
                    self.user = user if isinstance(user, dict) else None
                    return self.ready
                if event == "ERROR":
                    raise _error_from_payload(payload)
                self._dispatch(payload)
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        transport = self._transport
        self._transport = None
        if transport is not None:
            try:
                transport.close()
            except Exception:
                pass

    # -- framing -----------------------------------------------------------

    def send_frame(self, opcode: int, payload: Any) -> None:
        """Send one raw RPC frame (used by the broker event loop)."""
        self._send_frame(opcode, payload)

    def poll_frame(self, timeout: float) -> tuple[int, Any] | None:
        """Read the next frame, or return ``None`` if none arrives in time.

        Partial frames stay buffered for the next call; a real disconnect
        still raises :class:`DiscordRPCConnectionError`.
        """
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            frame = self._parse_buffered()
            if frame is not None:
                return frame
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                self._recv_more(remaining)
            except DiscordRPCTimeout:
                return self._parse_buffered()

    def _send_frame(self, opcode: int, payload: Any) -> None:
        transport = self._transport
        if transport is None:
            raise DiscordRPCConnectionError("Not connected to Discord.")
        try:
            transport.send_all(encode_frame(opcode, payload))
        except DiscordRPCError:
            raise
        except Exception as exc:
            raise DiscordRPCConnectionError(
                f"Could not send to Discord ({exc})."
            ) from None

    def _recv_more(self, timeout: float) -> None:
        transport = self._transport
        if transport is None:
            raise DiscordRPCConnectionError("Not connected to Discord.")
        try:
            data = transport.read_some(65536, max(0.0, float(timeout)))
        except DiscordRPCError:
            raise
        except Exception as exc:
            raise DiscordRPCConnectionError(
                f"Could not read from Discord ({exc})."
            ) from None
        if data:
            self._rx.extend(data)

    def _parse_buffered(self) -> tuple[int, Any] | None:
        if len(self._rx) < HEADER.size:
            return None
        opcode, length = decode_header(bytes(self._rx[: HEADER.size]))
        if length > self._max_frame_bytes:
            raise DiscordRPCConnectionError("Discord sent an oversized RPC frame.")
        total = HEADER.size + length
        if len(self._rx) < total:
            return None
        body = bytes(self._rx[HEADER.size:total])
        del self._rx[:total]
        if not body:
            payload: Any = {}
        else:
            try:
                payload = json.loads(body.decode("utf-8"))
            except Exception:
                raise DiscordRPCConnectionError("Discord sent an invalid RPC frame.") from None
        return opcode, payload

    def _read_frame(self, timeout: float) -> tuple[int, Any]:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            frame = self._parse_buffered()
            if frame is not None:
                return frame
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DiscordRPCTimeout()
            self._recv_more(remaining)

    def _dispatch(self, payload: Any) -> None:
        if isinstance(payload, dict):
            self.last_event = payload
            if self._on_event is not None:
                try:
                    self._on_event(payload)
                except Exception:
                    pass

    # -- commands ----------------------------------------------------------

    def command(
        self,
        cmd: str,
        args: dict[str, Any] | None = None,
        *,
        timeout: float = 15.0,
        evt: str | None = None,
    ) -> Any:
        """Send one RPC command and return its ``data`` (raises on ERROR)."""
        if self._transport is None:
            raise DiscordRPCConnectionError("Not connected to Discord.")
        name = str(cmd or "").strip().upper()
        if not name:
            raise ValueError("command name is required")
        nonce = uuid.uuid4().hex
        frame: dict[str, Any] = {"cmd": name, "nonce": nonce, "args": args or {}}
        if evt:
            frame["evt"] = str(evt)
        self._send_frame(OP_FRAME, frame)
        deadline = time.monotonic() + max(0.1, float(timeout))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DiscordRPCConnectionError(
                    f"Discord did not answer {name} in time."
                )
            opcode, payload = self._read_frame(remaining)
            if opcode == OP_PING:
                self._send_frame(OP_PONG, payload)
                continue
            if opcode == OP_PONG:
                continue
            if opcode == OP_CLOSE:
                raise _error_from_payload(payload)
            if opcode != OP_FRAME or not isinstance(payload, dict):
                continue
            if payload.get("nonce") == nonce:
                if str(payload.get("evt") or "") == "ERROR":
                    raise _error_from_payload(payload)
                return payload.get("data")
            # A dispatch event or unrelated frame: record it and keep waiting.
            self._dispatch(payload)

    # -- command helpers ---------------------------------------------------

    def authorize(
        self,
        *,
        scopes: Any,
        client_id: str | None = None,
        code_challenge: str | None = None,
        code_challenge_method: str = "S256",
        state: str | None = None,
        prompt: str = "consent",
        timeout: float = 180.0,
    ) -> str:
        """Run the RPC AUTHORIZE flow and return the one-time OAuth code."""
        args: dict[str, Any] = {
            "client_id": str(client_id or self.client_id),
            "scopes": list(scopes) if not isinstance(scopes, str) else scopes,
            # Over IPC, redirect_uri is refused; response_type=code uses the app's
            # first registered redirect, which the token exchange names instead.
            "response_type": "code",
        }
        if code_challenge:
            args["code_challenge"] = code_challenge
            args["code_challenge_method"] = code_challenge_method or "S256"
        if state:
            args["state"] = state
        if prompt:
            args["prompt"] = prompt
        data = self.command("AUTHORIZE", args, timeout=timeout)
        code = str((data or {}).get("code") or "") if isinstance(data, dict) else ""
        if not code:
            raise DiscordRPCError("Discord did not return an authorization code.")
        return code

    def authenticate(self, access_token: str, *, timeout: float = 15.0) -> Any:
        return self.command(
            "AUTHENTICATE", {"access_token": str(access_token)}, timeout=timeout
        )

    def subscribe(self, evt: str, args: dict[str, Any] | None = None) -> Any:
        return self.command("SUBSCRIBE", args or {}, evt=evt)

    def unsubscribe(self, evt: str, args: dict[str, Any] | None = None) -> Any:
        return self.command("UNSUBSCRIBE", args or {}, evt=evt)

    def get_voice_settings(self) -> Any:
        return self.command("GET_VOICE_SETTINGS")

    def set_voice_settings(self, args: dict[str, Any]) -> Any:
        return self.command("SET_VOICE_SETTINGS", args)

    def get_selected_voice_channel(self) -> Any:
        return self.command("GET_SELECTED_VOICE_CHANNEL")

    def select_voice_channel(
        self,
        channel_id: str | None,
        *,
        force: bool = False,
        navigate: bool = False,
        timeout: int = 15,
    ) -> Any:
        return self.command(
            "SELECT_VOICE_CHANNEL",
            {
                "channel_id": channel_id,
                "timeout": int(timeout),
                "force": bool(force),
                "navigate": bool(navigate),
            },
            timeout=max(20.0, float(timeout) + 5.0),
        )

    def get_guilds(self) -> Any:
        return self.command("GET_GUILDS")

    def get_channels(self, guild_id: str) -> Any:
        return self.command("GET_CHANNELS", {"guild_id": str(guild_id)})

    def get_channel(self, channel_id: str) -> Any:
        return self.command("GET_CHANNEL", {"channel_id": str(channel_id)})

    def push_to_talk(self, active: bool) -> Any:
        return self.command("PUSH_TO_TALK", {"active": bool(active)})

    def toggle_video(self) -> Any:
        return self.command("TOGGLE_VIDEO", {})

    def toggle_screenshare(self) -> Any:
        return self.command("TOGGLE_SCREENSHARE", {})

    def get_soundboard_sounds(self) -> Any:
        return self.command("GET_SOUNDBOARD_SOUNDS")

    def play_soundboard_sound(
        self, sound_id: str, guild_id: str | None = None
    ) -> Any:
        args: dict[str, Any] = {"sound_id": str(sound_id)}
        if guild_id:
            args["guild_id"] = str(guild_id)
        return self.command("PLAY_SOUNDBOARD_SOUND", args)


__all__ = [
    "DiscordRPCClient",
    "DiscordRPCConnectionError",
    "DiscordRPCError",
    "DiscordRPCTimeout",
    "DiscordServiceUnavailable",
    "HEADER",
    "MAX_FRAME_BYTES",
    "OP_CLOSE",
    "OP_FRAME",
    "OP_HANDSHAKE",
    "OP_PING",
    "OP_PONG",
    "PIPE_PREFIX",
    "PipeTransport",
    "RPC_ERROR_NAMES",
    "SocketTransport",
    "decode_header",
    "default_transport_factory",
    "encode_frame",
]
