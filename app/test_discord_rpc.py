"""Non-blocking verification for Jarvis Pilot's full Discord control.

Covers the stdlib-only Discord RPC transport/client, OAuth PKCE helpers,
bot REST client, persistent local RPC bridge + loopback HTTP API, the
integration layer (state-aware RPC + hotkey fallback), and the new fast
action intents.  All network/Discord calls are injected fakes; nothing
here contacts Discord or touches the user's real live config.

Run with the OpenJarvis venv Python:
  python test_discord_rpc.py
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import patch

WORKSPACE = Path(__file__).resolve().parent
sys.path.insert(0, str(WORKSPACE))

import access_control
import discord_bot
import discord_integration
import discord_rpc
import discord_rpc_service
import fast_actions
from discord_rpc import (
    HEADER,
    MAX_FRAME_BYTES,
    OP_CLOSE,
    OP_FRAME,
    OP_HANDSHAKE,
    OP_PING,
    OP_PONG,
    DiscordRPCClient,
    DiscordRPCConnectionError,
    DiscordRPCError,
    DiscordRPCTimeout,
    DiscordServiceUnavailable,
    SocketTransport,
    decode_header,
    encode_frame,
)
from discord_rpc_service import (
    DiscordBroker,
    LoopbackRpcServer,
    SERVICE_NAME,
    STATE_FILE,
    TOKEN_HEADER,
)

logging.getLogger("jarvis-discord-rpc").addHandler(logging.NullHandler())

FAKE_CLIENT_ID = "123456789012345678"
FAKE_BOT_TOKEN = "FAKE-BOT-TOKEN-abcdefghijklmnopqrstuvwxyz012345"
FAKE_ACCESS = "FAKE-ACCESS-TOKEN-0123456789abcdef"
FAKE_REFRESH = "FAKE-REFRESH-TOKEN-0123456789abcdef"
FUTURE = time.time() + 604800


def wait_for(predicate, timeout: float = 4.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(interval)
    return False


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def make_home(tmp: str | Path, **integrations) -> Path:
    home = Path(tmp) / "home"
    base = {
        "discord_enabled": True,
        "discord_rpc_enabled": False,
        "discord_client_id": "",
        "discord_bot_enabled": False,
        "discord_default_guild": "",
    }
    base.update(integrations)
    write_json(home / "integrations.json", base)
    return home


def store_tokens(home: Path, access: str = FAKE_ACCESS, refresh: str = FAKE_REFRESH,
                 expires_at: float | None = None) -> None:
    write_json(
        home / "discord_token.json",
        {
            "access_token": access,
            "refresh_token": refresh,
            "expires_at": FUTURE if expires_at is None else expires_at,
            "token_type": "Bearer",
        },
    )


def store_bot_token(home: Path, token: str = FAKE_BOT_TOKEN) -> None:
    write_json(home / "discord_bot_token.json", {"token": token})


# ---------------------------------------------------------------------------
# fake Discord RPC peer over a socketpair
# ---------------------------------------------------------------------------


class FakeDiscord:
    """A tiny scripted Discord IPC peer on the server end of a socketpair."""

    def __init__(self, handler=None) -> None:
        self.conn, self.server = socket.socketpair()
        self.responses: dict[str, object] = {}
        self._handler = handler or self._default
        self._send_lock = threading.Lock()
        self.received: list[tuple[int, object]] = []
        self.failed: BaseException | None = None
        self.closed = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    # -- outbound ---------------------------------------------------------
    def send_frame(self, opcode: int, payload) -> None:
        data = encode_frame(opcode, payload)
        with self._send_lock:
            try:
                self.server.sendall(data)
            except OSError:
                pass

    def send_raw(self, data: bytes) -> None:
        with self._send_lock:
            try:
                self.server.sendall(data)
            except OSError:
                pass

    def reply(self, payload: dict, *, data=None, evt: str | None = None) -> None:
        frame: dict = {"cmd": payload.get("cmd"), "nonce": payload.get("nonce")}
        if evt:
            frame["evt"] = evt
        if data is not None or evt != "ERROR":
            frame["data"] = data
        self.send_frame(OP_FRAME, frame)

    # -- inbound ----------------------------------------------------------
    def _read_exact(self, count: int) -> bytes | None:
        buf = bytearray()
        while len(buf) < count:
            try:
                chunk = self.server.recv(count - len(buf))
            except OSError:
                return None
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _run(self) -> None:
        try:
            while True:
                header = self._read_exact(HEADER.size)
                if header is None:
                    break
                opcode, length = decode_header(header)
                body = self._read_exact(length) if length else b""
                if body is None:
                    break
                payload = json.loads(body.decode("utf-8")) if body else None
                self.received.append((opcode, payload))
                self._handler(self, opcode, payload)
        except BaseException as exc:  # pragma: no cover - debugging aid
            self.failed = exc
        finally:
            self.closed.set()

    def _default(self, peer: "FakeDiscord", opcode: int, payload) -> None:
        if opcode == OP_HANDSHAKE:
            peer.send_frame(
                OP_FRAME,
                {
                    "cmd": "DISPATCH",
                    "evt": "READY",
                    "data": {
                        "v": 1,
                        "config": {"cdn_host": "cdn.discordapp.com"},
                        "user": {
                            "id": "424242424242424242",
                            "username": "tester",
                            "global_name": "Tester",
                        },
                    },
                },
            )
            return
        if opcode == OP_FRAME and isinstance(payload, dict):
            cmd = str(payload.get("cmd") or "")
            spec = peer.responses.get(cmd, {})
            if callable(spec):
                spec = spec(payload)
            if (
                isinstance(spec, tuple)
                and len(spec) == 2
                and spec[0] in {"ERROR", "DISPATCH"}
            ):
                peer.reply(payload, data=spec[1], evt=spec[0])
            elif isinstance(spec, Exception):
                raise spec
            else:
                peer.reply(payload, data=spec)
            return
        if opcode == OP_PING:
            peer.send_frame(OP_PONG, payload)

    def close(self) -> None:
        for sock in (self.server, self.conn):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        self.thread.join(timeout=2.0)

    def commands(self, name: str) -> list[dict]:
        return [
            payload
            for opcode, payload in list(self.received)
            if opcode == OP_FRAME and isinstance(payload, dict) and payload.get("cmd") == name
        ]


def rpc_client(peer: FakeDiscord, client_id: str = FAKE_CLIENT_ID, **kwargs) -> DiscordRPCClient:
    kwargs.setdefault("transport_factory", lambda: SocketTransport(peer.conn))
    return DiscordRPCClient(client_id, **kwargs)


# ---------------------------------------------------------------------------
# framing + transport
# ---------------------------------------------------------------------------


class FramingTests(unittest.TestCase):
    def test_encode_decode_roundtrip_and_unicode(self) -> None:
        raw = encode_frame(OP_FRAME, {"cmd": "SAY", "text": "héllo ✓"})
        opcode, length = decode_header(raw[: HEADER.size])
        self.assertEqual(opcode, OP_FRAME)
        self.assertEqual(length, len(raw) - HEADER.size)
        self.assertEqual(json.loads(raw[HEADER.size:].decode("utf-8"))["text"], "héllo ✓")
        self.assertEqual(decode_header(HEADER.pack(3, 0)), (3, 0))

    def test_decode_header_rejects_short(self) -> None:
        with self.assertRaises(DiscordRPCConnectionError):
            decode_header(b"\x01\x02")

    def test_error_from_payload_shapes(self) -> None:
        err = discord_rpc._error_from_payload(
            {"evt": "ERROR", "data": {"code": 5003, "message": "force required"}}
        )
        self.assertEqual(err.code, 5003)
        self.assertEqual(err.name, "SELECT_VOICE_FORCE_REQUIRED")
        self.assertEqual(str(err), "force required")
        err = discord_rpc._error_from_payload({"code": 4006})
        self.assertEqual(err.name, "INVALID_PERMISSIONS")
        self.assertEqual(str(err), "INVALID_PERMISSIONS")
        err = discord_rpc._error_from_payload({"data": "plain text"})
        self.assertIsNone(err.code)
        self.assertEqual(str(err), "plain text")
        err = discord_rpc._error_from_payload("weird")
        self.assertIsNone(err.code)
        self.assertTrue(str(err))
        err = discord_rpc._error_from_payload({"data": {"code": "4005"}})
        self.assertEqual(err.code, 4005)
        self.assertEqual(err.name, "INVALID_CHANNEL")

    def test_error_attributes(self) -> None:
        err = DiscordRPCError("boom", code=9999)
        self.assertEqual(err.code, 9999)
        self.assertEqual(err.name, "")
        timeout = DiscordRPCTimeout()
        self.assertIsInstance(timeout, DiscordRPCConnectionError)
        self.assertTrue(timeout.code is None)
        self.assertEqual(timeout.name, "CONNECTION_ERROR")


class SocketTransportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.a, self.b = socket.socketpair()
        self.transport = SocketTransport(self.a)

    def tearDown(self) -> None:
        self.transport.close()
        self.b.close()

    def test_send_all_and_read_exact_across_chunks(self) -> None:
        self.b.sendall(b"abc")
        self.b.sendall(b"defgh")
        self.assertEqual(self.transport.read_exact(8, 2.0), b"abcdefgh")

    def test_read_some_timeout_and_disconnect(self) -> None:
        with self.assertRaises(DiscordRPCTimeout):
            self.transport.read_some(10, 0.02)
        self.assertEqual(self.transport.read_some(0, 1.0), b"")
        self.transport.send_all(b"xy")
        self.assertEqual(self.b.recv(2), b"xy")
        self.b.close()
        with self.assertRaises(DiscordRPCConnectionError):
            self.transport.read_some(10, 0.5)

    def test_closed_transport_errors(self) -> None:
        self.transport.close()
        with self.assertRaises(DiscordRPCConnectionError):
            self.transport.send_all(b"x")
        with self.assertRaises(DiscordRPCConnectionError):
            self.transport.read_some(4, 0.1)
        with self.assertRaises(DiscordRPCConnectionError):
            self.transport.read_exact(4, 0.1)

    def test_default_transport_factory_tries_pipes(self) -> None:
        calls: list[int] = []

        def fake_connect(cls, index):
            calls.append(index)
            if index < 2:
                raise DiscordRPCConnectionError("nope")
            return "fake-pipe"

        with patch.object(discord_rpc.PipeTransport, "connect", classmethod(fake_connect)):
            self.assertEqual(discord_rpc.default_transport_factory(), "fake-pipe")
            self.assertEqual(calls, [0, 1, 2])
        calls.clear()
        with patch.object(
            discord_rpc.PipeTransport,
            "connect",
            classmethod(lambda cls, index: (_ for _ in ()).throw(OSError("no"))),
        ):
            with self.assertRaises(DiscordRPCConnectionError) as ctx:
                discord_rpc.default_transport_factory()
            self.assertIn("not running", str(ctx.exception))


class DiscordRPCClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.peer = FakeDiscord()
        self.events: list[dict] = []
        self.client = rpc_client(self.peer, on_event=self.events.append)

    def tearDown(self) -> None:
        self.client.close()
        self.peer.close()

    def test_connect_requires_client_id(self) -> None:
        client = DiscordRPCClient("")
        with self.assertRaises(DiscordRPCConnectionError):
            client.connect(timeout=0.5)

    def test_handshake_command_and_errors(self) -> None:
        self.peer.responses.update(
            {
                "GET_VOICE_SETTINGS": {"mute": True, "deaf": False},
                "GET_GUILDS": [{"id": "1", "name": "Alpha"}],
                "TOGGLE_VIDEO": ("ERROR", {"code": 4006, "message": "no permission"}),
            }
        )
        ready = self.client.connect(timeout=2.0)
        self.assertEqual(ready["config"]["cdn_host"], "cdn.discordapp.com")
        self.assertEqual(self.client.user["username"], "tester")
        self.assertTrue(self.client.connected)
        handshake = self.peer.received[0]
        self.assertEqual(handshake[0], OP_HANDSHAKE)
        self.assertEqual(handshake[1], {"v": 1, "client_id": FAKE_CLIENT_ID})
        self.assertEqual(self.client.get_voice_settings(), {"mute": True, "deaf": False})
        self.assertEqual(self.client.get_guilds(), [{"id": "1", "name": "Alpha"}])
        with self.assertRaises(DiscordRPCError) as ctx:
            self.client.toggle_video()
        self.assertEqual(ctx.exception.code, 4006)
        self.assertEqual(ctx.exception.name, "INVALID_PERMISSIONS")
        with self.assertRaises(ValueError):
            self.client.command("")
        self.assertIsNone(self.peer.failed)

    def test_command_helpers_use_documented_args(self) -> None:
        self.peer.responses.update(
            {
                "GET_CHANNELS": {"channels": []},
                "GET_CHANNEL": {"id": "9", "name": "general"},
                "GET_SELECTED_VOICE_CHANNEL": None,
                "SELECT_VOICE_CHANNEL": {"id": "77", "name": "Lobby"},
                "SET_VOICE_SETTINGS": {"output": {"volume": 80.0}},
                "PUSH_TO_TALK": {},
                "TOGGLE_SCREENSHARE": {},
                "GET_SOUNDBOARD_SOUNDS": [{"sound_id": "5", "name": "bruh"}],
                "PLAY_SOUNDBOARD_SOUND": {},
            }
        )
        self.client.connect(timeout=2.0)
        self.client.get_channels("10")
        self.client.get_channel("9")
        self.assertIsNone(self.client.get_selected_voice_channel())
        self.client.select_voice_channel("77", force=True, navigate=True, timeout=12)
        self.client.set_voice_settings({"output": {"volume": 80.0}})
        self.client.push_to_talk(True)
        self.client.toggle_screenshare()
        self.client.get_soundboard_sounds()
        self.client.play_soundboard_sound("5", "10")
        self.client.play_soundboard_sound("5")
        self.assertEqual(self.peer.commands("GET_CHANNELS")[0]["args"], {"guild_id": "10"})
        self.assertEqual(self.peer.commands("GET_CHANNEL")[0]["args"], {"channel_id": "9"})
        self.assertEqual(
            self.peer.commands("SELECT_VOICE_CHANNEL")[0]["args"],
            {"channel_id": "77", "timeout": 12, "force": True, "navigate": True},
        )
        self.assertEqual(
            self.peer.commands("SET_VOICE_SETTINGS")[0]["args"],
            {"output": {"volume": 80.0}},
        )
        self.assertEqual(self.peer.commands("PUSH_TO_TALK")[0]["args"], {"active": True})
        sounds = self.peer.commands("PLAY_SOUNDBOARD_SOUND")
        self.assertEqual(sounds[0]["args"], {"sound_id": "5", "guild_id": "10"})
        self.assertEqual(sounds[1]["args"], {"sound_id": "5"})

    def test_authorize_authenticate_subscribe(self) -> None:
        self.peer.responses.update(
            {
                "AUTHORIZE": {"code": "one-time-code"},
                "AUTHENTICATE": {"user": {"id": "1"}},
                "SUBSCRIBE": {},
                "UNSUBSCRIBE": {},
            }
        )
        self.client.connect(timeout=2.0)
        code = self.client.authorize(
            scopes=["rpc", "rpc.voice.write"],
            code_challenge="challenge",
            state="st",
        )
        self.assertEqual(code, "one-time-code")
        args = self.peer.commands("AUTHORIZE")[0]["args"]
        self.assertEqual(
            args,
            {
                "client_id": FAKE_CLIENT_ID,
                "scopes": ["rpc", "rpc.voice.write"],
                "response_type": "code",
                "code_challenge": "challenge",
                "code_challenge_method": "S256",
                "state": "st",
                "prompt": "consent",
            },
        )
        self.assertEqual(self.client.authenticate("tok"), {"user": {"id": "1"}})
        self.assertEqual(self.peer.commands("AUTHENTICATE")[0]["args"], {"access_token": "tok"})
        self.client.subscribe("VOICE_CHANNEL_SELECT")
        self.assertEqual(self.peer.commands("SUBSCRIBE")[0]["evt"], "VOICE_CHANNEL_SELECT")
        self.client.unsubscribe("VOICE_CHANNEL_SELECT")
        self.assertEqual(self.peer.commands("UNSUBSCRIBE")[0]["evt"], "VOICE_CHANNEL_SELECT")
        self.peer.responses["AUTHORIZE"] = {}
        with self.assertRaises(DiscordRPCError):
            self.client.authorize(scopes=["rpc"])

    def test_ping_pong_and_dispatch_events(self) -> None:
        self.peer.responses["SLOW"] = lambda payload: (
            self.peer.send_frame(OP_PING, {"n": 1}),
            self.peer.send_frame(
                OP_FRAME,
                {"cmd": "DISPATCH", "evt": "VOICE_SETTINGS_UPDATE", "data": {"mute": True}},
            ),
            {"ok": True},
        )[2]
        self.client.connect(timeout=2.0)
        self.assertEqual(self.client.command("SLOW"), {"ok": True})
        self.assertTrue(
            wait_for(
                lambda: any(
                    p == {"n": 1} for op, p in list(self.peer.received) if op == OP_PONG
                )
            ),
            "client did not answer PING with PONG",
        )
        self.assertTrue(any(e.get("evt") == "VOICE_SETTINGS_UPDATE" for e in self.events))

    def test_connect_error_event_and_close_frame(self) -> None:
        peer = FakeDiscord()
        peer.responses["__handshake__"] = None

        def handler(p: FakeDiscord, opcode: int, payload) -> None:
            if opcode == OP_HANDSHAKE:
                p.send_frame(
                    OP_FRAME,
                    {"cmd": "DISPATCH", "evt": "ERROR", "data": {"code": 4007, "message": "bad id"}},
                )

        peer._handler = handler
        client = rpc_client(peer)
        with self.assertRaises(DiscordRPCError) as ctx:
            client.connect(timeout=1.0)
        self.assertEqual(ctx.exception.code, 4007)
        self.assertFalse(client.connected)
        peer.close()

        peer2 = FakeDiscord()

        def handler2(p: FakeDiscord, opcode: int, payload) -> None:
            if opcode == OP_HANDSHAKE:
                p.send_frame(OP_CLOSE, {"code": 4000, "message": "Invalid Client ID"})

        peer2._handler = handler2
        client2 = rpc_client(peer2)
        with self.assertRaises(DiscordRPCError):
            client2.connect(timeout=1.0)
        peer2.close()

        peer3 = FakeDiscord()
        peer3._handler = lambda p, op, payload: p.send_frame(OP_FRAME, {"cmd": "DISPATCH", "evt": "WHATEVER"}) if op == OP_HANDSHAKE else None
        # no READY ever arrives -> handshake timeout
        client3 = rpc_client(peer3)
        with self.assertRaises(DiscordRPCConnectionError):
            client3.connect(timeout=0.15)
        self.assertFalse(client3.connected)
        peer3.close()

    def test_command_timeout_and_disconnect(self) -> None:
        self.peer.responses["HANG"] = lambda payload: (time.sleep(0.6), {})[1]
        self.client.connect(timeout=2.0)
        with self.assertRaises(DiscordRPCConnectionError):
            self.client.command("HANG", timeout=0.15)
        self.peer.server.close()
        self.peer.conn.close()
        with self.assertRaises(DiscordRPCConnectionError):
            self.client.command("GET_GUILDS", timeout=1.0)

    def test_poll_frame_timeout_returns_none(self) -> None:
        self.client.connect(timeout=2.0)
        self.assertIsNone(self.client.poll_frame(0.03))

    def test_fragmented_partial_frames_are_preserved(self) -> None:
        self.client.connect(timeout=2.0)
        frame1 = encode_frame(OP_FRAME, {"cmd": "DISPATCH", "evt": "VOICE_CHANNEL_SELECT", "data": {"id": "111"}})
        frame2 = encode_frame(OP_FRAME, {"cmd": "DISPATCH", "evt": "VOICE_SETTINGS_UPDATE", "data": {"mute": True}})
        # Split the header itself, pause, then trickle the body over many reads.
        for index in range(len(frame1)):
            self.peer.send_raw(frame1[index:index + 1])
            if index < 4:
                time.sleep(0.005)
            time.sleep(0.002)
        # Feed the next frame in bigger odd-sized chunks so two frames sit in
        # the buffer at the same time.
        combined = frame2 + encode_frame(OP_PONG, {"k": 1})
        for index in range(0, len(combined), 7):
            self.peer.send_raw(combined[index:index + 7])
        frames: list[tuple[int, object]] = []
        deadline = time.monotonic() + 4.0
        while len(frames) < 3 and time.monotonic() < deadline:
            frame = self.client.poll_frame(0.05)
            if frame is not None:
                frames.append(frame)
            else:
                # Must not have dropped the partial buffer on a timeout.
                self.assertIsNone(self.peer.failed)
        self.assertEqual(len(frames), 3, "fragmented frames were dropped across poll timeouts")
        self.assertEqual(frames[0][1]["evt"], "VOICE_CHANNEL_SELECT")
        self.assertEqual(frames[1][1]["evt"], "VOICE_SETTINGS_UPDATE")
        self.assertEqual(frames[2][0], OP_PONG)
        self.assertEqual(len(self.client._rx), 0)

    def test_partial_buffer_survives_many_zero_timeout_polls(self) -> None:
        self.client.connect(timeout=2.0)
        raw = encode_frame(OP_FRAME, {"evt": "DISPATCH", "data": {"x": "y" * 200}})
        self.peer.send_raw(raw[:5])
        self.assertFalse(wait_for(lambda: len(self.client._rx) >= 5, timeout=1.0))
        # bytes are sitting in the OS buffer; drain into self._rx
        self.assertIsNone(self.client.poll_frame(0.05))
        self.assertEqual(len(self.client._rx), 5)
        for _ in range(20):
            self.assertIsNone(self.client.poll_frame(0.0))
            self.assertEqual(len(self.client._rx), 5)
        self.peer.send_raw(raw[5:12])
        self.assertIsNone(self.client.poll_frame(0.05))
        self.assertEqual(len(self.client._rx), 12)
        self.peer.send_raw(raw[12:])
        frame = None
        deadline = time.monotonic() + 2.0
        while frame is None and time.monotonic() < deadline:
            frame = self.client.poll_frame(0.05)
        self.assertIsNotNone(frame)
        self.assertEqual(frame[1]["data"]["x"], "y" * 200)

    def test_oversized_and_invalid_frames_raise(self) -> None:
        self.client.connect(timeout=2.0)
        self.peer.send_raw(HEADER.pack(OP_FRAME, MAX_FRAME_BYTES + 1))
        with self.assertRaises(DiscordRPCConnectionError):
            self.client.poll_frame(0.5)
        self.client.close()

        peer = FakeDiscord()
        client = rpc_client(peer)
        client.connect(timeout=2.0)
        body = b"{not json!"
        peer.send_raw(HEADER.pack(OP_FRAME, len(body)) + body)
        with self.assertRaises(DiscordRPCConnectionError):
            client.poll_frame(0.5)
        client.close()
        peer.close()

    def test_poll_frame_disconnect_raises(self) -> None:
        self.client.connect(timeout=2.0)
        self.peer.server.close()
        with self.assertRaises(DiscordRPCConnectionError):
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                self.client.poll_frame(0.05)


# ---------------------------------------------------------------------------
# OAuth helpers in discord_integration
# ---------------------------------------------------------------------------


class HTTPResult:
    def __init__(self, status: int = 200, payload=None, raw: bytes | None = None, headers=None) -> None:
        self.status = status
        self._raw = raw if raw is not None else json.dumps(payload if payload is not None else {}).encode("utf-8")
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "HTTPResult":
        return self

    def __exit__(self, *exc) -> bool:
        return False


class APIError:
    def __init__(self, status: int, payload=None) -> None:
        self.status = status
        self.payload = payload


def http_error(request: urllib.request.Request, status: int, payload) -> urllib.error.HTTPError:
    body = json.dumps(payload if payload is not None else {}).encode("utf-8")
    return urllib.error.HTTPError(request.full_url, status, "error", {}, io.BytesIO(body))


class FakeOpen:
    """Scripted replacement for a module-level ``_open(request, timeout)``."""

    def __init__(self, responses) -> None:
        self.responses = list(responses) if isinstance(responses, (list, tuple)) else [responses]
        self.requests: list[urllib.request.Request] = []
        self.timeouts: list[float] = []

    def __call__(self, request: urllib.request.Request, timeout: float):
        self.requests.append(request)
        self.timeouts.append(timeout)
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        spec = item(self.requests[-1]) if callable(item) else item
        if isinstance(spec, APIError):
            raise http_error(request, spec.status, spec.payload)
        if isinstance(spec, BaseException):
            raise spec
        return spec

    def fields(self, index: int = -1) -> dict[str, str]:
        data = self.requests[index].data or b""
        return dict(urllib.parse.parse_qsl(data.decode("utf-8")))


class OAuthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_pkce_pair_matches_s256(self) -> None:
        verifier, challenge = discord_integration.create_pkce_pair()
        self.assertGreaterEqual(len(verifier), 43)
        self.assertLessEqual(len(verifier), 128)
        expected = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        self.assertEqual(challenge, expected)
        self.assertNotIn("=", challenge)
        self.assertNotEqual(discord_integration.create_pkce_pair()[0], verifier)

    def test_client_id_error(self) -> None:
        self.assertIsNotNone(discord_integration.client_id_error(""))
        self.assertIsNotNone(discord_integration.client_id_error("   "))
        self.assertIsNotNone(discord_integration.client_id_error("abc"))
        self.assertIsNotNone(discord_integration.client_id_error("12345"))
        self.assertIsNone(discord_integration.client_id_error("123456789012345678"))
        self.assertIsNone(discord_integration.client_id_error(" 123456789012345678 "))

    def test_load_discord_config_defaults_and_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                discord_integration.load_discord_config(tmp),
                {
                    "enabled": True,
                    "rpc_enabled": False,
                    "client_id": "",
                    "bot_enabled": False,
                    "default_guild": "",
                },
            )
            write_json(
                Path(tmp) / "integrations.json",
                {
                    "discord_enabled": "false",
                    "discord_rpc_enabled": "1",
                    "discord_client_id": " 123 456 ",
                    "discord_bot_enabled": True,
                    "discord_default_guild": " Alpha ",
                },
            )
            cfg = discord_integration.load_discord_config(tmp)
            self.assertFalse(cfg["enabled"])
            self.assertTrue(cfg["rpc_enabled"])
            self.assertEqual(cfg["client_id"], "123456")
            self.assertTrue(cfg["bot_enabled"])
            self.assertEqual(cfg["default_guild"], "Alpha")

    def _token_response(self, **overrides) -> dict:
        payload = {
            "access_token": "NEW-ACCESS-TOKEN-0123456789",
            "token_type": "Bearer",
            "expires_in": 604800,
            "refresh_token": "NEW-REFRESH-TOKEN-0123456789",
            "scope": "rpc rpc.voice.read",
        }
        payload.update(overrides)
        return payload

    def test_exchange_code_posts_form_and_tracks_expiry(self) -> None:
        fake = FakeOpen(
            [lambda req: HTTPResult(200, self._token_response())]
        )
        with patch.object(discord_integration, "_open", fake):
            tokens = discord_integration.exchange_code(
                FAKE_CLIENT_ID,
                "auth-code",
                "verifier-123",
                "http://127.0.0.1/",
                now=1000.0,
            )
        self.assertEqual(tokens["access_token"], "NEW-ACCESS-TOKEN-0123456789")
        self.assertEqual(tokens["obtained_at"], 1000.0)
        self.assertEqual(tokens["expires_at"], 1000.0 + 604800)
        request = fake.requests[0]
        self.assertEqual(request.full_url, discord_integration.TOKEN_URL)
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(fake.fields()["grant_type"], "authorization_code")
        self.assertEqual(fake.fields()["code"], "auth-code")
        self.assertEqual(fake.fields()["code_verifier"], "verifier-123")
        self.assertEqual(fake.fields()["client_id"], FAKE_CLIENT_ID)
        self.assertEqual(fake.fields()["redirect_uri"], "http://127.0.0.1/")
        self.assertNotIn("client_secret", fake.fields())

        # Without a redirect URI the field is omitted (public PKCE client).
        fake2 = FakeOpen([HTTPResult(200, self._token_response())])
        with patch.object(discord_integration, "_open", fake2):
            discord_integration.exchange_code(FAKE_CLIENT_ID, "c", "v")
        self.assertNotIn("redirect_uri", fake2.fields())

    def test_exchange_code_errors(self) -> None:
        fake = FakeOpen(
            [lambda req: APIError(400, {"error": "invalid_grant", "error_description": "bad code"})]
        )
        with patch.object(discord_integration, "_open", fake):
            with self.assertRaises(discord_integration.OAuthFlowError) as ctx:
                discord_integration.exchange_code(FAKE_CLIENT_ID, "c", "v")
            self.assertIn("invalid_grant", str(ctx.exception))
            self.assertIn("bad code", str(ctx.exception))

        # Redirect mismatches point at the Developer Portal setup instead of raw text.
        fake = FakeOpen(
            [
                APIError(
                    400,
                    {"error": "invalid_request", "error_description": "Invalid redirect_uri"},
                )
            ]
        )
        with patch.object(discord_integration, "_open", fake):
            with self.assertRaises(discord_integration.OAuthFlowError) as ctx:
                discord_integration.exchange_code(
                    FAKE_CLIENT_ID, "c", "v", discord_integration.RPC_REDIRECT_URI
                )
            message = str(ctx.exception)
            self.assertIn("redirect URI", message)
            self.assertIn("first", message)
            self.assertIn("http://127.0.0.1", message)
            self.assertIn("OAuth2", message)

        fake = FakeOpen([HTTPResult(200, {"token_type": "Bearer"})])
        with patch.object(discord_integration, "_open", fake):
            with self.assertRaises(discord_integration.OAuthFlowError) as ctx:
                discord_integration.exchange_code(FAKE_CLIENT_ID, "c", "v")
            self.assertIn("HTTP 200", str(ctx.exception))

        # Network failures become token-free OAuth errors.
        with patch.object(discord_integration, "_open", FakeOpen([urllib.error.URLError("offline")])):
            with self.assertRaises(discord_integration.DiscordError):
                discord_integration.exchange_code(FAKE_CLIENT_ID, "c", "v")
        with patch.object(discord_integration, "_open", FakeOpen([TimeoutError()])):
            with self.assertRaises(discord_integration.DiscordError):
                discord_integration.exchange_code(FAKE_CLIENT_ID, "c", "v")

    def test_refresh_access_token(self) -> None:
        fake = FakeOpen([HTTPResult(200, self._token_response())])
        with patch.object(discord_integration, "_open", fake):
            tokens = discord_integration.refresh_access_token(FAKE_CLIENT_ID, "R-OLD", now=50.0)
        self.assertEqual(tokens["access_token"], "NEW-ACCESS-TOKEN-0123456789")
        self.assertEqual(tokens["expires_at"], 50.0 + 604800)
        fields = fake.fields()
        self.assertEqual(fields["grant_type"], "refresh_token")
        self.assertEqual(fields["refresh_token"], "R-OLD")
        self.assertEqual(fields["client_id"], FAKE_CLIENT_ID)
        self.assertNotIn("client_secret", fields)

        fake = FakeOpen([APIError(400, {"error": "invalid_grant"})])
        with patch.object(discord_integration, "_open", fake):
            with self.assertRaises(discord_integration.OAuthFlowError) as ctx:
                discord_integration.refresh_access_token(FAKE_CLIENT_ID, "R-OLD")
            self.assertIn("Reconnect Discord", str(ctx.exception))
            self.assertNotIn("R-OLD", str(ctx.exception))

    def test_ensure_access_token_paths(self) -> None:
        write_json(self.home / "integrations.json", {"discord_client_id": FAKE_CLIENT_ID})
        # Fresh cached token: no HTTP request.
        store_tokens(self.home, access="CACHED", refresh="R", expires_at=time.time() + 3600)
        with patch.object(discord_integration, "_open", FakeOpen([AssertionError("must not call")])):
            self.assertEqual(discord_integration.ensure_access_token(self.home), "CACHED")
        # force_refresh refreshes and persists both tokens.
        store_tokens(self.home, access="CACHED", refresh="R-OLD", expires_at=time.time() + 3600)
        fake = FakeOpen([HTTPResult(200, self._token_response())])
        with patch.object(discord_integration, "_open", fake):
            self.assertEqual(
                discord_integration.ensure_access_token(self.home, force_refresh=True),
                "NEW-ACCESS-TOKEN-0123456789",
            )
        saved = discord_integration.read_tokens(self.home)
        self.assertEqual(saved["access_token"], "NEW-ACCESS-TOKEN-0123456789")
        self.assertEqual(saved["refresh_token"], "NEW-REFRESH-TOKEN-0123456789")
        self.assertGreater(saved["expires_at"], time.time())
        # Near expiry refreshes; keeps the old refresh token if none returned.
        store_tokens(self.home, access="OLD", refresh="KEEP-ME", expires_at=time.time() - 10)
        fake = FakeOpen([HTTPResult(200, self._token_response(refresh_token=""))])
        write_json(self.home / "integrations.json", {"discord_client_id": FAKE_CLIENT_ID})
        with patch.object(discord_integration, "_open", fake):
            self.assertEqual(
                discord_integration.ensure_access_token(self.home),
                "NEW-ACCESS-TOKEN-0123456789",
            )
        self.assertEqual(discord_integration.read_tokens(self.home)["refresh_token"], "KEEP-ME")
        # No refresh token -> expired message.
        store_tokens(self.home, access="OLD", refresh="", expires_at=time.time() - 10)
        with self.assertRaises(discord_integration.OAuthFlowError) as ctx:
            discord_integration.ensure_access_token(self.home)
        self.assertIn("expired", str(ctx.exception))
        # Missing client id -> settings hint.
        store_tokens(self.home, access="OLD", refresh="R", expires_at=time.time() - 10)
        write_json(self.home / "integrations.json", {"discord_client_id": ""})
        with self.assertRaises(discord_integration.OAuthFlowError) as ctx:
            discord_integration.ensure_access_token(self.home)
        self.assertIn("Client ID", str(ctx.exception))

    def test_token_storage_and_redaction(self) -> None:
        self.assertFalse(discord_integration.has_tokens(self.home))
        self.assertFalse(discord_integration.has_bot_token(self.home))
        discord_integration.write_tokens(self.home, {"access_token": "ACC-123456", "refresh_token": "REF-654321"})
        self.assertTrue(discord_integration.has_tokens(self.home))
        self.assertEqual(discord_integration.read_tokens(self.home)["access_token"], "ACC-123456")
        self.assertFalse((self.home / (discord_integration.TOKEN_FILE + ".tmp")).exists())
        store_bot_token(self.home, "BOT-SECRET-TOKEN-1234567890")
        self.assertTrue(discord_integration.has_bot_token(self.home))
        text = "oops ACC-123456 and REF-654321 plus BOT-SECRET-TOKEN-1234567890"
        redacted = discord_integration.redact_secrets(text, self.home)
        self.assertNotIn("ACC-123456", redacted)
        self.assertNotIn("REF-654321", redacted)
        self.assertNotIn("BOT-SECRET-TOKEN-1234567890", redacted)
        self.assertEqual(redacted.count("[redacted]"), 3)
        self.assertEqual(discord_integration.redact_secrets("clean", self.home), "clean")
        discord_integration.clear_tokens(self.home)
        discord_integration.clear_tokens(self.home)  # idempotent
        self.assertFalse(discord_integration.has_tokens(self.home))

    def test_hotkey_for_action_env_overrides(self) -> None:
        with patch.dict(
            os.environ,
            {
                discord_integration.ENV_MUTE_HOTKEY: "ctrl+alt+m",
                discord_integration.ENV_DEAFEN_HOTKEY: "Alt+Shift+D",
            },
            clear=False,
        ):
            self.assertEqual(discord_integration.hotkey_for_action("mute"), "ctrl+alt+m")
            self.assertEqual(discord_integration.hotkey_for_action("unmute"), "ctrl+alt+m")
            self.assertEqual(discord_integration.hotkey_for_action("deafen"), "Alt+Shift+D")
            self.assertEqual(discord_integration.hotkey_for_action("undeafen"), "Alt+Shift+D")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(discord_integration.ENV_MUTE_HOTKEY, None)
            os.environ.pop(discord_integration.ENV_DEAFEN_HOTKEY, None)
            self.assertEqual(discord_integration.hotkey_for_action("mute"), "ctrl+shift+m")
            self.assertEqual(discord_integration.hotkey_for_action("deafen"), "ctrl+shift+d")


# ---------------------------------------------------------------------------
# bot REST client
# ---------------------------------------------------------------------------


class FakeDiscordAPI:
    """Scripted replacement for ``discord_bot._open`` routed by (method, path)."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], object] = {}
        self.requests: list[dict] = []
        self.default = APIError(404, {"message": "Unknown route"})

    def route(self, method: str, path: str, response) -> "FakeDiscordAPI":
        self.routes[(method, path)] = response
        return self

    def __call__(self, request: urllib.request.Request, timeout: float):
        parsed = urllib.parse.urlsplit(request.full_url)
        raw_path = parsed.path
        if raw_path.startswith("/api/v10"):
            raw_path = raw_path[len("/api/v10"):] or "/"
        entry = {
            "method": request.get_method(),
            "path": raw_path,
            "raw_path": parsed.path,
            "query": urllib.parse.parse_qs(parsed.query),
            "body": json.loads(request.data.decode("utf-8")) if request.data else None,
            "headers": {k.lower(): v for k, v in request.header_items()},
            "url": request.full_url,
        }
        self.requests.append(entry)
        spec = self.routes.get((entry["method"], entry["path"]), self.default)
        if callable(spec):
            spec = spec(entry)
        if isinstance(spec, APIError):
            raise http_error(request, spec.status, spec.payload)
        if isinstance(spec, BaseException):
            raise spec
        if isinstance(spec, (dict, list)):
            return HTTPResult(200, spec)
        return spec

    def calls(self, method: str, path: str) -> list[dict]:
        return [r for r in self.requests if r["method"] == method and r["path"] == path]


GUILDS = [
    {"id": "100000000000000001", "name": "Beta Server"},
    {"id": "100000000000000002", "name": "Alpha Server"},
]
CHANNELS = [
    {"id": "200000000000000010", "name": "general", "type": 0, "position": 1},
    {"id": "200000000000000011", "name": "voice-chat", "type": 2, "position": 0},
    {"id": "200000000000000012", "name": "announcements", "type": 5, "position": 2},
]


class BotHelperTests(unittest.TestCase):
    def test_token_validation_and_helpers(self) -> None:
        self.assertEqual(discord_bot.bot_token_error(""), "Paste your Discord bot token.")
        self.assertIn("spaces", discord_bot.bot_token_error("abc def ghijklmnopqrstuvwxyz"))
        self.assertIn("spaces", discord_bot.bot_token_error("line1\nline2-abcdefghijklmnop"))
        self.assertIn("too short", discord_bot.bot_token_error("short"))
        self.assertIn("too long", discord_bot.bot_token_error("x" * 201))
        self.assertIsNone(discord_bot.bot_token_error(FAKE_BOT_TOKEN))
        self.assertIsNone(discord_bot.bot_token_error(f"  {FAKE_BOT_TOKEN}  "))
        self.assertTrue(discord_bot.is_valid_bot_token(FAKE_BOT_TOKEN))
        self.assertFalse(discord_bot.is_valid_bot_token("bad"))
        self.assertEqual(discord_bot.clean_bot_token("  abc "), "abc")
        self.assertEqual(
            discord_bot.redact_token(f"oops {FAKE_BOT_TOKEN} here", FAKE_BOT_TOKEN),
            "oops [redacted] here",
        )
        self.assertEqual(discord_bot.redact_token("clean", ""), "clean")

        self.assertEqual(discord_bot.channel_key("#General"), "general")
        self.assertEqual(discord_bot.channel_key("Voice Chat!"), "voicechat")
        self.assertEqual(discord_bot.channel_key("voice-chat"), discord_bot.channel_key("Voice Chat"))
        self.assertEqual(discord_bot.channel_key("<#123456789012345678>"), "123456789012345678")
        self.assertTrue(discord_bot.is_snowflake("123456789012345678"))
        self.assertFalse(discord_bot.is_snowflake("12345"))
        self.assertFalse(discord_bot.is_snowflake("abcdefghijklmnop"))
        self.assertFalse(discord_bot.is_snowflake(""))

    def test_bot_invite_url_permissions(self) -> None:
        self.assertEqual(discord_bot.BOT_PERMISSIONS, 76817)
        url = discord_bot.bot_invite_url(FAKE_CLIENT_ID)
        parsed = urllib.parse.urlsplit(url)
        self.assertEqual(parsed.netloc, "discord.com")
        self.assertEqual(parsed.path, "/oauth2/authorize")
        query = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(query["client_id"], [FAKE_CLIENT_ID])
        self.assertEqual(query["scope"], ["bot applications.commands"])
        self.assertEqual(query["permissions"], ["76817"])
        self.assertEqual(discord_bot.bot_invite_url("not-an-id"), "")
        self.assertEqual(discord_bot.bot_invite_url(""), "")
        self.assertIn("permissions=8", discord_bot.bot_invite_url(FAKE_CLIENT_ID, permissions=8))

    def test_local_token_and_config_storage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            self.assertEqual(
                discord_bot.load_bot_config(home),
                {"enabled": True, "bot_enabled": False, "default_guild": ""},
            )
            self.assertEqual(discord_bot.read_bot_token(home), "")
            self.assertFalse(discord_bot.has_bot_token(home))
            store_bot_token(home, FAKE_BOT_TOKEN)
            self.assertEqual(discord_bot.read_bot_token(home), FAKE_BOT_TOKEN)
            self.assertTrue(discord_bot.has_bot_token(home))
            self.assertEqual(discord_bot.bot_token_path(home), home / "discord_bot_token.json")
            write_json(home / "discord_bot_token.json", {"token": "short"})
            self.assertFalse(discord_bot.has_bot_token(home))
            write_json(
                home / "integrations.json",
                {
                    "discord_enabled": True,
                    "discord_bot_enabled": "true",
                    "discord_default_guild": " Alpha ",
                },
            )
            self.assertEqual(
                discord_bot.load_bot_config(home),
                {"enabled": True, "bot_enabled": True, "default_guild": "Alpha"},
            )


class BotClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = make_home(
            self.tmp.name,
            discord_rpc_enabled=False,
            discord_bot_enabled=True,
            discord_client_id=FAKE_CLIENT_ID,
        )
        store_bot_token(self.home)
        self.api = FakeDiscordAPI()
        self._patch = patch.object(discord_bot, "_open", self.api)
        self._patch.start()
        self.client = discord_bot.DiscordBotClient(home=self.home)

    def tearDown(self) -> None:
        self._patch.stop()
        self.tmp.cleanup()

    def test_requires_enabled_flags_and_token(self) -> None:
        write_json(self.home / "integrations.json", {"discord_enabled": False, "discord_bot_enabled": True})
        with self.assertRaises(discord_bot.DiscordBotError) as ctx:
            self.client.list_guilds()
        self.assertIn("turned off", str(ctx.exception))
        write_json(self.home / "integrations.json", {"discord_enabled": True, "discord_bot_enabled": False})
        with self.assertRaises(discord_bot.DiscordBotError) as ctx:
            self.client.list_guilds()
        self.assertIn("Discord bot commands are turned off", str(ctx.exception))
        write_json(self.home / "integrations.json", {"discord_enabled": True, "discord_bot_enabled": True})
        (self.home / "discord_bot_token.json").unlink()
        with self.assertRaises(discord_bot.DiscordBotError) as ctx:
            self.client.list_guilds()
        self.assertIn("Paste your bot token", str(ctx.exception))
        store_bot_token(self.home)
        self.assertEqual(self.api.requests, [])

    def test_headers_and_bot_user_caching(self) -> None:
        self.api.route(
            "GET", "/users/@me",
            {"id": "999999999999999999", "username": "JarvisPilot", "bot": True},
        )
        user = self.client.bot_user()
        self.assertEqual(user["username"], "JarvisPilot")
        self.assertEqual(self.client.bot_user_id(), "999999999999999999")
        self.client.bot_user()
        self.assertEqual(len(self.api.calls("GET", "/users/@me")), 1)
        self.client.bot_user(refresh=True)
        self.assertEqual(len(self.api.calls("GET", "/users/@me")), 2)
        headers = self.api.requests[0]["headers"]
        self.assertEqual(headers["authorization"], f"Bot {FAKE_BOT_TOKEN}")
        self.assertEqual(headers["accept"], "application/json")
        self.assertIn("jarvis", headers["user-agent"].lower())

    def test_api_error_mapping_and_redaction(self) -> None:
        leaky = f"bad request for {FAKE_BOT_TOKEN} oops"
        cases = [
            (401, {"message": "401: Unauthorized"}, "rejected the bot token"),
            (403, {"message": "Missing Access"}, "doesn't have permission"),
            (404, {"message": "Unknown Channel"}, "couldn't find that channel"),
            (429, {"message": "rate limited", "retry_after": 12.4}, "Try again in 12 second(s)"),
            (429, {"message": "rate limited"}, "Try again in a moment"),
            (400, {"message": leaky}, "[redacted]"),
            (500, {"message": f"server exploded {FAKE_BOT_TOKEN}"}, "HTTP 500"),
        ]
        for status, payload, expected in cases:
            self.api.route("GET", "/users/@me/guilds", APIError(status, payload))
            with self.assertRaises(discord_bot.DiscordBotError) as ctx:
                self.client.list_guilds()
            message = str(ctx.exception)
            self.assertIn(expected, message, f"status {status}: {message}")
            self.assertNotIn(FAKE_BOT_TOKEN, message)

    def test_network_errors_are_friendly_and_token_free(self) -> None:
        for exc, expected in (
            (urllib.error.URLError("offline"), "Could not reach Discord"),
            (TimeoutError(), "did not respond in time"),
            (OSError("socket closed"), "Could not reach Discord"),
        ):
            self.api.route("GET", "/users/@me/guilds", exc)
            with self.assertRaises(discord_bot.DiscordBotError) as ctx:
                self.client.list_guilds()
            self.assertIn(expected, str(ctx.exception))
            self.assertNotIn(FAKE_BOT_TOKEN, str(ctx.exception))

    def test_list_guilds_and_channels(self) -> None:
        self.api.route("GET", "/users/@me/guilds", GUILDS + [{"name": "no id"}])
        guilds = self.client.list_guilds()
        self.assertEqual([g["name"] for g in guilds], ["Alpha Server", "Beta Server"])
        self.assertEqual(guilds[0]["id"], "100000000000000002")
        self.api.route("GET", "/guilds/100000000000000002/channels", CHANNELS)
        channels = self.client.list_channels("100000000000000002")
        self.assertEqual([c["name"] for c in channels], ["voice-chat", "general", "announcements"])
        self.assertEqual(channels[0]["type"], 2)

    def test_resolve_guild_variants(self) -> None:
        self.api.route("GET", "/users/@me/guilds", [])
        self.assertIsNone(self.client.resolve_guild(""))
        with self.assertRaises(discord_bot.DiscordBotError) as ctx:
            self.client.resolve_guild("Alpha")
        self.assertIn("isn't in any servers yet", str(ctx.exception))

        self.api.route("GET", "/users/@me/guilds", [GUILDS[1]])
        self.assertEqual(self.client.resolve_guild("")["name"], "Alpha Server")

        self.api.route("GET", "/users/@me/guilds", GUILDS)
        with self.assertRaises(discord_bot.DiscordBotError) as ctx:
            self.client.resolve_guild("")
        self.assertIn("Alpha Server, Beta Server", str(ctx.exception))
        self.assertEqual(self.client.resolve_guild("alpha server")["id"], "100000000000000002")
        self.assertEqual(self.client.resolve_guild("Alpha-Server")["id"], "100000000000000002")
        self.assertEqual(self.client.resolve_guild("Beta Server")["id"], "100000000000000001")
        self.assertEqual(self.client.resolve_guild("100000000000000001"), {"id": "100000000000000001", "name": "100000000000000001"})
        with self.assertRaises(discord_bot.DiscordBotError) as ctx:
            self.client.resolve_guild("Gamma")
        self.assertIn("Available servers: Alpha Server, Beta Server", str(ctx.exception))

        # Default guild is used when no guild argument is supplied.
        write_json(
            self.home / "integrations.json",
            {"discord_enabled": True, "discord_bot_enabled": True, "discord_default_guild": "alpha server"},
        )
        self.assertEqual(self.client.resolve_guild("")["id"], "100000000000000002")

        # Ambiguous name across two guilds with the same channel/guild name.
        self.api.route(
            "GET", "/users/@me/guilds",
            [{"id": "100000000000000001", "name": "Same"}, {"id": "100000000000000002", "name": "Same"}],
        )
        write_json(self.home / "integrations.json", {"discord_enabled": True, "discord_bot_enabled": True})
        with self.assertRaises(discord_bot.DiscordBotError) as ctx:
            self.client.resolve_guild("Same")
        self.assertIn("More than one Discord server", str(ctx.exception))

    def test_resolve_channel_variants(self) -> None:
        self.api.route("GET", "/users/@me/guilds", [GUILDS[1]])
        self.api.route("GET", "/guilds/100000000000000002/channels", CHANNELS)
        target = self.client.resolve_channel("general", types=discord_bot.TEXT_CHANNEL_TYPES)
        self.assertEqual(target["id"], "200000000000000010")
        self.assertEqual(target["guild_name"], "Alpha Server")
        # Loose matching: "Voice Chat" == "voice-chat"; mention + snowflake paths.
        target = self.client.resolve_channel("Voice Chat", types=discord_bot.VOICE_CHANNEL_TYPES)
        self.assertEqual(target["id"], "200000000000000011")
        self.api.route(
            "GET", "/channels/200000000000000010",
            {"id": "200000000000000010", "name": "general", "type": 0, "guild_id": "100000000000000002"},
        )
        by_mention = self.client.resolve_channel("<#200000000000000010>")
        self.assertEqual(by_mention["name"], "general")
        self.assertEqual(by_mention["guild_id"], "100000000000000002")
        # Snowflake lookup falls back to the raw ID when the channel GET fails.
        target = self.client.resolve_channel("300000000000000099")
        self.assertEqual(target, {"id": "300000000000000099", "name": "300000000000000099", "type": None, "guild_id": "", "guild_name": ""})
        with self.assertRaises(discord_bot.DiscordBotError) as ctx:
            self.client.resolve_channel("")
        self.assertIn("Tell me which Discord channel", str(ctx.exception))
        with self.assertRaises(discord_bot.DiscordBotError) as ctx:
            self.client.resolve_channel("secret", types=discord_bot.TEXT_CHANNEL_TYPES)
        self.assertIn("Available: general, announcements", str(ctx.exception))
        # Type filtering excludes voice channels for text lookups.
        with self.assertRaises(discord_bot.DiscordBotError):
            self.client.resolve_channel("voice-chat", types=discord_bot.TEXT_CHANNEL_TYPES)

        # Ambiguous channel across two guilds.
        self.api.route("GET", "/users/@me/guilds", GUILDS)
        self.api.route("GET", "/guilds/100000000000000001/channels", CHANNELS)
        with self.assertRaises(discord_bot.DiscordBotError) as ctx:
            self.client.resolve_channel("general", types=discord_bot.TEXT_CHANNEL_TYPES)
        self.assertIn("More than one Discord channel matches", str(ctx.exception))
        # Naming the guild narrows it down.
        target = self.client.resolve_channel("general", guild="Alpha Server", types=discord_bot.TEXT_CHANNEL_TYPES)
        self.assertEqual(target["guild_id"], "100000000000000002")

        # No guilds at all.
        self.api.route("GET", "/users/@me/guilds", [])
        with self.assertRaises(discord_bot.DiscordBotError) as ctx:
            self.client.resolve_channel("general")
        self.assertIn("isn't in any servers yet", str(ctx.exception))

    def test_send_message(self) -> None:
        self.api.route("GET", "/users/@me/guilds", [GUILDS[1]])
        self.api.route("GET", "/guilds/100000000000000002/channels", CHANNELS)
        self.api.route("POST", "/channels/200000000000000010/messages", {"id": "555"})
        result = self.client.send_message("general", "  Hello world  ")
        self.assertTrue(result["ok"])
        self.assertEqual(result["channel_id"], "200000000000000010")
        self.assertEqual(result["channel_name"], "general")
        self.assertEqual(result["message_id"], "555")
        self.assertEqual(result["message"], "Sent to #general on Discord: Hello world")
        call = self.api.calls("POST", "/channels/200000000000000010/messages")[0]
        self.assertEqual(
            call["body"],
            {
                "content": "Hello world",
                "allowed_mentions": {"parse": [], "replied_user": False},
            },
        )

        self.client.send_message("general", "reply", reply_to="123")
        call = self.api.calls("POST", "/channels/200000000000000010/messages")[1]
        self.assertEqual(call["body"]["message_reference"], {"message_id": "123"})
        self.assertEqual(
            call["body"]["allowed_mentions"], {"parse": [], "replied_user": False}
        )

        long_text = "x" * 150
        result = self.client.send_message("general", long_text)
        self.assertTrue(result["message"].endswith("x" * 117 + "..."))

        with self.assertRaises(discord_bot.DiscordBotError) as ctx:
            self.client.send_message("general", "   ")
        self.assertIn("Tell me what message", str(ctx.exception))
        with self.assertRaises(discord_bot.DiscordBotError) as ctx:
            self.client.send_message("general", "y" * 2001)
        self.assertIn("at most 2000 characters", str(ctx.exception))
        with self.assertRaises(discord_bot.DiscordBotError):
            self.client.send_message("voice-chat", "nope")

    def test_read_messages(self) -> None:
        self.api.route("GET", "/users/@me/guilds", [GUILDS[1]])
        self.api.route("GET", "/guilds/100000000000000002/channels", CHANNELS)
        payload = [
            {"id": "1", "content": "hello   there", "timestamp": "t1", "author": {"username": "alice", "global_name": "Alice"}},
            {"id": "2", "content": "", "timestamp": "t2", "author": {"username": "bob"}},
            {"id": "3", "content": "", "attachments": [{"id": "a"}], "timestamp": "t3", "author": {"username": "carol"}},
            {"id": "4", "content": "", "sticker_items": [{"id": "s"}], "timestamp": "t4", "author": {"username": "dave"}},
        ]
        self.api.route("GET", "/channels/200000000000000010/messages", payload)
        result = self.client.read_messages("general", limit=50)
        self.assertTrue(result["ok"])
        # Messages with no text, attachment or sticker are skipped.
        self.assertEqual([m["author"] for m in result["messages"]], ["Alice", "carol", "dave"])
        self.assertEqual(result["messages"][0]["content"], "hello there")
        self.assertEqual(result["messages"][1]["content"], "[attachment]")
        self.assertEqual(result["messages"][2]["content"], "[sticker]")
        self.assertEqual(
            result["message"],
            "Last 3 message(s) in #general on Discord: Alice: hello there; carol: [attachment]; dave: [sticker]",
        )
        call = self.api.calls("GET", "/channels/200000000000000010/messages")[0]
        self.assertEqual(call["query"]["limit"], ["20"])
        self.client.read_messages("general", limit=0)
        self.assertEqual(self.api.calls("GET", "/channels/200000000000000010/messages")[1]["query"]["limit"], ["1"])
        self.api.route("GET", "/channels/200000000000000010/messages", [])
        empty = self.client.read_messages("general")
        self.assertEqual(empty["message"], "No messages found in #general on Discord.")
        self.assertEqual(empty["messages"], [])

    def test_delete_last_message(self) -> None:
        self.api.route("GET", "/users/@me/guilds", [GUILDS[1]])
        self.api.route("GET", "/guilds/100000000000000002/channels", CHANNELS)
        self.api.route("GET", "/users/@me", {"id": "999999999999999999", "username": "JarvisPilot"})
        self.api.route(
            "GET", "/channels/200000000000000010/messages",
            [
                {"id": "10", "content": "from alice", "author": {"id": "111", "username": "alice"}},
                {"id": "11", "content": "from bot", "author": {"id": "999999999999999999", "username": "JarvisPilot"}},
            ],
        )
        self.api.route("DELETE", "/channels/200000000000000010/messages/11", HTTPResult(204, raw=b""))
        result = self.client.delete_last_message("general")
        self.assertTrue(result["ok"])
        self.assertEqual(result["message_id"], "11")
        self.assertEqual(result["message"], "Deleted my last message in #general on Discord.")
        self.assertEqual(self.api.calls("GET", "/channels/200000000000000010/messages")[0]["query"]["limit"], ["50"])
        self.assertEqual(len(self.api.calls("DELETE", "/channels/200000000000000010/messages/11")), 1)

        self.api.route("GET", "/channels/200000000000000010/messages", [{"id": "10", "content": "x", "author": {"id": "111"}}])
        with self.assertRaises(discord_bot.DiscordBotError) as ctx:
            self.client.delete_last_message("general")
        self.assertIn("couldn't find a recent message from me", str(ctx.exception))

    def test_create_invite(self) -> None:
        self.api.route("GET", "/users/@me/guilds", [GUILDS[1]])
        self.api.route("GET", "/guilds/100000000000000002/channels", CHANNELS)
        self.api.route("POST", "/channels/200000000000000010/invites", {"code": "abc123"})
        result = self.client.create_invite("general")
        self.assertEqual(result["url"], "https://discord.gg/abc123")
        self.assertEqual(result["code"], "abc123")
        self.assertEqual(
            self.api.calls("POST", "/channels/200000000000000010/invites")[0]["body"],
            {"max_age": 3600, "max_uses": 0, "temporary": False, "unique": True},
        )
        self.assertIn("https://discord.gg/abc123", result["message"])
        self.api.route("POST", "/channels/200000000000000010/invites", {})
        with self.assertRaises(discord_bot.DiscordBotError) as ctx:
            self.client.create_invite("general")
        self.assertIn("did not return an invite code", str(ctx.exception))

    def test_create_channel(self) -> None:
        self.api.route("GET", "/users/@me/guilds", [GUILDS[1]])
        self.api.route(
            "POST", "/guilds/100000000000000002/channels",
            {"id": "400000000000000001", "name": "new-channel", "type": 0},
        )
        result = self.client.create_channel("  New Channel! ")
        self.api.route(
            "POST", "/guilds/100000000000000002/channels",
            lambda req: {"id": "400000000000000002", "name": req["body"]["name"], "type": req["body"]["type"]},
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["channel_id"], "400000000000000001")
        self.assertEqual(result["name"], "new-channel")
        self.assertEqual(result["guild_name"], "Alpha Server")
        self.assertEqual(result["message"], "Created text channel #new-channel in Alpha Server on Discord.")
        self.assertEqual(
            self.api.calls("POST", "/guilds/100000000000000002/channels")[0]["body"],
            {"name": "new-channel", "type": 0},
        )
        result = self.client.create_channel("Gaming", guild="Alpha Server", kind="voice")
        call = self.api.calls("POST", "/guilds/100000000000000002/channels")[1]
        self.assertEqual(call["body"], {"name": "gaming", "type": 2})
        self.assertEqual(result["message"], "Created voice channel #gaming in Alpha Server on Discord.")

        with self.assertRaises(discord_bot.DiscordBotError) as ctx:
            self.client.create_channel("   ")
        self.assertIn("what to name", str(ctx.exception))
        with self.assertRaises(discord_bot.DiscordBotError) as ctx:
            self.client.create_channel("!!")
        self.assertIn("at least two letters", str(ctx.exception))

        # Empty server with no default -> friendly invite hint.
        self.api.route("GET", "/users/@me/guilds", [])
        with self.assertRaises(discord_bot.DiscordBotError) as ctx:
            self.client.create_channel("announcements")
        self.assertIn("isn't in any servers yet", str(ctx.exception))
        # Default guild is honored for creation too.
        self.api.route("GET", "/users/@me/guilds", GUILDS)
        write_json(
            self.home / "integrations.json",
            {"discord_enabled": True, "discord_bot_enabled": True, "discord_default_guild": "Beta Server"},
        )
        self.api.route("POST", "/guilds/100000000000000001/channels", {"id": "400000000000000002", "name": "events"})
        result = self.client.create_channel("Events")
        self.assertEqual(result["guild_id"], "100000000000000001")
        self.assertEqual(result["guild_name"], "Beta Server")

    def test_explicit_token_overrides_file(self) -> None:
        client = discord_bot.DiscordBotClient(home=self.home, token="EXPLICIT-TOKEN-abcdefghijklmnopqrst")
        self.api.route("GET", "/users/@me", {"id": "1", "username": "x"})
        client.bot_user()
        self.assertEqual(
            self.api.requests[0]["headers"]["authorization"],
            "Bot EXPLICIT-TOKEN-abcdefghijklmnopqrst",
        )


# ---------------------------------------------------------------------------
# integration layer: RPC wrappers, hotkeys, bot wrappers, connect flow
# ---------------------------------------------------------------------------


class RpcRecorder:
    """Replacement for ``discord_integration._rpc_call`` with canned results."""

    def __init__(self, table: dict | None = None) -> None:
        self.table = dict(table or {})
        self.calls: list[tuple[str, dict, float | None]] = []

    def __call__(self, cmd, args=None, *, home=None, timeout=None):
        payload = dict(args or {})
        self.calls.append((cmd, payload, timeout))
        value = self.table.get(cmd)
        if callable(value):
            value = value(payload)
        if isinstance(value, Exception):
            raise value
        return value

    def commands(self, name: str) -> list[dict]:
        return [args for cmd, args, _timeout in self.calls if cmd == name]


LOUNGE_TABLE = {
    "GET_GUILDS": [{"id": "1", "name": "Alpha"}, {"id": "2", "name": "Beta"}],
    "GET_CHANNELS": lambda args: (
        {
            "channels": [
                {"id": "10", "name": "general", "type": 0},
                {"id": "11", "name": "Lounge", "type": 2},
                {"id": "12", "name": "Stage", "type": 13},
            ]
        }
        if args.get("guild_id") == "1"
        else {"channels": [{"id": "21", "name": "Lounge", "type": 2}]}
    ),
    "SELECT_VOICE_CHANNEL": lambda args: {"id": args.get("channel_id"), "name": "x"},
}


class DiscordRpcWrapperTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = make_home(
            self.tmp.name,
            discord_rpc_enabled=True,
            discord_client_id=FAKE_CLIENT_ID,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_require_rpc_enabled_messages(self) -> None:
        off = make_home(Path(self.tmp.name) / "a", discord_enabled=False)
        out = discord_integration.leave_voice(home=off)
        self.assertFalse(out["ok"])
        self.assertIn("Discord commands are turned off", out["message"])
        rpc_off = make_home(Path(self.tmp.name) / "b", discord_rpc_enabled=False)
        out = discord_integration.leave_voice(home=rpc_off)
        self.assertFalse(out["ok"])
        self.assertIn("Full Discord control (RPC) is turned off", out["message"])
        no_id = make_home(Path(self.tmp.name) / "c", discord_rpc_enabled=True, discord_client_id="")
        out = discord_integration.leave_voice(home=no_id)
        self.assertIn("Full Discord control (RPC) is turned off", out["message"])

    def test_join_voice_by_name_and_server(self) -> None:
        rec = RpcRecorder(LOUNGE_TABLE)
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.join_voice("Alpha", "Lounge", home=self.home)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["channel_id"], "11")
        self.assertEqual(out["channel_name"], "Lounge")
        self.assertEqual(out["guild_id"], "1")
        self.assertEqual(out["guild_name"], "Alpha")
        self.assertEqual(out["message"], "Joined voice channel #Lounge in Alpha on Discord.")
        select = rec.commands("SELECT_VOICE_CHANNEL")[0]
        self.assertEqual(
            select,
            {"channel_id": "11", "timeout": 15, "force": False, "navigate": False},
        )
        self.assertEqual(
            rec.calls[-1][2], 25.0, "voice switching must use the extended command timeout"
        )

        # Case-insensitive + loose punctuation matching, server chosen by name.
        rec = RpcRecorder(LOUNGE_TABLE)
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.join_voice("beta", "lounge", home=self.home)
        self.assertTrue(out["ok"])
        self.assertEqual(out["channel_id"], "21")
        self.assertEqual(out["guild_name"], "Beta")

        # Stage channels (type 13) are voice channels too.
        rec = RpcRecorder(LOUNGE_TABLE)
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.join_voice("Alpha", "stage", home=self.home)
        self.assertTrue(out["ok"])
        self.assertEqual(out["channel_id"], "12")

    def test_join_voice_ambiguity_missing_and_default_guild(self) -> None:
        rec = RpcRecorder(LOUNGE_TABLE)
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.join_voice("", "Lounge", home=self.home)
        self.assertFalse(out["ok"])
        self.assertIn("More than one Discord voice channel matches 'Lounge'", out["message"])
        self.assertIn("Alpha, Beta", out["message"])
        self.assertEqual(rec.commands("SELECT_VOICE_CHANNEL"), [])

        rec = RpcRecorder(LOUNGE_TABLE)
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.join_voice("Alpha", "General", home=self.home)
        self.assertFalse(out["ok"])
        self.assertIn("couldn't find a Discord voice channel called 'General' in Alpha", out["message"])
        self.assertIn("Available voice channels: Lounge, Stage", out["message"])

        rec = RpcRecorder(LOUNGE_TABLE)
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.join_voice("Gamma", "Lounge", home=self.home)
        self.assertFalse(out["ok"])
        self.assertIn("couldn't find a Discord server called 'Gamma'", out["message"])
        self.assertIn("Available servers: Alpha, Beta", out["message"])

        # Default server from integrations.json is used when none is named.
        write_json(
            self.home / "integrations.json",
            {
                "discord_enabled": True,
                "discord_rpc_enabled": True,
                "discord_client_id": FAKE_CLIENT_ID,
                "discord_default_guild": "Alpha",
            },
        )
        rec = RpcRecorder(LOUNGE_TABLE)
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.join_voice("", "Lounge", home=self.home)
        self.assertTrue(out["ok"])
        self.assertEqual(out["channel_id"], "11")

        # Empty guild list and empty channel name.
        write_json(
            self.home / "integrations.json",
            {
                "discord_enabled": True,
                "discord_rpc_enabled": True,
                "discord_client_id": FAKE_CLIENT_ID,
            },
        )
        rec = RpcRecorder({"GET_GUILDS": []})
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.join_voice("", "Lounge", home=self.home)
        self.assertFalse(out["ok"])
        self.assertIn("didn't return any servers", out["message"])
        out = discord_integration.join_voice("", "", home=self.home)
        self.assertFalse(out["ok"])
        self.assertIn("Tell me which Discord voice channel", out["message"])

    def test_join_voice_by_id_and_errors(self) -> None:
        rec = RpcRecorder()
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.join_voice("", "123456789012345678", home=self.home)
        self.assertTrue(out["ok"])
        self.assertEqual(out["message"], "Joined the Discord voice channel.")
        self.assertEqual(rec.commands("GET_GUILDS"), [])
        self.assertEqual(
            rec.commands("SELECT_VOICE_CHANNEL")[0]["channel_id"], "123456789012345678"
        )
        rec = RpcRecorder()
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.join_voice("", "<#123456789012345678>", home=self.home)
        self.assertTrue(out["ok"])
        self.assertEqual(
            rec.commands("SELECT_VOICE_CHANNEL")[0]["channel_id"], "123456789012345678"
        )

        rec = RpcRecorder(
            {**LOUNGE_TABLE, "SELECT_VOICE_CHANNEL": DiscordRPCError("nope", code=4005, name="INVALID_CHANNEL")}
        )
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.join_voice("Alpha", "Lounge", home=self.home)
        self.assertFalse(out["ok"])
        self.assertEqual(out["message"], "Discord couldn't find that channel.")

        rec = RpcRecorder({"GET_GUILDS": DiscordServiceUnavailable("bridge down")})
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.join_voice("", "Lounge", home=self.home)
        self.assertFalse(out["ok"])
        self.assertIn("bridge down", out["message"])

    def test_leave_voice(self) -> None:
        rec = RpcRecorder({"GET_SELECTED_VOICE_CHANNEL": None})
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.leave_voice(home=self.home)
        self.assertTrue(out["ok"])
        self.assertTrue(out["already_left"])
        self.assertEqual(out["message"], "You're not in a Discord voice call.")
        self.assertEqual(rec.commands("SELECT_VOICE_CHANNEL"), [])

        rec = RpcRecorder({"GET_SELECTED_VOICE_CHANNEL": {"id": "11", "name": "Lounge"}})
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.leave_voice(home=self.home)
        self.assertTrue(out["ok"])
        self.assertEqual(out["message"], "Left the Discord voice call.")
        select = rec.commands("SELECT_VOICE_CHANNEL")[0]
        self.assertIsNone(select["channel_id"])
        self.assertEqual(rec.calls[-1][2], 25.0)

        rec = RpcRecorder({"GET_SELECTED_VOICE_CHANNEL": DiscordRPCError("bad", code=4006, name="INVALID_PERMISSIONS")})
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.leave_voice(home=self.home)
        self.assertFalse(out["ok"])
        self.assertIn("didn't allow that command", out["message"])

    def test_set_volume(self) -> None:
        rec = RpcRecorder({"SET_VOICE_SETTINGS": {}})
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.set_volume(35, home=self.home)
        self.assertTrue(out["ok"])
        self.assertEqual(out["target"], "output")
        self.assertEqual(out["volume"], 35)
        self.assertEqual(out["message"], "Discord output volume set to 35%.")
        self.assertEqual(rec.commands("SET_VOICE_SETTINGS")[0], {"output": {"volume": 35.0}})

        rec = RpcRecorder({"SET_VOICE_SETTINGS": {}})
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.set_volume(250, target="mic", home=self.home)
        self.assertEqual(out["volume"], 200)
        self.assertEqual(out["target"], "input")
        self.assertEqual(out["message"], "Discord microphone volume set to 200%.")
        self.assertEqual(rec.commands("SET_VOICE_SETTINGS")[0], {"input": {"volume": 200.0}})

        rec = RpcRecorder({"SET_VOICE_SETTINGS": {}})
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.set_volume(-20, target="input", home=self.home)
        self.assertEqual(out["volume"], 0)

        out = discord_integration.set_volume("loud", home=self.home)
        self.assertFalse(out["ok"])
        self.assertIn("percentage", out["message"])
        rec = RpcRecorder({"SET_VOICE_SETTINGS": DiscordRPCError("no", code=4006, name="INVALID_PERMISSIONS")})
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.set_volume(50, home=self.home)
        self.assertFalse(out["ok"])
        self.assertIn("didn't allow that command", out["message"])

    def test_ptt_video_screenshare(self) -> None:
        rec = RpcRecorder({"PUSH_TO_TALK": {}, "TOGGLE_VIDEO": {}, "TOGGLE_SCREENSHARE": {}})
        with patch.object(discord_integration, "_rpc_call", rec):
            on = discord_integration.push_to_talk(True, home=self.home)
            off = discord_integration.push_to_talk(False, home=self.home)
            video = discord_integration.toggle_video(home=self.home)
            share = discord_integration.toggle_screenshare(home=self.home)
        self.assertTrue(on["ok"] and off["ok"] and video["ok"] and share["ok"])
        self.assertEqual(on["message"], "Push-to-talk is transmitting in Discord.")
        self.assertEqual(off["message"], "Push-to-talk released in Discord.")
        self.assertEqual(video["message"], "Toggled your camera in Discord.")
        self.assertIn("screen-share picker", share["message"])
        self.assertEqual(
            rec.commands("PUSH_TO_TALK"), [{"active": True}, {"active": False}]
        )
        self.assertEqual(rec.commands("TOGGLE_VIDEO"), [{}])
        self.assertEqual(rec.commands("TOGGLE_SCREENSHARE"), [{}])

        rec = RpcRecorder({"TOGGLE_VIDEO": DiscordRPCError("nope", code=4018, name="INVALID_SOUND")})
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.toggle_video(home=self.home)
        self.assertFalse(out["ok"])
        self.assertEqual(out["message"], "Discord couldn't find that soundboard sound.")

    def test_play_soundboard(self) -> None:
        sounds = [
            {"sound_id": "s1", "name": "Bruh", "guild_id": "0"},
            {"sound_id": "s2", "name": "Airhorn", "guild_id": "1"},
            {"sound_id": "s3", "name": "Air-Horn", "guild_id": "2"},
        ]
        rec = RpcRecorder({"GET_SOUNDBOARD_SOUNDS": sounds, "PLAY_SOUNDBOARD_SOUND": {}})
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.play_soundboard("bruh", home=self.home)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["sound_id"], "s1")
        self.assertEqual(out["sound_name"], "Bruh")
        self.assertEqual(out["message"], "Played soundboard sound Bruh on Discord.")
        self.assertEqual(rec.commands("PLAY_SOUNDBOARD_SOUND")[0], {"sound_id": "s1"})

        # Guild soundboard: guild_id forwarded; guild hint breaks ties.  "air horn"
        # has no exact match, so the loose matches tie and the guild narrows them.
        rec = RpcRecorder(
            {
                "GET_SOUNDBOARD_SOUNDS": sounds,
                "PLAY_SOUNDBOARD_SOUND": {},
                "GET_GUILDS": [{"id": "2", "name": "Beta"}, {"id": "1", "name": "Alpha"}],
            }
        )
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.play_soundboard("air horn", guild="Beta", home=self.home)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["sound_id"], "s3")
        self.assertEqual(
            rec.commands("PLAY_SOUNDBOARD_SOUND")[0], {"sound_id": "s3", "guild_id": "2"}
        )

        # Ambiguous without a guild hint.
        rec = RpcRecorder({"GET_SOUNDBOARD_SOUNDS": sounds, "PLAY_SOUNDBOARD_SOUND": {}})
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.play_soundboard("air horn", home=self.home)
        self.assertFalse(out["ok"])
        self.assertIn("More than one soundboard sound matches 'air horn'", out["message"])
        self.assertEqual(rec.commands("PLAY_SOUNDBOARD_SOUND"), [])

        # By snowflake ID directly.
        rec = RpcRecorder({"GET_SOUNDBOARD_SOUNDS": sounds, "PLAY_SOUNDBOARD_SOUND": {}})
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.play_soundboard("123456789012345678", home=self.home)
        self.assertTrue(out["ok"])
        self.assertEqual(
            rec.commands("PLAY_SOUNDBOARD_SOUND")[0], {"sound_id": "123456789012345678"}
        )

        rec = RpcRecorder({"GET_SOUNDBOARD_SOUNDS": sounds, "PLAY_SOUNDBOARD_SOUND": {}})
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.play_soundboard("nope", home=self.home)
        self.assertFalse(out["ok"])
        self.assertIn("couldn't find a Discord soundboard sound called 'nope'", out["message"])
        self.assertIn("Available sounds: Bruh, Airhorn, Air-Horn", out["message"])

        out = discord_integration.play_soundboard(" ", home=self.home)
        self.assertFalse(out["ok"])
        self.assertIn("Tell me which soundboard sound", out["message"])

        rec = RpcRecorder({"GET_SOUNDBOARD_SOUNDS": DiscordRPCError("x", code=4018, name="INVALID_SOUND")})
        with patch.object(discord_integration, "_rpc_call", rec):
            out = discord_integration.play_soundboard("bruh", home=self.home)
        self.assertFalse(out["ok"])
        self.assertIn("couldn't find that soundboard sound", out["message"])

    def test_friendly_rpc_error_mapping(self) -> None:
        cases = {
            4003: "couldn't find that server",
            4005: "couldn't find that channel",
            4006: "didn't allow that command",
            4007: "rejected the Client ID",
            4009: "authorization is no longer valid",
            4011: "couldn't create an invite",
            4018: "couldn't find that soundboard sound",
            5001: "timed out switching voice channels",
            5003: "needs confirmation to switch voice channels",
            5011: "rate limiting",
        }
        for code, expected in cases.items():
            message = discord_integration._friendly_rpc_error(DiscordRPCError("raw text", code=code))
            self.assertIn(expected, message, f"code {code}")
        self.assertEqual(
            discord_integration._friendly_rpc_error(DiscordRPCError("weird failure", code=1234)),
            "weird failure",
        )
        self.assertEqual(
            discord_integration._friendly_rpc_error(discord_integration.DiscordError("plain")),
            "plain",
        )
        self.assertEqual(
            discord_integration._friendly_rpc_error(DiscordRPCError("", code=4003), self.home),
            "Discord couldn't find that server.",
        )

    def test_voice_state_texts(self) -> None:
        self.assertEqual(discord_integration._voice_state_text("mute", True), "Muted in Discord.")
        self.assertEqual(discord_integration._voice_state_text("mute", False), "Unmuted in Discord.")
        self.assertEqual(discord_integration._voice_state_text("deaf", True), "Deafened in Discord.")
        self.assertEqual(discord_integration._voice_state_text("deaf", False), "Undeafened in Discord.")
        self.assertEqual(discord_integration._already_state_text("mute", True), "Your microphone is already muted in Discord.")
        self.assertEqual(discord_integration._already_state_text("mute", False), "Your microphone is already unmuted in Discord.")
        self.assertEqual(discord_integration._already_state_text("deaf", True), "You're already deafened in Discord.")
        self.assertEqual(discord_integration._already_state_text("deaf", False), "You're already undeafened in Discord.")

    def test_resolve_rpc_guild(self) -> None:
        guilds = [{"id": "1", "name": "Alpha"}, {"id": "2", "name": "Beta"}, {"id": "3", "name": "My Cool Server"}]
        self.assertIsNone(discord_integration._resolve_rpc_guild(guilds, ""))
        self.assertEqual(discord_integration._resolve_rpc_guild(guilds, "alpha"), guilds[0])
        self.assertEqual(discord_integration._resolve_rpc_guild(guilds, "my-cool-server"), guilds[2])
        self.assertEqual(
            discord_integration._resolve_rpc_guild(guilds, "999999999999999999"),
            {"id": "999999999999999999", "name": "999999999999999999"},
        )
        with self.assertRaises(discord_integration.DiscordError) as ctx:
            discord_integration._resolve_rpc_guild(guilds, "Gamma")
        self.assertIn("Available servers: Alpha, Beta, My Cool Server", str(ctx.exception))
        with self.assertRaises(discord_integration.DiscordError) as ctx:
            discord_integration._resolve_rpc_guild(
                [{"id": "1", "name": "Same"}, {"id": "2", "name": "Same"}], "Same"
            )
        self.assertIn("More than one Discord server", str(ctx.exception))

    def test_rpc_call_uses_bridge(self) -> None:
        calls = []

        def fake_call(cmd, args=None, *, home=None, timeout=None):
            calls.append((cmd, args, home, timeout))
            return {"ok": True}

        with patch.object(discord_rpc_service, "ensure_running", return_value=True) as ensure, \
                patch.object(discord_rpc_service, "call", side_effect=fake_call):
            result = discord_integration._rpc_call("GET_GUILDS", {"a": 1}, home=self.home, timeout=4.5)
        self.assertEqual(result, {"ok": True})
        ensure.assert_called_once_with(self.home)
        self.assertEqual(calls, [("GET_GUILDS", {"a": 1}, self.home, 4.5)])
        with patch.object(discord_rpc_service, "ensure_running", return_value=False):
            with self.assertRaises(DiscordServiceUnavailable) as ctx:
                discord_integration._rpc_call("GET_GUILDS", home=self.home)
            self.assertIn("isn't connected yet", str(ctx.exception))


class SendControlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = make_home(
            self.tmp.name,
            discord_rpc_enabled=True,
            discord_client_id=FAKE_CLIENT_ID,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _hotkey_kwargs(self, **overrides):
        calls = {"finder": 0, "focus": [], "launch": 0, "hotkey": [], "sleep": []}

        def finder():
            calls["finder"] += 1
            return 4242

        def focuser(hwnd):
            calls["focus"].append(hwnd)
            return True

        def launcher():
            calls["launch"] += 1
            return True

        def sender(key):
            calls["hotkey"].append(key)
            return True

        kwargs = {
            "home": self.home,
            "finder": finder,
            "focuser": focuser,
            "launcher": launcher,
            "hotkey_sender": sender,
            "sleep": calls["sleep"].append,
        }
        kwargs.update(overrides)
        return kwargs, calls

    def test_disabled_and_unknown_action(self) -> None:
        off = make_home(Path(self.tmp.name) / "off", discord_enabled=False)
        out = discord_integration.send_control("mute", home=off)
        self.assertFalse(out["ok"])
        self.assertIn("turned off", out["message"])
        out = discord_integration.send_control("explode", home=self.home)
        self.assertFalse(out["ok"])
        self.assertIn("Unknown Discord control", out["message"])

    def test_dry_run_reflects_rpc_vs_hotkey(self) -> None:
        rpc_off = make_home(Path(self.tmp.name) / "rpc_off")
        out = discord_integration.send_control("mute", dry_run=True, home=rpc_off)
        self.assertTrue(out["ok"] and out["dry_run"])
        self.assertEqual(out["hotkey"], "ctrl+shift+m")
        self.assertEqual(out["message"], "Dry run: focus Discord and toggle mute (CTRL + SHIFT + M).")
        self.assertNotIn("via", out)
        out = discord_integration.send_control("deafen", dry_run=True, home=rpc_off)
        self.assertEqual(out["hotkey"], "ctrl+shift+d")
        self.assertEqual(out["message"], "Dry run: focus Discord and toggle deafen (CTRL + SHIFT + D).")
        for action in ("mute", "unmute", "deafen", "undeafen"):
            out = discord_integration.send_control(action, dry_run=True, home=self.home)
            self.assertTrue(out["ok"] and out["dry_run"])
            self.assertEqual(out["via"], "rpc")
            self.assertTrue(out["message"].startswith("Dry run: "))

    def test_rpc_state_aware_mute_and_deafen(self) -> None:
        state = {"mute": False, "deaf": False}

        def fake_call(cmd, args=None, *, home=None, timeout=None):
            args = args or {}
            if cmd == "GET_VOICE_SETTINGS":
                return dict(state)
            if cmd == "SET_VOICE_SETTINGS":
                state.update(args)
                return dict(state)
            raise AssertionError(f"unexpected {cmd}")

        with patch.object(discord_rpc_service, "ensure_running", return_value=True), \
                patch.object(discord_rpc_service, "call", side_effect=fake_call):
            muted = discord_integration.send_control("mute", home=self.home)
            self.assertTrue(muted["ok"])
            self.assertEqual(muted["via"], "rpc")
            self.assertTrue(muted["changed"])
            self.assertEqual(muted["state"], True)
            self.assertEqual(muted["message"], "Muted in Discord.")
            self.assertTrue(state["mute"])

            again = discord_integration.send_control("mute", home=self.home)
            self.assertTrue(again["ok"])
            self.assertFalse(again["changed"])
            self.assertEqual(again["message"], "Your microphone is already muted in Discord.")

            unmuted = discord_integration.send_control("unmute", home=self.home)
            self.assertEqual(unmuted["message"], "Unmuted in Discord.")
            self.assertFalse(state["mute"])

            already_unmuted = discord_integration.send_control("unmute", home=self.home)
            self.assertFalse(already_unmuted["changed"])
            self.assertEqual(already_unmuted["message"], "Your microphone is already unmuted in Discord.")

            deafened = discord_integration.send_control("deafen", home=self.home)
            self.assertEqual(deafened["message"], "Deafened in Discord.")
            self.assertTrue(state["deaf"])
            undeafened = discord_integration.send_control("undeafen", home=self.home)
            self.assertEqual(undeafened["message"], "Undeafened in Discord.")
            again = discord_integration.send_control("undeafen", home=self.home)
            self.assertEqual(again["message"], "You're already undeafened in Discord.")
            self.assertTrue(discord_integration.send_control("deafen", home=self.home)["ok"])
            self.assertEqual(
                discord_integration.send_control("deafen", home=self.home)["message"],
                "You're already deafened in Discord.",
            )

    def test_rpc_invalid_settings_and_logical_error(self) -> None:
        with patch.object(discord_rpc_service, "ensure_running", return_value=True), \
                patch.object(discord_rpc_service, "call", return_value="not a dict"):
            with self.assertRaises(discord_integration.DiscordError):
                discord_integration._rpc_voice_control("mute", self.home)

        with patch.object(discord_rpc_service, "ensure_running", return_value=True), \
                patch.object(
                    discord_rpc_service,
                    "call",
                    side_effect=DiscordRPCError("denied", code=4006, name="INVALID_PERMISSIONS"),
                ):
            kwargs, calls = self._hotkey_kwargs()
            out = discord_integration.send_control("mute", **kwargs)
        self.assertFalse(out["ok"])
        self.assertEqual(out["via"], "rpc")
        self.assertIn("didn't allow that command", out["message"])
        self.assertEqual(calls["hotkey"], [], "logical RPC errors must not fall back to hotkeys")
        self.assertNotIn("fallback", out)

    def test_fallback_to_hotkey_when_bridge_or_discord_unavailable(self) -> None:
        for failure in (
            DiscordServiceUnavailable("bridge down"),
            DiscordRPCConnectionError("pipe gone"),
            RuntimeError("unexpected"),
        ):
            with patch.object(discord_rpc_service, "ensure_running", return_value=True), \
                    patch.object(discord_rpc_service, "call", side_effect=failure):
                kwargs, calls = self._hotkey_kwargs()
                out = discord_integration.send_control("deafen", **kwargs)
            self.assertTrue(out["ok"], out)
            self.assertEqual(out["via"], "hotkey")
            self.assertTrue(out["fallback"])
            self.assertEqual(out["hotkey"], "ctrl+shift+d")
            self.assertEqual(calls["hotkey"], ["ctrl+shift+d"])
            self.assertEqual(calls["focus"], [4242])
            self.assertEqual(calls["sleep"], [0.25])
            self.assertEqual(out["message"], "Deafen toggled in Discord (CTRL + SHIFT + D).")

        # Bridge not running at all -> hotkey fallback.
        with patch.object(discord_rpc_service, "ensure_running", return_value=False):
            kwargs, calls = self._hotkey_kwargs()
            out = discord_integration.send_control("mute", **kwargs)
        self.assertTrue(out["ok"])
        self.assertTrue(out["fallback"])
        self.assertEqual(calls["hotkey"], ["ctrl+shift+m"])
        self.assertEqual(out["message"], "Mute toggled in Discord (CTRL + SHIFT + M).")

        # ensure_running raising is treated as unavailable too.
        with patch.object(discord_rpc_service, "ensure_running", side_effect=OSError("boom")):
            kwargs, calls = self._hotkey_kwargs()
            out = discord_integration.send_control("mute", **kwargs)
        self.assertTrue(out["ok"])
        self.assertTrue(out["fallback"])

    def test_rpc_disabled_uses_hotkey_without_calling_bridge(self) -> None:
        home = make_home(Path(self.tmp.name) / "off")
        with patch.object(discord_rpc_service, "ensure_running") as ensure:
            kwargs, calls = self._hotkey_kwargs(home=home)
            out = discord_integration.send_control("mute", **kwargs)
        # With RPC off the response is the original hotkey-toggle payload.
        self.assertTrue(out["ok"])
        self.assertEqual(out["hotkey"], "ctrl+shift+m")
        self.assertNotIn("via", out)
        self.assertNotIn("fallback", out)
        ensure.assert_not_called()
        self.assertEqual(calls["hotkey"], ["ctrl+shift+m"])

    def test_hotkey_control_edge_cases(self) -> None:
        # Missing window + launcher failure.
        out = discord_integration._send_hotkey_control(
            "mute",
            finder=lambda: None,
            launcher=lambda: False,
            sleep=lambda _s: None,
            hotkey_sender=lambda _k: True,
        )
        self.assertFalse(out["ok"])
        self.assertEqual(out["message"], "Discord isn't open and could not be launched automatically.")

        # Launched, window appears on the second poll.
        seq = iter([None, None, 777])
        slept: list[float] = []
        out = discord_integration._send_hotkey_control(
            "mute",
            finder=lambda: next(seq),
            focuser=lambda hwnd: hwnd == 777,
            launcher=lambda: True,
            hotkey_sender=lambda _k: True,
            sleep=slept.append,
        )
        self.assertTrue(out["ok"])
        self.assertTrue(out["launched"])
        self.assertEqual(out["hotkey"], "ctrl+shift+m")
        self.assertEqual(slept, [0.4, 0.4, 0.25])

        # Launched but the window never appears.
        out = discord_integration._send_hotkey_control(
            "mute",
            finder=lambda: None,
            launcher=lambda: True,
            sleep=lambda _s: None,
            launch_attempts=2,
            launch_wait=0.01,
        )
        self.assertFalse(out["ok"])
        self.assertEqual(
            out["message"],
            "Discord was launched but its window did not appear in time. Try again in a moment.",
        )

        # Focus failure.
        out = discord_integration._send_hotkey_control(
            "mute", finder=lambda: 5, focuser=lambda _h: False, sleep=lambda _s: None
        )
        self.assertFalse(out["ok"])
        self.assertEqual(
            out["message"],
            "Could not bring the Discord window to the front. Click Discord once, then try again.",
        )

        # Hotkey send failure and sender unavailable.
        out = discord_integration._send_hotkey_control(
            "deafen",
            finder=lambda: 5,
            focuser=lambda _h: True,
            hotkey_sender=lambda _k: False,
            sleep=lambda _s: None,
        )
        self.assertFalse(out["ok"])
        self.assertEqual(out["message"], "Could not send the Discord deafen hotkey (CTRL + SHIFT + D).")
        self.assertEqual(out["hotkey"], "ctrl+shift+d")

        with patch.object(fast_actions, "_send_hotkey", None):
            out = discord_integration._send_hotkey_control(
                "mute", finder=lambda: 5, focuser=lambda _h: True, sleep=lambda _s: None
            )
        self.assertFalse(out["ok"])
        self.assertEqual(out["message"], "Discord hotkeys are unavailable on this system.")

        # Default sender imports fast_actions._send_hotkey.
        sent: list[str] = []
        with patch.object(fast_actions, "_send_hotkey", side_effect=lambda key: sent.append(key) or True):
            out = discord_integration._send_hotkey_control(
                "mute", finder=lambda: 5, focuser=lambda _h: True, sleep=lambda _s: None
            )
        self.assertTrue(out["ok"])
        self.assertEqual(sent, ["ctrl+shift+m"])

        # finder/focuser raising is handled gracefully.
        def boom(*_a, **_k):
            raise RuntimeError("api failure")

        out = discord_integration._send_hotkey_control(
            "mute", finder=boom, launcher=lambda: False, sleep=lambda _s: None
        )
        self.assertFalse(out["ok"])
        out = discord_integration._send_hotkey_control(
            "mute", finder=lambda: 5, focuser=boom, sleep=lambda _s: None
        )
        self.assertEqual(out["message"], "Could not bring the Discord window to the front. Click Discord once, then try again.")


class FakeBotClient:
    """Captures discord_integration bot wrapper calls."""

    def __init__(self, **config) -> None:
        self._config = {"default_guild": "", **config}
        self.calls: list[tuple] = []
        self.guilds = [{"id": "1", "name": "Alpha"}, {"id": "2", "name": "Beta"}]
        self.channels: dict[str, list[dict]] = {}
        self.resolved_guild = {"id": "1", "name": "Alpha"}
        self.errors: dict[str, BaseException] = {}

    def config(self):
        return dict(self._config)

    def _maybe_raise(self, name: str) -> None:
        if name in self.errors:
            raise self.errors[name]

    def list_guilds(self):
        self._maybe_raise("list_guilds")
        return list(self.guilds)

    def resolve_guild(self, guild=""):
        self._maybe_raise("resolve_guild")
        return self.resolved_guild

    def list_channels(self, guild_id):
        self._maybe_raise("list_channels")
        return list(self.channels.get(guild_id, []))

    def send_message(self, channel, content, *, guild=""):
        self._maybe_raise("send_message")
        self.calls.append(("send_message", channel, content, guild))
        return {"ok": True, "message": f"Sent to #{channel} on Discord: {content}", "channel_id": "10", "channel_name": channel}

    def read_messages(self, channel, *, guild="", limit=5):
        self._maybe_raise("read_messages")
        self.calls.append(("read_messages", channel, guild, limit))
        return {"ok": True, "message": "Last 1 message(s)", "messages": [{"author": "a", "content": "b"}], "channel_id": "10", "channel_name": channel}

    def delete_last_message(self, channel, *, guild=""):
        self._maybe_raise("delete_last_message")
        self.calls.append(("delete_last_message", channel, guild))
        return {"ok": True, "message": f"Deleted my last message in #{channel} on Discord."}

    def create_invite(self, channel, *, guild=""):
        self._maybe_raise("create_invite")
        self.calls.append(("create_invite", channel, guild))
        return {"ok": True, "message": "Created an invite", "url": "https://discord.gg/x", "code": "x"}

    def create_channel(self, name, *, guild="", kind="text"):
        self._maybe_raise("create_channel")
        self.calls.append(("create_channel", name, guild, kind))
        return {"ok": True, "message": f"Created {kind} channel #{name}", "channel_id": "99", "name": name}


class DiscordBotWrapperTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = make_home(self.tmp.name, discord_bot_enabled=True)
        store_bot_token(self.home)
        self.bot = FakeBotClient()
        self._patch = patch.object(discord_integration, "_bot_client", return_value=self.bot)
        self._patch.start()

    def tearDown(self) -> None:
        self._patch.stop()
        self.tmp.cleanup()

    def test_wrappers_delegate_with_arguments(self) -> None:
        out = discord_integration.send_message("general", "Hello", guild="Alpha", home=self.home)
        self.assertTrue(out["ok"])
        self.assertEqual(self.bot.calls[-1], ("send_message", "general", "Hello", "Alpha"))
        out = discord_integration.read_messages("general", guild="Alpha", limit=7, home=self.home)
        self.assertEqual(self.bot.calls[-1], ("read_messages", "general", "Alpha", 7))
        out = discord_integration.delete_last_message("general", guild="Alpha", home=self.home)
        self.assertEqual(self.bot.calls[-1], ("delete_last_message", "general", "Alpha"))
        out = discord_integration.create_invite("general", guild="Alpha", home=self.home)
        self.assertEqual(self.bot.calls[-1], ("create_invite", "general", "Alpha"))
        out = discord_integration.create_channel("events", guild="Alpha", kind="voice", home=self.home)
        self.assertEqual(self.bot.calls[-1], ("create_channel", "events", "Alpha", "voice"))

    def test_wrapper_errors_are_redacted(self) -> None:
        self.bot.errors["send_message"] = RuntimeError(f"failed with {FAKE_BOT_TOKEN} inside")
        for name, call in (
            ("send_message", lambda: discord_integration.send_message("general", "Hi", home=self.home)),
            ("read_messages", lambda: discord_integration.read_messages("general", home=self.home)),
            ("delete_last_message", lambda: discord_integration.delete_last_message("general", home=self.home)),
            ("create_invite", lambda: discord_integration.create_invite("general", home=self.home)),
            ("create_channel", lambda: discord_integration.create_channel("events", home=self.home)),
        ):
            self.bot.errors[name] = RuntimeError(f"failed with {FAKE_BOT_TOKEN} inside")
            out = call()
            self.assertFalse(out["ok"])
            self.assertIn("[redacted]", out["message"])
            self.assertNotIn(FAKE_BOT_TOKEN, out["message"])

        self.bot.errors["list_guilds"] = RuntimeError(f"nope {FAKE_BOT_TOKEN}")
        out = discord_integration.list_servers(home=self.home)
        self.assertFalse(out["ok"])
        self.assertNotIn(FAKE_BOT_TOKEN, out["message"])
        self.assertIn("[redacted]", out["message"])

    def test_list_servers(self) -> None:
        out = discord_integration.list_servers(home=self.home)
        self.assertTrue(out["ok"])
        self.assertEqual(out["message"], "Discord bot servers (2): Alpha, Beta.")
        self.assertEqual([g["name"] for g in out["guilds"]], ["Alpha", "Beta"])
        self.bot.guilds = [{"id": str(i), "name": f"G{i}"} for i in range(14)]
        out = discord_integration.list_servers(home=self.home)
        self.assertIn("Discord bot servers (14): G0", out["message"])
        self.assertTrue(out["message"].endswith(", and 2 more."))
        self.bot.guilds = []
        out = discord_integration.list_servers(home=self.home)
        self.assertTrue(out["ok"])
        self.assertEqual(out["guilds"], [])
        self.assertIn("isn't in any servers yet", out["message"])

    def test_list_channels_paths(self) -> None:
        self.bot.guilds = [{"id": "1", "name": "Alpha"}]
        self.bot.channels["1"] = [
            {"id": "10", "name": "general", "type": 0},
            {"id": "11", "name": "announcements", "type": 5},
            {"id": "12", "name": "Lounge", "type": 2},
            {"id": "13", "name": "Stage", "type": 13},
            {"id": "14", "name": "forum", "type": 15},
        ]
        out = discord_integration.list_channels(home=self.home)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["guild_id"], "1")
        self.assertEqual(out["guild_name"], "Alpha")
        self.assertEqual(out["text_channels"], ["general", "announcements"])
        self.assertEqual(out["voice_channels"], ["Lounge", "Stage"])
        self.assertEqual(
            out["message"],
            "Channels in Alpha on Discord — Text: #general, #announcements. Voice: Lounge, Stage.",
        )

        # Two guilds and no default: ask which one.
        self.bot.guilds = [{"id": "1", "name": "Alpha"}, {"id": "2", "name": "Beta"}]
        out = discord_integration.list_channels(home=self.home)
        self.assertFalse(out["ok"])
        self.assertIn("Alpha, Beta", out["message"])

        # No guilds at all.
        self.bot.guilds = []
        out = discord_integration.list_channels(home=self.home)
        self.assertFalse(out["ok"])
        self.assertIn("isn't in any servers yet", out["message"])

        # Named server resolves; None gives friendly failure.
        out = discord_integration.list_channels("Alpha", home=self.home)
        self.assertTrue(out["ok"])
        self.bot.resolved_guild = None
        out = discord_integration.list_channels("Ghost", home=self.home)
        self.assertFalse(out["ok"])
        self.assertEqual(out["message"], "I couldn't find that Discord server.")

        # Default guild from config is used.
        self.bot.resolved_guild = {"id": "2", "name": "Beta"}
        self.bot._config["default_guild"] = "Beta"
        self.bot.channels["2"] = []
        out = discord_integration.list_channels(home=self.home)
        self.assertTrue(out["ok"])
        self.assertEqual(out["message"], "No channels found in Beta on Discord.")

        # resolve_guild errors stay friendly.
        self.bot.errors["resolve_guild"] = discord_bot.DiscordBotError("bot not in that server")
        out = discord_integration.list_channels("Beta", home=self.home)
        self.assertFalse(out["ok"])
        self.assertEqual(out["message"], "bot not in that server")

    def test_bot_invite_url_wrapper(self) -> None:
        url = discord_integration.bot_invite_url(FAKE_CLIENT_ID)
        self.assertIn("permissions=76817", url)
        self.assertEqual(discord_integration.bot_invite_url("bogus"), "")

    def test_bot_wrapper_uses_bot_client_class(self) -> None:
        # Unpatched path: _bot_client returns a real DiscordBotClient bound to home.
        with patch.object(discord_integration, "_bot_client", wraps=lambda home=None: discord_bot.DiscordBotClient(home=home)):
            self.assertIsInstance(
                discord_integration._bot_client(self.home), discord_bot.DiscordBotClient
            )


class ConnectFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = make_home(self.tmp.name, discord_enabled=True, discord_client_id="")
        self.token = {
            "access_token": FAKE_ACCESS,
            "refresh_token": FAKE_REFRESH,
            "expires_in": 604800,
            "token_type": "Bearer",
            "expires_at": FUTURE,
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_connect_rpc_success_persists_and_pkce(self) -> None:
        seen: dict = {}
        auth_args: dict = {}

        def fake_authorize_code(args, *, home=None, timeout=None):
            auth_args.update(args)
            auth_args["_home"] = home
            auth_args["_timeout"] = timeout
            return "ONE-TIME-CODE"

        def fake_exchange(client_id, code, verifier, redirect_uri="", **kwargs):
            seen.update(client_id=client_id, code=code, verifier=verifier, redirect=redirect_uri)
            return dict(self.token)

        with patch.object(discord_rpc_service, "ensure_running", return_value=True) as ensure, \
                patch.object(discord_rpc_service, "reload_service", return_value=True) as reload, \
                patch.object(discord_rpc_service, "authorize_code", side_effect=fake_authorize_code), \
                patch.object(discord_rpc_service, "status", return_value={"status": {"ready": True, "user": {"username": "tester"}}}) as status, \
                patch.object(discord_integration, "exchange_code", side_effect=fake_exchange):
            tokens = discord_integration.connect_rpc(self.home, client_id=FAKE_CLIENT_ID, timeout=30.0)

        self.assertEqual(tokens["access_token"], FAKE_ACCESS)
        cfg = discord_integration.load_discord_config(self.home)
        self.assertTrue(cfg["rpc_enabled"])
        self.assertEqual(cfg["client_id"], FAKE_CLIENT_ID)
        self.assertEqual(discord_integration.read_tokens(self.home)["access_token"], FAKE_ACCESS)
        ensure.assert_called_once_with(self.home, allow_unauthenticated=True, timeout=8.0)
        self.assertEqual(reload.call_count, 2)
        status.assert_called_once_with(self.home, timeout=0.8)

        self.assertEqual(auth_args["client_id"], FAKE_CLIENT_ID)
        self.assertEqual(auth_args["scopes"], list(discord_integration.RPC_SCOPES))
        self.assertEqual(auth_args["code_challenge_method"], "S256")
        self.assertTrue(auth_args["state"])
        self.assertEqual(auth_args["_home"], self.home)
        self.assertEqual(auth_args["_timeout"], 30.0)
        self.assertEqual(seen["client_id"], FAKE_CLIENT_ID)
        self.assertEqual(seen["code"], "ONE-TIME-CODE")
        self.assertEqual(seen["redirect"], discord_integration.RPC_REDIRECT_URI)
        self.assertEqual(seen["redirect"], "http://127.0.0.1")
        expected_challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(seen["verifier"].encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        self.assertEqual(auth_args["code_challenge"], expected_challenge)

        # integrations.json holds no tokens.
        raw = (self.home / "integrations.json").read_text(encoding="utf-8")
        self.assertNotIn(FAKE_ACCESS, raw)
        self.assertNotIn(FAKE_REFRESH, raw)
        # Token file is stored without any temp file left behind.
        self.assertTrue((self.home / discord_integration.TOKEN_FILE).is_file())
        self.assertFalse((self.home / (discord_integration.TOKEN_FILE + ".tmp")).exists())

    def test_connect_rpc_uses_saved_client_id_and_polls_until_ready(self) -> None:
        write_json(
            self.home / "integrations.json",
            {"discord_enabled": True, "discord_client_id": FAKE_CLIENT_ID},
        )
        probes = iter(
            [
                None,
                {"status": {"ready": False}},
                {"status": {"ready": True, "user": {"username": "tester"}}},
            ]
        )

        def fake_status(home=None, *, timeout=1.5):
            try:
                return next(probes)
            except StopIteration:
                return {"status": {"ready": True}}

        args_seen = {}

        def fake_authorize(args, *, home=None, timeout=None):
            args_seen.update(args)
            return "CODE"

        with patch.object(discord_rpc_service, "ensure_running", return_value=True), \
                patch.object(discord_rpc_service, "reload_service", return_value=True), \
                patch.object(discord_rpc_service, "authorize_code", side_effect=fake_authorize), \
                patch.object(discord_rpc_service, "status", side_effect=fake_status), \
                patch.object(discord_integration, "exchange_code", return_value=dict(self.token)), \
                patch.object(discord_integration.time, "sleep") as sleep:
            discord_integration.connect_rpc(self.home)
        self.assertEqual(args_seen["client_id"], FAKE_CLIENT_ID)
        self.assertEqual(sleep.call_count, 2)
        sleep.assert_called_with(0.25)

    def test_connect_rpc_errors(self) -> None:
        off = make_home(Path(self.tmp.name) / "off", discord_enabled=False)
        with self.assertRaises(discord_integration.OAuthFlowError) as ctx:
            discord_integration.connect_rpc(off, client_id=FAKE_CLIENT_ID)
        self.assertIn("turned off", str(ctx.exception))

        with self.assertRaises(discord_integration.OAuthFlowError) as ctx:
            discord_integration.connect_rpc(self.home, client_id="")
        self.assertIn("Enter your Discord Client ID", str(ctx.exception))
        with self.assertRaises(discord_integration.OAuthFlowError) as ctx:
            discord_integration.connect_rpc(self.home, client_id="abc")
        self.assertIn("doesn't look like a Discord Client ID", str(ctx.exception))

        with patch.object(discord_rpc_service, "ensure_running", return_value=False):
            with self.assertRaises(discord_integration.OAuthFlowError) as ctx:
                discord_integration.connect_rpc(self.home, client_id=FAKE_CLIENT_ID)
        self.assertIn("Could not start the Discord bridge", str(ctx.exception))

        with patch.object(discord_rpc_service, "ensure_running", side_effect=OSError("boom")):
            with self.assertRaises(discord_integration.OAuthFlowError) as ctx:
                discord_integration.connect_rpc(self.home, client_id=FAKE_CLIENT_ID)
        self.assertIn("Could not start the Discord bridge: boom", str(ctx.exception))

        with patch.object(discord_rpc_service, "ensure_running", return_value=True), \
                patch.object(discord_rpc_service, "reload_service", return_value=True), \
                patch.object(
                    discord_rpc_service,
                    "authorize_code",
                    side_effect=DiscordRPCError("Invalid Client ID", code=4007, name="INVALID_CLIENTID"),
                ):
            with self.assertRaises(discord_integration.OAuthFlowError) as ctx:
                discord_integration.connect_rpc(self.home, client_id=FAKE_CLIENT_ID)
        self.assertIn("rejected the Client ID", str(ctx.exception))

        with patch.object(discord_rpc_service, "ensure_running", return_value=True), \
                patch.object(discord_rpc_service, "reload_service", return_value=True), \
                patch.object(discord_rpc_service, "authorize_code", return_value="CODE"), \
                patch.object(discord_integration, "exchange_code", return_value={}):
            with self.assertRaises(discord_integration.OAuthFlowError) as ctx:
                discord_integration.connect_rpc(self.home, client_id=FAKE_CLIENT_ID)
        self.assertIn("did not return an access token", str(ctx.exception))
        self.assertFalse(discord_integration.has_tokens(self.home))

        with patch.object(discord_rpc_service, "ensure_running", return_value=True), \
                patch.object(discord_rpc_service, "reload_service", return_value=True), \
                patch.object(discord_rpc_service, "authorize_code", return_value="CODE"), \
                patch.object(discord_integration, "exchange_code", return_value={"access_token": "A", "refresh_token": "R"}), \
                patch.object(discord_rpc_service, "status", side_effect=OSError("down")), \
                patch.object(discord_integration.time, "sleep"):
            tokens = discord_integration.connect_rpc(self.home, client_id=FAKE_CLIENT_ID)
        self.assertEqual(tokens["access_token"], "A", "token save succeeds even if status probe fails")

    def test_disconnect_rpc(self) -> None:
        store_tokens(self.home)
        self.assertTrue(discord_integration.has_tokens(self.home))
        with patch.object(discord_rpc_service, "shutdown_service", return_value=True) as shutdown:
            discord_integration.disconnect_rpc(self.home)
        shutdown.assert_called_once_with(self.home)
        self.assertFalse(discord_integration.has_tokens(self.home))
        with patch.object(discord_rpc_service, "shutdown_service", side_effect=OSError("gone")):
            store_tokens(self.home)
            discord_integration.disconnect_rpc(self.home)
        self.assertFalse(discord_integration.has_tokens(self.home))
        called = []
        store_tokens(self.home)
        discord_integration.disconnect_rpc(self.home, shutdown=lambda home: called.append(home) or True)
        self.assertEqual(called, [self.home])
        self.assertFalse(discord_integration.has_tokens(self.home))

    def test_rpc_status_summary(self) -> None:
        write_json(
            self.home / "integrations.json",
            {
                "discord_enabled": True,
                "discord_rpc_enabled": True,
                "discord_client_id": FAKE_CLIENT_ID,
                "discord_bot_enabled": True,
            },
        )
        store_bot_token(self.home)
        with patch.object(discord_rpc_service, "health", return_value=None):
            info = discord_integration.rpc_status(self.home)
        self.assertEqual(
            info,
            {
                "enabled": True,
                "rpc_enabled": True,
                "client_id_set": True,
                "tokens_present": False,
                "service_running": False,
                "ready": False,
                "user": None,
                "last_error": "",
                "bot_enabled": True,
                "bot_token_set": True,
            },
        )
        store_tokens(self.home)
        with patch.object(discord_rpc_service, "health", return_value={"ok": True}), \
                patch.object(
                    discord_rpc_service,
                    "status",
                    return_value={
                        "status": {
                            "ready": True,
                            "user": {"id": "1", "username": "tester"},
                            "last_error": "",
                        },
                        "config": {"tokens_present": True},
                    },
                ):
            info = discord_integration.rpc_status(self.home)
        self.assertTrue(info["service_running"])
        self.assertTrue(info["ready"])
        self.assertEqual(info["user"]["username"], "tester")
        self.assertNotIn(FAKE_ACCESS, json.dumps(info))
        self.assertNotIn(FAKE_BOT_TOKEN, json.dumps(info))
        with patch.object(discord_rpc_service, "health", return_value={"ok": True}), \
                patch.object(discord_rpc_service, "status", side_effect=OSError("boom")):
            info = discord_integration.rpc_status(self.home)
        self.assertTrue(info["service_running"])
        self.assertFalse(info["ready"])


# ---------------------------------------------------------------------------
# fast-action matcher + handler for the Discord intents
# ---------------------------------------------------------------------------


class _FailIfCalled:
    """Patched integration functions record calls or fail in dry-run tests."""

    def __init__(self, *names: str, fail: bool = True) -> None:
        self.names = names
        self.fail = fail
        self.calls: list[tuple[str, tuple, dict]] = []

    def __enter__(self):
        self._patches = []
        for name in self.names:
            target = getattr(discord_integration, name)
            if self.fail:

                def exploder(*args, _name=name, **kwargs):
                    raise AssertionError(f"{_name} must not be called")

                patcher = patch.object(discord_integration, name, new=exploder)
            else:

                def recorder(*args, __name=name, **kwargs):
                    self.calls.append((__name, args, kwargs))
                    return {"ok": True, "message": f"ok:{__name}"}

                patcher = patch.object(discord_integration, name, new=recorder)
            patcher.start()
            self._patches.append(patcher)
        return self

    def __exit__(self, *exc) -> None:
        for patcher in self._patches:
            patcher.stop()


ALL_HANDLER_NAMES = (
    "join_voice",
    "leave_voice",
    "set_volume",
    "push_to_talk",
    "toggle_video",
    "toggle_screenshare",
    "play_soundboard",
    "send_message",
    "read_messages",
    "list_servers",
    "list_channels",
    "create_invite",
    "delete_last_message",
    "create_channel",
    "rpc_status",
)


class MatcherTests(unittest.TestCase):
    def test_all_fifteen_extended_intents(self) -> None:
        cases = [
            ("join the Lounge voice channel in Alpha on discord", "discord_join_voice",
             {"channel": "lounge", "server": "alpha"}),
            ("join the discord voice channel Lounge in Alpha", "discord_join_voice",
             {"channel": "lounge", "server": "alpha"}),
            ("join Alpha voice channel Lounge", "discord_join_voice",
             {"channel": "lounge", "server": "alpha"}),
            ("join a voice channel called Lounge in Alpha", "discord_join_voice",
             {"channel": "lounge", "server": "alpha"}),
            ("please join voice channel Lounge", "discord_join_voice",
             {"channel": "lounge", "server": ""}),
            ("join Lounge on discord", "discord_join_voice",
             {"channel": "lounge", "server": ""}),
            ("leave the discord voice call", "discord_leave_voice", {}),
            ("hang up on discord", "discord_leave_voice", {}),
            ("disconnect from discord voice call", "discord_leave_voice", {}),
            ("discord leave", "discord_leave_voice", {}),
            ("set discord call volume to 75%", "discord_volume",
             {"percent": 75, "target": "output"}),
            ("change the discord microphone volume to 60%", "discord_volume",
             {"percent": 60, "target": "input"}),
            ("discord mic volume to 45", "discord_volume",
             {"percent": 45, "target": "input"}),
            ("set mic volume on discord to 60 percent", "discord_volume",
             {"percent": 60, "target": "input"}),
            ("push to talk in discord", "discord_ptt", {"active": True}),
            ("hold push to talk in discord", "discord_ptt", {"active": True}),
            ("discord ptt", "discord_ptt", {"active": True}),
            ("release push to talk", "discord_ptt", {"active": False}),
            ("stop push to talk in discord", "discord_ptt", {"active": False}),
            ("discord end push to talk", "discord_ptt", {"active": False}),
            ("toggle my camera in discord", "discord_video", {}),
            ("camera on in discord", "discord_video", {}),
            ("discord toggle video", "discord_video", {}),
            ("toggle screenshare in discord", "discord_screenshare", {}),
            ("share my screen on discord", "discord_screenshare", {}),
            ("discord screenshare", "discord_screenshare", {}),
            ("play bruh on the discord soundboard", "discord_soundboard", {"sound": "bruh"}),
            ("play soundboard airhorn", "discord_soundboard", {"sound": "airhorn"}),
            ("play the sound airhorn on discord", "discord_soundboard", {"sound": "airhorn"}),
            ("discord soundboard airhorn", "discord_soundboard", {"sound": "airhorn"}),
            ("send a message to general on discord saying Hello World", "discord_send_message",
             {"channel": "general", "content": "Hello World"}),
            ("send a message to general in discord: Hello there", "discord_send_message",
             {"channel": "general", "content": "Hello there"}),
            ("send a discord message to general saying hi all", "discord_send_message",
             {"channel": "general", "content": "hi all"}),
            ("discord send a message to general saying hi all", "discord_send_message",
             {"channel": "general", "content": "hi all"}),
            ("discord send a message to general: hi all", "discord_send_message",
             {"channel": "general", "content": "hi all"}),
            ("send Hello everyone to general in discord", "discord_send_message",
             {"channel": "general", "content": "Hello everyone"}),
            ("read the last 10 messages from general on discord", "discord_read_messages",
             {"channel": "general", "limit": 10}),
            ("read messages from general on discord", "discord_read_messages",
             {"channel": "general"}),
            ("what's the latest messages in general on discord", "discord_read_messages",
             {"channel": "general"}),
            ("what are the latest messages in general on discord", "discord_read_messages",
             {"channel": "general"}),
            ("discord read last messages from general limit 7", "discord_read_messages",
             {"channel": "general", "limit": 7}),
            ("list discord servers", "discord_list_servers", {}),
            ("list my discord servers", "discord_list_servers", {}),
            ("what discord servers am i in", "discord_list_servers", {}),
            ("discord servers", "discord_list_servers", {}),
            ("list discord channels", "discord_list_channels", {"server": ""}),
            ("list the discord channels in Alpha", "discord_list_channels", {"server": "alpha"}),
            ("list channels in Alpha on discord", "discord_list_channels", {"server": "alpha"}),
            ("what channels are in Alpha on discord", "discord_list_channels", {"server": "alpha"}),
            ("discord channels in Alpha", "discord_list_channels", {"server": "alpha"}),
            ("create a discord invite for general", "discord_invite", {"channel": "general"}),
            ("make an invite to general on discord", "discord_invite", {"channel": "general"}),
            ("delete my last message in general on discord", "discord_delete_message",
             {"channel": "general"}),
            ("discord delete message in general", "discord_delete_message",
             {"channel": "general"}),
            ("create a text channel called events", "discord_create_channel",
             {"name": "events", "kind": "text", "server": ""}),
            ("create a text discord channel named events in Alpha on discord",
             "discord_create_channel", {"name": "events", "kind": "text", "server": "alpha"}),
            ("make a new voice channel called Gaming in Alpha", "discord_create_channel",
             {"name": "gaming", "kind": "voice", "server": "alpha"}),
            ("discord create voice channel Gaming", "discord_create_channel",
             {"name": "gaming", "kind": "voice", "server": ""}),
            ("discord status", "discord_status", {}),
            ("discord connection status", "discord_status", {}),
            ("is discord connected", "discord_status", {}),
            ("is discord running", "discord_status", {}),
        ]
        for phrase, intent, values in cases:
            got_intent, got_values = fast_actions.match_intent(phrase)
            self.assertEqual(
                (got_intent, got_values), (intent, values), f"phrase: {phrase}"
            )

    def test_stock_intents_are_preserved(self) -> None:
        stock = [
            ("unmute on discord", "discord_control", {"action": "unmute", "group": "mute"}),
            ("discord mute", "discord_control", {"action": "mute", "group": "mute"}),
            ("deafen on discord", "discord_control", {"action": "deafen", "group": "deafen"}),
            ("deafen in discord", "discord_control", {"action": "deafen", "group": "deafen"}),
            ("undeafen on discord", "discord_control", {"action": "undeafen", "group": "deafen"}),
            ("set volume to 50", "volume_set", {"percent": 50}),
            ("open discord", "open_app", {"app": "discord", "force": False}),
            ("click the mute button on discord", "screen_click",
             {"target": "mute button on discord", "force": False}),
        ]
        for phrase, intent, values in stock:
            self.assertEqual(
                fast_actions.match_intent(phrase), (intent, values), f"phrase: {phrase}"
            )
        self.assertEqual(fast_actions.match_intent("what is the weather"), ("", {}))

    def test_every_extended_intent_is_mapped_to_integrations(self) -> None:
        extended = {
            "discord_join_voice",
            "discord_leave_voice",
            "discord_volume",
            "discord_ptt",
            "discord_video",
            "discord_screenshare",
            "discord_soundboard",
            "discord_send_message",
            "discord_read_messages",
            "discord_list_servers",
            "discord_list_channels",
            "discord_invite",
            "discord_delete_message",
            "discord_status",
            "discord_create_channel",
        }
        self.assertEqual(len(extended), 15)
        for intent in extended | {"discord_control"}:
            self.assertEqual(access_control.intent_capability(intent), "integrations")
        allowed, refusal = access_control.intent_allowed(
            "discord_status", {"JARVIS_ACCESS_INTEGRATIONS": "0"}
        )
        self.assertFalse(allowed)
        self.assertIn("turned off", refusal)
        self.assertTrue(access_control.intent_allowed("discord_status", {})[0])


class HandlerDryRunTests(unittest.TestCase):
    def test_dry_run_previews_never_touch_integration(self) -> None:
        cases = [
            ("join the Lounge voice channel in Alpha on discord",
             "Dry run: join Discord voice channel #lounge in alpha."),
            ("join voice channel Lounge", "Dry run: join Discord voice channel #lounge."),
            ("leave the discord voice call", "Dry run: leave the current Discord voice call."),
            ("set discord call volume to 75%",
             "Dry run: set Discord output volume to 75%."),
            ("change the discord microphone volume to 60%",
             "Dry run: set Discord microphone volume to 60%."),
            ("push to talk in discord", "Dry run: activate Discord push-to-talk."),
            ("release push to talk", "Dry run: release Discord push-to-talk."),
            ("toggle my camera in discord", "Dry run: toggle your camera in Discord."),
            ("toggle screenshare in discord", "Dry run: toggle screen share in Discord."),
            ("play bruh on the discord soundboard",
             "Dry run: play bruh on the Discord soundboard."),
            ("send a message to general on discord saying Hello World",
             "Dry run: send a message to #general on Discord: Hello World"),
            ("read the last 10 messages from general on discord",
             "Dry run: read the last 10 messages from #general on Discord."),
            ("list discord servers", "Dry run: list the Discord servers the bot is in."),
            ("list discord channels in Alpha", "Dry run: list Discord channels in alpha."),
            ("list discord channels", "Dry run: list Discord channels."),
            ("create a discord invite for general",
             "Dry run: create a Discord invite for #general."),
            ("delete my last message in general on discord",
             "Dry run: delete my last message in #general on Discord."),
            ("create a text channel called events in Alpha",
             "Dry run: create a Discord text channel named events in alpha."),
            ("discord status", "Dry run: check Discord connection status."),
        ]
        with _FailIfCalled(*ALL_HANDLER_NAMES, fail=True):
            for phrase, expected in cases:
                result = fast_actions.handle(phrase, dry_run=True)
                self.assertTrue(result.handled, phrase)
                self.assertRegex(result.action, r"^discord_")
                self.assertNotEqual(result.action, "discord_control", phrase)
                self.assertEqual(result.response, expected, phrase)
                self.assertTrue(result.details.get("dry_run"), phrase)

    def test_dry_run_lets_confirmation_intents_through_without_prompt(self) -> None:
        # A dry run previews destructive actions instead of asking to confirm.
        with _FailIfCalled(*ALL_HANDLER_NAMES, fail=True):
            for phrase in (
                "leave the discord voice call",
                "delete my last message in general on discord",
                "create a text channel called events",
            ):
                result = fast_actions.handle(phrase, dry_run=True)
                self.assertTrue(result.handled)
                self.assertNotIn("needs_confirmation", result.details)
                self.assertIn("Dry run:", result.response)

    def test_volume_range_validation(self) -> None:
        with _FailIfCalled(*ALL_HANDLER_NAMES, fail=True):
            high = fast_actions.handle(
                "set discord call volume to 250", dry_run=True
            )
            low = fast_actions.handle("set discord call volume to 201", dry_run=True)
            zero = fast_actions.handle("set discord call volume to 0", dry_run=True)
            full = fast_actions.handle("set discord call volume to 200", dry_run=True)
        self.assertEqual(high.action, "discord_volume")
        self.assertFalse(high.ok)
        self.assertEqual(high.response, "Discord volume must be between 0 and 200.")
        self.assertEqual(high.details["percent"], 250)
        self.assertFalse(low.ok)
        self.assertTrue(zero.ok)
        self.assertEqual(zero.response, "Dry run: set Discord output volume to 0%.")
        self.assertTrue(full.ok)
        self.assertEqual(full.response, "Dry run: set Discord output volume to 200%.")

    def test_stock_discord_control_dry_run_through_handle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = make_home(tmp)
            with patch.dict(os.environ, {"OPENJARVIS_HOME": str(home)}):
                muted = fast_actions.handle("unmute on discord", dry_run=True)
                deafened = fast_actions.handle("discord deafen", dry_run=True)
                unmuted = fast_actions.handle("deafen in discord", dry_run=True)
        self.assertEqual(muted.action, "discord_control")
        self.assertTrue(muted.ok)
        self.assertEqual(muted.details["action"], "unmute")
        self.assertEqual(muted.details["group"], "mute")
        self.assertEqual(muted.details["hotkey"], "ctrl+shift+m")
        self.assertEqual(
            muted.response, "Dry run: focus Discord and toggle mute (CTRL + SHIFT + M)."
        )
        self.assertEqual(deafened.details["action"], "deafen")
        self.assertEqual(deafened.details["group"], "deafen")
        self.assertEqual(deafened.details["hotkey"], "ctrl+shift+d")
        self.assertEqual(
            deafened.response, "Dry run: focus Discord and toggle deafen (CTRL + SHIFT + D)."
        )
        self.assertEqual(unmuted.details["action"], "deafen")


class HandlerExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = make_home(
            self.tmp.name,
            discord_rpc_enabled=True,
            discord_client_id=FAKE_CLIENT_ID,
            discord_bot_enabled=True,
        )
        self._env = patch.dict(os.environ, {"OPENJARVIS_HOME": str(self.home)})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self.tmp.cleanup()

    def test_confirmation_prompts_cancel_and_approve(self) -> None:
        cases = [
            ("leave the discord voice call", "leave_voice",
             "Leave the current Discord voice call?"),
            ("delete my last message in general on discord", "delete_last_message",
             "Delete my last message in #general on Discord?"),
            ("create a text channel called events in Alpha", "create_channel",
             "Create a Discord text channel named events?"),
        ]
        for phrase, func_name, prompt in cases:
            # 1. No confirm callback and not confirmed -> ask first, do nothing.
            with _FailIfCalled(*ALL_HANDLER_NAMES, fail=True):
                ask = fast_actions.handle(phrase)
            self.assertTrue(ask.handled, phrase)
            self.assertFalse(ask.ok, phrase)
            self.assertEqual(ask.response, prompt, phrase)
            self.assertTrue(ask.details.get("needs_confirmation"), phrase)
            self.assertEqual(ask.details.get("prompt"), prompt, phrase)

            # 2. confirm callback returning False -> cancelled, do nothing.
            seen_prompts: list[str] = []

            def decline(question: str) -> bool:
                seen_prompts.append(question)
                return False

            with _FailIfCalled(*ALL_HANDLER_NAMES, fail=True):
                cancelled = fast_actions.handle(phrase, confirm=decline)
            self.assertEqual(seen_prompts, [prompt], phrase)
            self.assertFalse(cancelled.ok, phrase)
            self.assertEqual(cancelled.response, "Cancelled.", phrase)
            self.assertTrue(cancelled.details.get("cancelled"), phrase)

            # 3. confirm callback returning True -> executes.
            with _FailIfCalled(*ALL_HANDLER_NAMES, fail=False) as calls:
                approved = fast_actions.handle(phrase, confirm=lambda _q: True)
            self.assertTrue(approved.ok, phrase)
            self.assertEqual(approved.response, f"ok:{func_name}", phrase)
            self.assertEqual(calls.calls[0][0], func_name, phrase)

            # 4. confirmed=True skips the callback.
            called = []
            with _FailIfCalled(*ALL_HANDLER_NAMES, fail=False) as calls:
                forced = fast_actions.handle(
                    phrase, confirmed=True, confirm=lambda q: called.append(q) or False
                )
            self.assertTrue(forced.ok, phrase)
            self.assertEqual(called, [], phrase)
            self.assertEqual(calls.calls[0][0], func_name, phrase)

    def test_confirmation_arguments_reach_integration(self) -> None:
        calls: dict[str, tuple] = {}

        def make(name: str):
            def fake(*args, **kwargs):
                calls[name] = (args, kwargs)
                return {"ok": True, "message": f"done {name}"}

            return fake

        with patch.object(discord_integration, "leave_voice", make("leave_voice")), \
                patch.object(discord_integration, "delete_last_message", make("delete_last_message")), \
                patch.object(discord_integration, "create_channel", make("create_channel")):
            fast_actions.handle("leave the discord voice call", confirmed=True)
            fast_actions.handle("discord delete message in general", confirmed=True)
            fast_actions.handle(
                "make a new voice channel called Gaming in Alpha", confirmed=True
            )
        self.assertEqual(calls["leave_voice"], ((), {}))
        self.assertEqual(
            calls["delete_last_message"],
            (("general",), {"guild": ""}),
        )
        self.assertEqual(
            calls["create_channel"],
            (("gaming",), {"guild": "alpha", "kind": "voice"}),
        )

    def test_handler_dispatches_arguments_and_details(self) -> None:
        outcomes = {
            "join_voice": {
                "ok": True,
                "message": "Joined #Lounge.",
                "channel_id": "11",
                "channel_name": "Lounge",
                "guild_id": "1",
                "guild_name": "Alpha",
                "access_token": "SHOULD-NOT-LEAK",
            },
            "set_volume": {"ok": True, "message": "Volume set.", "volume": 75, "target": "output"},
            "push_to_talk": {"ok": True, "message": "PTT on.", "active": True},
            "toggle_video": {"ok": True, "message": "Camera toggled."},
            "toggle_screenshare": {"ok": True, "message": "Screen share toggled."},
            "play_soundboard": {
                "ok": True, "message": "Played Bruh.", "sound_id": "s1", "sound_name": "Bruh"
            },
            "send_message": {
                "ok": True, "message": "Sent.", "channel_id": "10", "channel_name": "general"
            },
            "read_messages": {
                "ok": True,
                "message": "Read.",
                "messages": [{"author": "alice", "content": "hi"}],
            },
            "list_servers": {
                "ok": True, "message": "Servers.", "guilds": [{"id": "1", "name": "Alpha"}]
            },
            "list_channels": {
                "ok": True,
                "message": "Channels.",
                "text_channels": ["general"],
                "voice_channels": ["Lounge"],
                "guild_id": "1",
                "guild_name": "Alpha",
            },
            "create_invite": {
                "ok": True, "message": "Invited.", "code": "abc", "url": "https://discord.gg/abc"
            },
            "create_channel": {
                "ok": True, "message": "Created.", "channel_id": "99", "name": "events"
            },
        }
        calls: list[tuple] = []

        def make_outcome(name: str, outcome: dict):
            def fake(*args, **kwargs):
                calls.append((name, args, kwargs))
                if name == "push_to_talk":
                    return {"ok": True, "message": "PTT.", "active": bool(args and args[0])}
                return dict(outcome)

            return fake

        patches = [
            patch.object(discord_integration, name, make_outcome(name, outcome))
            for name, outcome in outcomes.items()
        ]
        for patcher in patches:
            patcher.start()
        try:
            join = fast_actions.handle("join the Lounge voice channel in Alpha")
            volume = fast_actions.handle("set discord call volume to 75%")
            ptt_on = fast_actions.handle("push to talk in discord")
            ptt_off = fast_actions.handle("release push to talk")
            video = fast_actions.handle("toggle my camera in discord")
            share = fast_actions.handle("share my screen on discord")
            sound = fast_actions.handle("play bruh on the discord soundboard")
            sent = fast_actions.handle(
                "send a message to general on discord saying Hello World"
            )
            read = fast_actions.handle("read the last 10 messages from general on discord")
            servers = fast_actions.handle("list discord servers")
            channels = fast_actions.handle("list discord channels in Alpha")
            invite = fast_actions.handle("create a discord invite for general")
            created = fast_actions.handle(
                "create a text channel called events in Alpha", confirmed=True
            )
        finally:
            for patcher in patches:
                patcher.stop()

        by_name = {name: (args, kwargs) for name, args, kwargs in calls}
        self.assertEqual(by_name["join_voice"], (("alpha", "lounge"), {}))
        self.assertEqual(by_name["set_volume"], ((75,), {"target": "output"}))
        self.assertEqual(by_name["push_to_talk"], ((False,), {}))
        self.assertEqual(by_name["toggle_video"], ((), {}))
        self.assertEqual(by_name["toggle_screenshare"], ((), {}))
        self.assertEqual(by_name["play_soundboard"], (("bruh",), {"guild": ""}))
        self.assertEqual(by_name["send_message"], (("general", "Hello World"), {"guild": ""}))
        self.assertEqual(by_name["read_messages"], (("general",), {"guild": "", "limit": 10}))
        self.assertEqual(by_name["list_servers"], ((), {}))
        self.assertEqual(by_name["list_channels"], (("alpha",), {}))
        self.assertEqual(by_name["create_invite"], (("general",), {"guild": ""}))
        self.assertEqual(
            by_name["create_channel"], (("events",), {"guild": "alpha", "kind": "text"})
        )
        # push_to_talk was called twice (on then off).
        self.assertEqual(
            [args for name, args, _kw in calls if name == "push_to_talk"],
            [(True,), (False,)],
        )

        # Details: dry_run False, parsed values, whitelisted outcome keys, no leaks.
        self.assertTrue(join.ok)
        self.assertEqual(join.response, "Joined #Lounge.")
        self.assertEqual(join.details["dry_run"], False)
        self.assertEqual(join.details["channel"], "lounge")
        self.assertEqual(join.details["server"], "alpha")
        self.assertEqual(join.details["channel_id"], "11")
        self.assertEqual(join.details["guild_name"], "Alpha")
        self.assertNotIn("access_token", join.details)
        self.assertNotIn("SHOULD-NOT-LEAK", json.dumps(join.details))

        self.assertEqual(volume.details["percent"], 75)
        self.assertEqual(volume.details["volume"], 75)
        self.assertEqual(volume.details["target"], "output")
        self.assertEqual(volume.details["dry_run"], False)
        self.assertEqual(ptt_on.details["active"], True)
        self.assertEqual(ptt_off.details["active"], False)
        self.assertEqual(video.response, "Camera toggled.")
        self.assertEqual(share.response, "Screen share toggled.")
        self.assertEqual(sound.details["sound"], "bruh")
        self.assertEqual(sound.details["sound_id"], "s1")
        self.assertEqual(sound.details["sound_name"], "Bruh")
        self.assertEqual(sent.details["channel"], "general")
        self.assertEqual(sent.details["channel_id"], "10")
        self.assertEqual(read.details["limit"], 10)
        self.assertEqual(read.details["messages"], [{"author": "alice", "content": "hi"}])
        self.assertEqual(servers.details["guilds"], [{"id": "1", "name": "Alpha"}])
        self.assertEqual(channels.details["text_channels"], ["general"])
        self.assertEqual(channels.details["voice_channels"], ["Lounge"])
        self.assertEqual(channels.details["server"], "alpha")
        self.assertEqual(invite.details["url"], "https://discord.gg/abc")
        self.assertEqual(invite.details["code"], "abc")
        self.assertEqual(created.details["name"], "events")
        self.assertEqual(created.details["kind"], "text")
        self.assertEqual(created.details["server"], "alpha")
        self.assertEqual(created.details["channel_id"], "99")

    def test_handler_exception_redaction(self) -> None:
        store_bot_token(self.home)
        store_tokens(self.home)
        with patch.object(
            discord_integration,
            "join_voice",
            side_effect=RuntimeError(
                f"exploded {FAKE_BOT_TOKEN} and {FAKE_ACCESS}"
            ),
        ):
            result = fast_actions.handle("join voice channel Lounge")
        self.assertTrue(result.handled)
        self.assertFalse(result.ok)
        self.assertTrue(result.response.startswith("Discord control failed: "))
        self.assertIn("[redacted]", result.response)
        self.assertNotIn(FAKE_BOT_TOKEN, result.response)
        self.assertNotIn(FAKE_ACCESS, result.response)

    def test_status_variants(self) -> None:
        with patch.object(discord_integration, "rpc_status") as status:
            status.return_value = {"enabled": False}
            disabled = fast_actions.handle("discord status")
            status.return_value = {"enabled": True, "rpc_enabled": False}
            rpc_off = fast_actions.handle("discord status")
            status.return_value = {
                "enabled": True,
                "rpc_enabled": True,
                "ready": True,
                "user": {"username": "Tester", "global_name": "Tester Global"},
                "service_running": True,
                "tokens_present": True,
                "client_id_set": True,
                "bot_enabled": False,
                "bot_token_set": False,
                "last_error": "",
            }
            ready = fast_actions.handle("discord status")
            status.return_value = {
                "enabled": True,
                "rpc_enabled": True,
                "ready": True,
                "user": {"global_name": "GlobalName"},
            }
            ready_global = fast_actions.handle("discord status")
            status.return_value = {"enabled": True, "rpc_enabled": True, "ready": True}
            ready_anon = fast_actions.handle("discord status")
            status.return_value = {
                "enabled": True,
                "rpc_enabled": True,
                "ready": False,
                "service_running": True,
                "last_error": "handshake timed out",
            }
            not_ready_reason = fast_actions.handle("discord status")
            status.return_value = {
                "enabled": True, "rpc_enabled": True, "ready": False, "service_running": True
            }
            not_ready = fast_actions.handle("discord status")
            status.return_value = {
                "enabled": True,
                "rpc_enabled": True,
                "ready": False,
                "service_running": False,
                "tokens_present": True,
            }
            authorized = fast_actions.handle("discord status")
            status.return_value = {"enabled": True, "rpc_enabled": True, "ready": False}
            never = fast_actions.handle("discord status")

        self.assertFalse(disabled.ok)
        self.assertEqual(
            disabled.response,
            "Discord commands are turned off in Jarvis Pilot Settings under Integrations.",
        )
        self.assertFalse(rpc_off.ok)
        self.assertEqual(
            rpc_off.response,
            "Discord hotkey control is on. Full RPC control is not connected; "
            "add a Client ID and click Connect Discord in Settings.",
        )
        self.assertTrue(ready.ok)
        self.assertTrue(ready.details["ready"])
        self.assertTrue(ready.details["enabled"])
        self.assertTrue(ready.details["rpc_enabled"])
        self.assertTrue(ready.details["tokens_present"])
        self.assertTrue(ready.details["service_running"])
        self.assertEqual(ready.response, "Discord RPC is connected as Tester.")
        self.assertEqual(ready_global.response, "Discord RPC is connected as GlobalName.")
        self.assertEqual(ready_anon.response, "Discord RPC is connected.")
        self.assertFalse(not_ready_reason.ok)
        self.assertEqual(
            not_ready_reason.response,
            "Discord RPC is running but not ready: handshake timed out",
        )
        self.assertEqual(not_ready.response, "Discord RPC is running but not ready.")
        self.assertFalse(authorized.ok)
        self.assertEqual(
            authorized.response,
            "Discord RPC is authorized but the bridge isn't running. "
            "Restart Jarvis or click Connect Discord in Settings.",
        )
        self.assertFalse(never.ok)
        self.assertEqual(
            never.response,
            "Discord RPC isn't connected. Add a Client ID and click Connect Discord in Settings.",
        )

    def test_unknown_extended_intent(self) -> None:
        result = fast_actions._handle_discord_extended(
            "discord_unknown", {}, dry_run=False, confirm=None, confirmed=False
        )
        self.assertEqual(result.response, "Unsupported Discord action.")
        self.assertFalse(result.ok)

    def test_access_switch_blocks_extended_and_stock_discord(self) -> None:
        blocked_env = {"OPENJARVIS_HOME": str(self.home), "JARVIS_ACCESS_INTEGRATIONS": "0"}
        with patch.dict(os.environ, blocked_env), \
                _FailIfCalled(*ALL_HANDLER_NAMES, fail=True) as calls:
            for phrase, kwargs in (
                ("discord status", {}),
                ("leave the discord voice call", {"confirmed": True}),
                ("send a message to general on discord saying hi", {}),
            ):
                result = fast_actions.handle(phrase, **kwargs)
                self.assertTrue(result.handled, phrase)
                self.assertFalse(result.ok, phrase)
                self.assertEqual(
                    result.response,
                    "Integration commands (Spotify, Discord, IDEs) is turned off "
                    "in Jarvis Pilot Settings under Access.",
                )
                self.assertTrue(result.details.get("blocked"), phrase)
                self.assertTrue(result.details.get("access_disabled"), phrase)
        self.assertEqual(calls.calls, [])

        # With the switch back on, status works again.
        with patch.object(
            discord_integration, "rpc_status", return_value={"enabled": False}
        ):
            result = fast_actions.handle("discord status")
        self.assertTrue(result.handled)
        self.assertIn("turned off in Jarvis Pilot Settings under Integrations", result.response)


# ---------------------------------------------------------------------------
# persistent RPC broker
# ---------------------------------------------------------------------------


class FakeDiscordPool:
    """Transport factory that builds a fresh scripted peer per connection."""

    def __init__(self, configure=None) -> None:
        self.peers: list[FakeDiscord] = []
        self.lock = threading.Lock()
        self.configure = configure

    def __call__(self) -> SocketTransport:
        peer = FakeDiscord()
        if self.configure is not None:
            self.configure(peer)
        with self.lock:
            self.peers.append(peer)
        return SocketTransport(peer.conn)

    def close(self) -> None:
        with self.lock:
            peers = list(self.peers)
        for peer in peers:
            try:
                peer.close()
            except Exception:
                pass


def _std_responses(peer: FakeDiscord) -> None:
    peer.responses.update(
        {
            "GET_VOICE_SETTINGS": {"mute": False, "deaf": False},
            "GET_SELECTED_VOICE_CHANNEL": None,
            "GET_GUILDS": [{"id": "1", "name": "Alpha"}],
        }
    )


class BrokerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = make_home(
            self.root / "main",
            discord_rpc_enabled=True,
            discord_client_id=FAKE_CLIENT_ID,
        )
        store_tokens(self.home)
        self._peers: list[FakeDiscord] = []
        self._pools: list[FakeDiscordPool] = []
        self._brokers: list[DiscordBroker] = []

    def tearDown(self) -> None:
        for broker in self._brokers:
            try:
                broker.stop(timeout=2.0)
            except Exception:
                pass
        for pool in self._pools:
            pool.close()
        for peer in self._peers:
            try:
                peer.close()
            except Exception:
                pass
        self.tmp.cleanup()

    def _fake(self, handler=None) -> FakeDiscord:
        peer = FakeDiscord(handler=handler)
        self._peers.append(peer)
        return peer

    def _broker(self, factory, home=None, **kwargs) -> DiscordBroker:
        broker = DiscordBroker(home or self.home, transport_factory=factory, **kwargs)
        self._brokers.append(broker)
        return broker

    def _pool(self, configure=_std_responses) -> FakeDiscordPool:
        pool = FakeDiscordPool(configure)
        self._pools.append(pool)
        return pool

    def test_connects_authenticates_subscribes_and_caches(self) -> None:
        peer = self._fake()
        peer.responses.update(
            {
                "GET_VOICE_SETTINGS": {"mute": False, "deaf": False, "volume": 100},
                "GET_SELECTED_VOICE_CHANNEL": None,
                "GET_GUILDS": [{"id": "1", "name": "Alpha"}],
                "SET_VOICE_SETTINGS": {"mute": True},
                "GET_CHANNELS": {"channels": [{"id": "10", "name": "general"}]},
            }
        )
        broker = self._broker(lambda: SocketTransport(peer.conn))
        self.assertFalse(broker.status()["ready"])
        broker.start()
        self.assertTrue(wait_for(lambda: broker.status()["ready"]), broker.status())
        self.assertTrue(
            wait_for(lambda: broker.status()["voice_settings"] is not None),
            broker.status(),
        )

        handshake = [
            payload
            for opcode, payload in list(peer.received)
            if opcode == OP_HANDSHAKE and isinstance(payload, dict)
        ]
        self.assertEqual(
            handshake, [{"v": 1, "client_id": FAKE_CLIENT_ID}]
        )
        auth = peer.commands("AUTHENTICATE")
        self.assertEqual([frame["args"] for frame in auth], [{"access_token": FAKE_ACCESS}])
        self.assertTrue(
            wait_for(lambda: len(peer.commands("SUBSCRIBE")) >= 3), "no subscriptions sent"
        )
        subs = sorted(frame.get("evt") for frame in peer.commands("SUBSCRIBE"))
        self.assertEqual(
            subs,
            ["VOICE_CHANNEL_SELECT", "VOICE_CONNECTION_STATUS", "VOICE_SETTINGS_UPDATE"],
        )

        status = broker.status()
        self.assertEqual(status["service"], SERVICE_NAME)
        self.assertEqual(status["pid"], os.getpid())
        self.assertTrue(status["connected"])
        self.assertTrue(status["authenticated"])
        self.assertTrue(status["ready"])
        self.assertEqual(
            status["user"],
            {
                "id": "424242424242424242",
                "username": "tester",
                "global_name": "Tester",
            },
        )
        self.assertEqual(status["voice_settings"], {"mute": False, "deaf": False, "volume": 100})
        self.assertEqual(status["last_error"], "")
        self.assertIsNotNone(status["started_at"])
        self.assertEqual(
            broker.config_summary(),
            {
                "discord_enabled": True,
                "rpc_enabled": True,
                "client_id_set": True,
                "tokens_present": True,
            },
        )

        self.assertEqual(broker.execute("get_guilds"), [{"id": "1", "name": "Alpha"}])
        self.assertEqual(
            broker.execute("GET_CHANNELS", {"guild_id": "1"}),
            {"channels": [{"id": "10", "name": "general"}]},
        )
        self.assertEqual(peer.commands("GET_CHANNELS")[-1]["args"], {"guild_id": "1"})

        self.assertEqual(broker.execute("SET_VOICE_SETTINGS", {"mute": True}), {"mute": True})
        self.assertEqual(
            broker.status()["voice_settings"], {"mute": True, "deaf": False, "volume": 100}
        )
        self.assertEqual(broker.execute("GET_VOICE_SETTINGS")["mute"], False)

        # SET_VOICE_SETTINGS with no data merges the requested args into the cache.
        peer.responses["SET_VOICE_SETTINGS"] = None
        self.assertIsNone(broker.execute("SET_VOICE_SETTINGS", {"deaf": True}))
        self.assertEqual(
            broker.status()["voice_settings"],
            {"mute": False, "deaf": True, "volume": 100},
        )

        with self.assertRaises(ValueError):
            broker.execute("NOT_A_COMMAND")

        broker.stop()
        self.assertTrue(broker.stopping)
        with self.assertRaises(DiscordServiceUnavailable) as ctx:
            broker.request("GET_GUILDS")
        self.assertEqual(str(ctx.exception), "The Discord bridge is stopping.")
        stopped = broker.status()
        self.assertFalse(stopped["connected"])
        self.assertFalse(stopped["authenticated"])
        self.assertFalse(stopped["ready"])
        self.assertIsNone(stopped["user"])

    def test_rpc_errors_and_force_retry(self) -> None:
        select_calls = {"n": 0}

        def select_spec(payload):
            select_calls["n"] += 1
            if select_calls["n"] == 1:
                return ("ERROR", {"code": 5003, "message": "Voice channel switch requires force"})
            return {"id": payload["args"].get("channel_id"), "name": "Lounge"}

        peer = self._fake()
        _std_responses(peer)
        peer.responses["GET_CHANNELS"] = ("ERROR", {"code": 4005, "message": "Unknown Channel"})
        peer.responses["SELECT_VOICE_CHANNEL"] = select_spec
        broker = self._broker(lambda: SocketTransport(peer.conn))
        broker.start()
        self.assertTrue(wait_for(lambda: broker.status()["ready"]))

        with self.assertRaises(DiscordRPCError) as ctx:
            broker.execute("GET_CHANNELS", {"guild_id": "1"})
        self.assertEqual((ctx.exception.code, ctx.exception.name), (4005, "INVALID_CHANNEL"))
        self.assertEqual(str(ctx.exception), "Unknown Channel")

        data = broker.execute("SELECT_VOICE_CHANNEL", {"channel_id": "123456789012345678"})
        self.assertEqual(data, {"id": "123456789012345678", "name": "Lounge"})
        selects = peer.commands("SELECT_VOICE_CHANNEL")
        self.assertEqual(len(selects), 2)
        self.assertEqual(
            selects[0]["args"],
            {
                "channel_id": "123456789012345678",
                "timeout": 15,
                "force": False,
                "navigate": False,
            },
        )
        self.assertEqual(
            selects[1]["args"],
            {
                "channel_id": "123456789012345678",
                "timeout": 15,
                "force": True,
                "navigate": False,
            },
        )
        self.assertEqual(
            broker.status()["selected_channel"],
            {"id": "123456789012345678", "name": "Lounge"},
        )

        # Explicit force=True disables the automatic retry.
        peer.responses["SELECT_VOICE_CHANNEL"] = ("ERROR", {"code": 5003, "message": "force required"})
        before = len(peer.commands("SELECT_VOICE_CHANNEL"))
        with self.assertRaises(DiscordRPCError) as ctx:
            broker.execute("SELECT_VOICE_CHANNEL", {"channel_id": "2", "force": True})
        self.assertEqual(ctx.exception.code, 5003)
        self.assertEqual(len(peer.commands("SELECT_VOICE_CHANNEL")), before + 1)

        # Leaving voice hides GET_SELECTED_VOICE_CHANNEL's None into the cache.
        peer.responses["GET_SELECTED_VOICE_CHANNEL"] = {"id": "11", "name": "Lounge"}
        self.assertEqual(
            broker.execute("GET_SELECTED_VOICE_CHANNEL"), {"id": "11", "name": "Lounge"}
        )
        self.assertEqual(
            broker.status()["selected_channel"], {"id": "11", "name": "Lounge"}
        )
        peer.responses["GET_SELECTED_VOICE_CHANNEL"] = None
        self.assertIsNone(broker.execute("GET_SELECTED_VOICE_CHANNEL"))
        self.assertIsNone(broker.status()["selected_channel"])

    def test_authorize_before_auth_and_command_gating(self) -> None:
        home = make_home(
            self.root / "noauth",
            discord_rpc_enabled=True,
            discord_client_id=FAKE_CLIENT_ID,
        )
        peer = self._fake()
        peer.responses["AUTHORIZE"] = {"code": "OAUTH-CODE-123"}
        broker = self._broker(lambda: SocketTransport(peer.conn), home=home)
        broker.start()

        def ready_to_send() -> bool:
            return any(op == OP_HANDSHAKE for op, _p in list(peer.received))

        self.assertTrue(wait_for(ready_to_send))
        # No tokens -> never tries AUTHENTICATE.
        self.assertTrue(wait_for(lambda: broker.status()["connected"]))
        self.assertFalse(broker.status()["authenticated"])
        self.assertFalse(broker.status()["ready"])
        self.assertEqual(peer.commands("AUTHENTICATE"), [])

        with self.assertRaises(DiscordServiceUnavailable) as ctx:
            broker.execute("GET_GUILDS")
        self.assertEqual(
            str(ctx.exception),
            "Discord is not connected yet. Open Jarvis Pilot Settings under "
            "Integrations and click Connect Discord.",
        )

        result = broker.execute(
            "AUTHORIZE",
            {
                "client_id": FAKE_CLIENT_ID,
                "scopes": ["rpc", "rpc.voice.read"],
                "code_challenge": "CHALLENGE",
                "code_challenge_method": "S256",
                "state": "state-1",
                "prompt": "consent",
                "timeout": 30,
                "extra": "ignored",
            },
        )
        self.assertEqual(result, {"code": "OAUTH-CODE-123"})
        frames = peer.commands("AUTHORIZE")
        self.assertEqual(len(frames), 1)
        self.assertEqual(
            frames[0]["args"],
            {
                "client_id": FAKE_CLIENT_ID,
                "scopes": ["rpc", "rpc.voice.read"],
                "response_type": "code",
                "code_challenge": "CHALLENGE",
                "code_challenge_method": "S256",
                "state": "state-1",
                "prompt": "consent",
            },
        )
        # Over IPC, redirect_uri is refused by Discord; never send it.
        self.assertNotIn("redirect_uri", frames[0]["args"])
        self.assertEqual(frames[0]["args"]["response_type"], "code")

        # Scopes provided as a plain string pass through unchanged.
        peer.responses["AUTHORIZE"] = {}
        with self.assertRaises(DiscordRPCError) as ctx:
            broker.execute("AUTHORIZE", {"client_id": FAKE_CLIENT_ID, "scopes": "rpc"})
        self.assertEqual(str(ctx.exception), "Discord did not return an authorization code.")
        frames = peer.commands("AUTHORIZE")
        self.assertEqual(
            frames[-1]["args"],
            {
                "client_id": FAKE_CLIENT_ID,
                "scopes": "rpc",
                "response_type": "code",
            },
        )
        # Still unauthenticated -> normal commands remain blocked.
        with self.assertRaises(DiscordServiceUnavailable):
            broker.execute("GET_GUILDS")

    def test_token_refresh_reauth(self) -> None:
        home = make_home(
            self.root / "refresh",
            discord_rpc_enabled=True,
            discord_client_id=FAKE_CLIENT_ID,
        )
        store_tokens(home, expires_at=time.time() + 100)
        peer = self._fake()
        _std_responses(peer)
        calls: list[tuple] = []

        def fake_ensure(home_arg=None, *, force_refresh=False, timeout=6.0):
            calls.append((Path(home_arg) if home_arg is not None else None, bool(force_refresh), float(timeout)))
            if not force_refresh:
                return FAKE_ACCESS
            if sum(1 for _h, forced, _t in calls if forced) == 1:
                raise discord_integration.OAuthFlowError("token endpoint said no")
            return "FRESH-TOKEN"

        broker = self._broker(lambda: SocketTransport(peer.conn), home=home)
        with patch.object(discord_integration, "ensure_access_token", side_effect=fake_ensure):
            broker.start()
            try:
                self.assertTrue(wait_for(lambda: broker.status()["ready"]))
                self.assertEqual(calls[0], (home, False, 10.0))
                self.assertEqual(len(peer.commands("AUTHENTICATE")), 1)

                broker.reload()
                self.assertTrue(
                    wait_for(lambda: broker.status()["last_error"] == "token endpoint said no"),
                    broker.status(),
                )
                status = broker.status()
                self.assertTrue(status["authenticated"], "refresh failure must not log out")
                self.assertTrue(status["ready"])
                self.assertEqual(len(peer.commands("AUTHENTICATE")), 1)
                self.assertEqual(
                    [c for c in calls if c[1]], [(home, True, 10.0)]
                )

                broker.reload()
                self.assertTrue(
                    wait_for(
                        lambda: len(peer.commands("AUTHENTICATE")) == 2
                        and broker.status()["last_error"] == ""
                    ),
                    broker.status(),
                )
                tokens = [frame["args"]["access_token"] for frame in peer.commands("AUTHENTICATE")]
                self.assertEqual(tokens, [FAKE_ACCESS, "FRESH-TOKEN"])
                self.assertTrue(broker.status()["ready"])
                self.assertEqual(
                    [c for c in calls if c[1]],
                    [(home, True, 10.0), (home, True, 10.0)],
                )
            finally:
                broker.stop()

    def test_auth_failure_redacts_tokens_and_stays_disconnected(self) -> None:
        home = make_home(
            self.root / "authfail",
            discord_rpc_enabled=True,
            discord_client_id=FAKE_CLIENT_ID,
        )
        store_tokens(home)
        peer = self._fake()
        _std_responses(peer)

        def fail_ensure(home_arg=None, **kwargs):
            raise discord_integration.OAuthFlowError(
                f"refresh rejected for {FAKE_REFRESH} and {FAKE_ACCESS}"
            )

        broker = self._broker(lambda: SocketTransport(peer.conn), home=home)
        with patch.object(discord_integration, "ensure_access_token", side_effect=fail_ensure):
            broker.start()
            try:
                self.assertTrue(wait_for(lambda: broker.status()["last_error"] != ""))
                time.sleep(0.3)
                status = broker.status()
                self.assertEqual(
                    status["last_error"],
                    "refresh rejected for [redacted] and [redacted]",
                )
                self.assertTrue(status["connected"])
                self.assertFalse(status["authenticated"])
                self.assertFalse(status["ready"])
                self.assertEqual(peer.commands("AUTHENTICATE"), [])
            finally:
                broker.stop()

    def test_post_auth_failures_are_tolerated(self) -> None:
        peer = self._fake()
        peer.responses.update(
            {
                "SUBSCRIBE": ("ERROR", {"code": 4006, "message": "no subscribe"}),
                "GET_VOICE_SETTINGS": ("ERROR", {"code": 4005, "message": "nope"}),
                "GET_SELECTED_VOICE_CHANNEL": ("ERROR", {"code": 4005, "message": "nope"}),
                "GET_GUILDS": [{"id": "1", "name": "Alpha"}],
            }
        )
        broker = self._broker(lambda: SocketTransport(peer.conn))
        broker.start()
        self.assertTrue(wait_for(lambda: broker.status()["ready"]))
        self.assertTrue(wait_for(lambda: len(peer.commands("SUBSCRIBE")) >= 3))
        self.assertTrue(wait_for(lambda: len(peer.commands("GET_SELECTED_VOICE_CHANNEL")) >= 1))
        self.assertEqual(broker.execute("GET_GUILDS"), [{"id": "1", "name": "Alpha"}])
        self.assertIsNone(broker.status()["voice_settings"])
        self.assertEqual(broker.status()["last_error"], "")

    def test_unsolicited_events_ping_pong_and_close_frame(self) -> None:
        peer = self._fake()
        _std_responses(peer)
        peer.responses["GET_VOICE_SETTINGS"] = {"mute": False, "deaf": False}
        broker = self._broker(lambda: SocketTransport(peer.conn))
        broker.start()
        self.assertTrue(wait_for(lambda: broker.status()["ready"]))
        self.assertTrue(wait_for(lambda: broker.status()["voice_settings"] is not None))

        peer.send_frame(OP_PING, {"n": 9})
        self.assertTrue(
            wait_for(lambda: any(op == OP_PONG and payload == {"n": 9} for op, payload in list(peer.received))),
            "broker did not answer PING with PONG",
        )

        peer.send_frame(
            OP_FRAME,
            {"evt": "VOICE_SETTINGS_UPDATE", "data": {"deaf": True, "volume": 55}},
        )
        self.assertTrue(
            wait_for(lambda: (broker.status()["voice_settings"] or {}).get("deaf") is True)
        )
        status = broker.status()
        self.assertEqual(status["voice_settings"], {"mute": False, "deaf": True, "volume": 55})
        self.assertIsNotNone(status["last_event_at"])

        peer.send_frame(
            OP_FRAME,
            {"evt": "VOICE_CHANNEL_SELECT", "data": {"id": "11", "name": "Lounge"}},
        )
        self.assertTrue(
            wait_for(lambda: broker.status()["selected_channel"] == {"id": "11", "name": "Lounge"})
        )
        peer.send_frame(
            OP_FRAME,
            {"evt": "VOICE_CONNECTION_STATUS", "data": {"state": "CONNECTED"}},
        )
        self.assertTrue(
            wait_for(lambda: broker.status()["connection"] == {"state": "CONNECTED"})
        )
        # Unknown events are ignored without breaking the connection.
        peer.send_frame(OP_FRAME, {"evt": "SOMETHING_ELSE", "data": 1})
        peer.send_frame(OP_FRAME, {"nonce": "unknown-nonce", "evt": "ERROR", "data": {"code": 4000}})
        self.assertEqual(broker.execute("GET_GUILDS"), [{"id": "1", "name": "Alpha"}])

        peer.send_frame(OP_CLOSE, {"code": 4000, "message": "Disconnected by Discord"})
        self.assertTrue(wait_for(lambda: not broker.status()["connected"], timeout=3.0))
        self.assertIn("Disconnected by Discord", broker.status()["last_error"])
        self.assertFalse(broker.status()["ready"])

    def test_disconnect_fails_pending_request(self) -> None:
        peer = self._fake()
        gate = threading.Event()

        def hang(_payload):
            gate.wait(6.0)
            return [{"id": "1", "name": "Late"}]

        peer.responses.update(
            {
                "GET_VOICE_SETTINGS": {"mute": False},
                "GET_SELECTED_VOICE_CHANNEL": None,
                "GET_GUILDS": hang,
            }
        )
        broker = self._broker(lambda: SocketTransport(peer.conn))
        broker.start()
        self.assertTrue(wait_for(lambda: broker.status()["ready"]))
        outcome: dict = {}

        def worker() -> None:
            try:
                outcome["value"] = broker.request("GET_GUILDS", timeout=10.0)
            except BaseException as exc:  # noqa: BLE001 - recorded for assertions
                outcome["error"] = exc

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        self.assertTrue(wait_for(lambda: len(peer.commands("GET_GUILDS")) == 1))
        peer.server.shutdown(socket.SHUT_RDWR)
        self.assertTrue(wait_for(lambda: "error" in outcome, timeout=3.0), "pending request hung")
        self.assertIsInstance(outcome["error"], DiscordServiceUnavailable)
        self.assertNotIn("in time", str(outcome["error"]))
        self.assertTrue(wait_for(lambda: not broker.status()["connected"], timeout=3.0))
        self.assertTrue(broker.status()["last_error"])
        gate.set()
        thread.join(timeout=2.0)

    def test_reconnects_on_config_change_and_handles_disable(self) -> None:
        pool = self._pool()
        broker = self._broker(pool)
        broker.start()
        self.assertTrue(wait_for(lambda: broker.status()["ready"]))
        self.assertEqual(len(pool.peers), 1)

        # Changing the Client ID drops the connection and reconnects at once.
        for peer in pool.peers:
            peer.responses["GET_GUILDS"] = [{"id": "1", "name": "Alpha"}]
        write_json(
            self.home / "integrations.json",
            {
                "discord_enabled": True,
                "discord_rpc_enabled": True,
                "discord_client_id": "223456789012345678",
                "discord_bot_enabled": False,
                "discord_default_guild": "",
            },
        )
        self.assertTrue(wait_for(lambda: len(pool.peers) == 2, timeout=5.0), "did not reconnect")
        self.assertTrue(wait_for(lambda: broker.status()["ready"], timeout=5.0))
        handshakes = [
            payload
            for opcode, payload in list(pool.peers[1].received)
            if opcode == OP_HANDSHAKE
        ]
        self.assertEqual(handshakes[0]["client_id"], "223456789012345678")
        self.assertEqual(broker.execute("GET_GUILDS"), [{"id": "1", "name": "Alpha"}])

        # Turning RPC off closes the connection and rejects further commands.
        write_json(
            self.home / "integrations.json",
            {
                "discord_enabled": True,
                "discord_rpc_enabled": False,
                "discord_client_id": "223456789012345678",
                "discord_bot_enabled": False,
                "discord_default_guild": "",
            },
        )
        self.assertTrue(
            wait_for(lambda: not broker.status()["connected"], timeout=5.0),
            broker.status(),
        )
        self.assertFalse(broker.status()["ready"])
        with self.assertRaises(DiscordServiceUnavailable) as ctx:
            broker.execute("GET_GUILDS")
        self.assertEqual(
            str(ctx.exception),
            "Discord RPC control is turned off in Jarvis Pilot Settings.",
        )
        self.assertEqual(len(pool.peers), 2, "must not reconnect while disabled")

    def test_exit_when_unconfigured(self) -> None:
        home = make_home(
            self.root / "unconfigured",
            discord_rpc_enabled=False,
            discord_client_id="",
        )
        broker = self._broker(None, home=home, exit_when_unconfigured=True)
        started = time.monotonic()
        broker.start()
        with self.assertRaises(DiscordServiceUnavailable) as ctx:
            broker.request("GET_GUILDS", timeout=1.0)
        self.assertEqual(
            str(ctx.exception),
            "Discord RPC control is turned off in Jarvis Pilot Settings.",
        )
        self.assertTrue(
            wait_for(lambda: not broker._thread.is_alive(), timeout=9.0),
            "broker did not exit after staying unconfigured",
        )
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 5.5)
        self.assertLess(elapsed, 9.0)


# ---------------------------------------------------------------------------
# loopback HTTP bridge + module helpers
# ---------------------------------------------------------------------------


class FakeBroker:
    """Duck-typed stand-in for DiscordBroker used by LoopbackRpcServer tests."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.calls: list[tuple[str, dict]] = []
        self.result = None
        self.error: BaseException | None = None
        self.reloads = 0
        self.stops = 0
        self.status_payload = {
            "service": SERVICE_NAME,
            "pid": os.getpid(),
            "ready": False,
            "connected": False,
            "authenticated": False,
            "user": None,
            "voice_settings": None,
            "selected_channel": None,
            "connection": None,
            "last_error": "",
            "last_event_at": None,
            "started_at": 0.0,
        }
        self.config_payload = {
            "discord_enabled": True,
            "rpc_enabled": True,
            "client_id_set": True,
            "tokens_present": True,
        }

    def status(self):
        return dict(self.status_payload)

    def config_summary(self):
        return dict(self.config_payload)

    def execute(self, cmd, args=None):
        self.calls.append((cmd, dict(args or {})))
        if self.error is not None:
            raise self.error
        if callable(self.result):
            return self.result(cmd, args or {})
        return self.result

    def reload(self):
        self.reloads += 1

    def stop(self, timeout=3.0):
        self.stops += 1

    def _safe_error(self, exc):
        return DiscordBroker._safe_error(self, exc)  # type: ignore[arg-type]


class FakeProcess:
    def __init__(self, returncode=None) -> None:
        self.returncode = returncode
        self.polls = 0

    def poll(self):
        self.polls += 1
        return self.returncode


class ServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = make_home(
            self.root / "home",
            discord_rpc_enabled=True,
            discord_client_id=FAKE_CLIENT_ID,
        )
        store_tokens(self.home)
        store_bot_token(self.home)
        self._houses: list[tuple[LoopbackRpcServer, threading.Thread]] = []

    def tearDown(self) -> None:
        for server, thread in self._houses:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
            thread.join(timeout=3.0)
        logger = logging.getLogger("jarvis-discord-rpc")
        for handler in [h for h in logger.handlers if getattr(h, "_jarvis_discord", False)]:
            logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass
        self.tmp.cleanup()

    # -- harness -----------------------------------------------------------

    def _start_server(self, token: str = "secret-token-123"):
        broker = FakeBroker(self.home)
        server = LoopbackRpcServer(("127.0.0.1", 0), broker, token, self.home)
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.02},
            name="loopback-test",
            daemon=True,
        )
        thread.start()
        self._houses.append((server, thread))
        port = int(server.server_address[1])
        return server, broker, port, token

    def _write_state(self, port: int, token: str, *, pid: int | None = None) -> None:
        discord_rpc_service._write_private_json(
            discord_rpc_service.state_path(self.home),
            {
                "service": SERVICE_NAME,
                "port": port,
                "token": token,
                "pid": os.getpid() if pid is None else pid,
                "started_at": time.time(),
            },
        )

    def _http(
        self,
        method: str,
        port: int,
        path: str,
        *,
        payload=None,
        headers: dict[str, str] | None = None,
        raw: bytes | None = None,
    ):
        data: bytes | None = None
        request_headers = {"Accept": "application/json"}
        if raw is not None:
            data = raw
            request_headers["Content-Type"] = "application/json"
        elif payload is not None:
            data = json.dumps(payload).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        if headers:
            request_headers.update(headers)
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=data,
            headers=request_headers,
            method=method,
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=6.0) as response:
                status = response.status
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            status = exc.code
            body = exc.read().decode("utf-8")
        return status, json.loads(body) if body else None

    @staticmethod
    def _auth(token: str) -> dict[str, str]:
        return {TOKEN_HEADER: token}

    # -- routes ------------------------------------------------------------

    def test_health_is_public_and_routes_require_token(self) -> None:
        _server, broker, port, token = self._start_server()
        code, payload = self._http("GET", port, "/health")
        self.assertEqual(code, 200)
        self.assertEqual(
            payload, {"ok": True, "service": SERVICE_NAME, "pid": os.getpid()}
        )

        routes = [
            ("GET", "/status", None),
            ("GET", "/unknown", None),
            ("POST", "/command", {"cmd": "GET_GUILDS"}),
            ("POST", "/authorize", {"client_id": FAKE_CLIENT_ID}),
            ("POST", "/reload", {}),
            ("POST", "/shutdown", {}),
            ("POST", "/unknown", {}),
        ]
        for method, path, body in routes:
            code, payload = self._http(method, port, path, payload=body)
            self.assertEqual(code, 401, path)
            self.assertEqual(payload, {"ok": False, "error": "Unauthorized."})
            code, payload = self._http(
                method, port, path, payload=body, headers=self._auth("wrong-token")
            )
            self.assertEqual(code, 401, f"{method} {path} with wrong token")
            code, payload = self._http(
                method, port, path, payload=body, headers=self._auth(token + "x")
            )
            self.assertEqual(code, 401, f"{method} {path} with extended token")

        self.assertEqual(broker.calls, [])
        self.assertEqual(broker.reloads, 0)
        self.assertEqual(broker.stops, 0)

    def test_status_and_not_found(self) -> None:
        _server, broker, port, token = self._start_server()
        code, payload = self._http(
            "GET", port, "/status?x=1", headers=self._auth(token)
        )
        self.assertEqual(code, 200)
        self.assertEqual(
            payload,
            {
                "ok": True,
                "status": broker.status(),
                "config": broker.config_summary(),
            },
        )
        code, payload = self._http(
            "GET", port, "/nope", headers=self._auth(token)
        )
        self.assertEqual((code, payload), (404, {"ok": False, "error": "Not found."}))
        code, payload = self._http(
            "POST", port, "/nope", payload={}, headers=self._auth(token)
        )
        self.assertEqual((code, payload), (404, {"ok": False, "error": "Not found."}))

    def test_command_validation_errors(self) -> None:
        _server, broker, port, token = self._start_server()
        auth = self._auth(token)

        code, payload = self._http("POST", port, "/command", payload={}, headers=auth)
        self.assertEqual((code, payload), (400, {"ok": False, "error": "Command is required."}))

        code, payload = self._http(
            "POST", port, "/command", payload={"cmd": "   "}, headers=auth
        )
        self.assertEqual((code, payload), (400, {"ok": False, "error": "Command is required."}))

        code, payload = self._http(
            "POST", port, "/command", payload={"cmd": "EXECUTE_SHELL"}, headers=auth
        )
        self.assertEqual(
            (code, payload), (400, {"ok": False, "error": "Unknown Discord RPC command."})
        )

        code, payload = self._http("POST", port, "/command", raw=b"not json", headers=auth)
        self.assertEqual((code, payload), (400, {"ok": False, "error": "Invalid JSON body."}))

        code, payload = self._http("POST", port, "/command", raw=b"[1, 2, 3]", headers=auth)
        self.assertEqual((code, payload), (400, {"ok": False, "error": "Invalid JSON body."}))

        code, payload = self._http("POST", port, "/command", raw=b"", headers=auth)
        self.assertEqual((code, payload), (400, {"ok": False, "error": "Command is required."}))

        oversized = dict(auth)
        oversized["Content-Length"] = str(2 * 1024 * 1024)
        code, payload = self._http(
            "POST", port, "/command", raw=b"", headers=oversized
        )
        self.assertEqual((code, payload), (400, {"ok": False, "error": "Request body is too large."}))
        self.assertEqual(broker.calls, [])

    def test_command_success_and_error_mapping(self) -> None:
        _server, broker, port, token = self._start_server()
        auth = self._auth(token)

        broker.result = [{"id": "1", "name": "Alpha"}]
        code, payload = self._http(
            "POST",
            port,
            "/command",
            payload={"cmd": " get_guilds ", "args": {"after": "0"}},
            headers=auth,
        )
        self.assertEqual(code, 200)
        self.assertEqual(payload, {"ok": True, "data": [{"id": "1", "name": "Alpha"}]})
        self.assertEqual(broker.calls[-1], ("GET_GUILDS", {"after": "0"}))

        # Non-dict args collapse to {}.
        code, payload = self._http(
            "POST", port, "/command", payload={"cmd": "GET_GUILDS", "args": [1]}, headers=auth
        )
        self.assertEqual((code, payload), (200, {"ok": True, "data": [{"id": "1", "name": "Alpha"}]}))
        self.assertEqual(broker.calls[-1], ("GET_GUILDS", {}))

        # Missing args also become {}.
        code, payload = self._http(
            "POST", port, "/command", payload={"cmd": "GET_GUILDS"}, headers=auth
        )
        self.assertEqual(code, 200)
        self.assertEqual(broker.calls[-1], ("GET_GUILDS", {}))

        # Unavailable errors (redacted in the reply).
        broker.error = DiscordServiceUnavailable(
            f"Discord desktop app is not running. {FAKE_BOT_TOKEN} {FAKE_ACCESS}"
        )
        code, payload = self._http(
            "POST", port, "/command", payload={"cmd": "GET_GUILDS"}, headers=auth
        )
        self.assertEqual(code, 200)
        self.assertEqual(payload["ok"], False)
        self.assertIs(payload["unavailable"], True)
        self.assertEqual(payload["error"], "Discord desktop app is not running. [redacted] [redacted]")
        self.assertNotIn(FAKE_BOT_TOKEN, json.dumps(payload))
        self.assertNotIn(FAKE_ACCESS, json.dumps(payload))

        broker.error = DiscordRPCConnectionError("Discord did not answer GET_GUILDS in time.")
        code, payload = self._http(
            "POST", port, "/command", payload={"cmd": "GET_GUILDS"}, headers=auth
        )
        self.assertEqual(
            (code, payload),
            (200, {"ok": False, "unavailable": True, "error": "Discord did not answer GET_GUILDS in time."}),
        )

        # Logical RPC errors keep their code/name and are not "unavailable".
        broker.error = DiscordRPCError("Unknown Channel", code=4005, name="INVALID_CHANNEL")
        code, payload = self._http(
            "POST", port, "/command", payload={"cmd": "GET_CHANNELS", "args": {"guild_id": "1"}}, headers=auth
        )
        self.assertEqual(
            (code, payload),
            (200, {"ok": False, "error": "Unknown Channel", "code": 4005, "name": "INVALID_CHANNEL"}),
        )
        self.assertEqual(broker.calls[-1], ("GET_CHANNELS", {"guild_id": "1"}))

        # ValueError -> 400 with the (redacted) message.
        broker.error = ValueError(f"Unknown Discord RPC command: {FAKE_BOT_TOKEN}")
        code, payload = self._http(
            "POST", port, "/command", payload={"cmd": "GET_GUILDS"}, headers=auth
        )
        self.assertEqual(
            (code, payload), (400, {"ok": False, "error": "Unknown Discord RPC command: [redacted]"})
        )

        # Unexpected errors -> generic unavailable reply, details never leak.
        broker.error = RuntimeError(f"kaboom {FAKE_BOT_TOKEN}")
        code, payload = self._http(
            "POST", port, "/command", payload={"cmd": "GET_GUILDS"}, headers=auth
        )
        self.assertEqual(
            (code, payload),
            (200, {"ok": False, "unavailable": True, "error": "The Discord bridge hit an unexpected error."}),
        )

        # AUTHORIZE through /command is routed to the authorize handler.
        broker.error = None
        broker.result = {"code": "OAUTH-CODE"}
        code, payload = self._http(
            "POST",
            port,
            "/command",
            payload={"cmd": "AUTHORIZE", "args": {"client_id": FAKE_CLIENT_ID, "scopes": ["rpc"]}},
            headers=auth,
        )
        self.assertEqual((code, payload), (200, {"ok": True, "data": {"code": "OAUTH-CODE"}}))
        self.assertEqual(broker.calls[-1], ("AUTHORIZE", {"client_id": FAKE_CLIENT_ID, "scopes": ["rpc"]}))

    def test_authorize_endpoint_and_friendly_errors(self) -> None:
        svc = discord_rpc_service
        _server, broker, port, token = self._start_server()
        auth = self._auth(token)
        body = {
            "client_id": FAKE_CLIENT_ID,
            "scopes": ["rpc", "rpc.voice.read"],
            "code_challenge": "CHALLENGE",
            "code_challenge_method": "S256",
            "state": "state-1",
            "prompt": "consent",
            "timeout": 60,
        }
        broker.result = {"code": "AUTH-CODE-1"}
        code, payload = self._http("POST", port, "/authorize", payload=body, headers=auth)
        self.assertEqual((code, payload), (200, {"ok": True, "data": {"code": "AUTH-CODE-1"}}))
        self.assertEqual(broker.calls[-1], ("AUTHORIZE", body))

        def post_error(exc: BaseException):
            broker.error = exc
            return self._http("POST", port, "/authorize", payload=body, headers=auth)

        exc = DiscordRPCError("User cancelled the authorization", code=5000, name="OAUTH2_ERROR")
        self.assertEqual(
            post_error(exc),
            (200, {"ok": False, "error": "Discord authorization was cancelled or denied.", "code": 5000, "name": "OAUTH2_ERROR"}),
        )
        exc = DiscordRPCError("Discord says no", code=5000, name="OAUTH2_ERROR")
        self.assertEqual(
            post_error(exc),
            (200, {"ok": False, "error": "Discord authorization failed: Discord says no", "code": 5000, "name": "OAUTH2_ERROR"}),
        )
        exc = DiscordRPCError("bad app id", code=4007, name="")
        self.assertEqual(
            post_error(exc),
            (
                200,
                {
                    "ok": False,
                    "error": "Discord rejected that Client ID. Check the Application ID in the Discord Developer Portal.",
                    "code": 4007,
                    "name": "INVALID_CLIENTID",
                },
            ),
        )
        exc = DiscordRPCError("Missing scope permission", code=4006, name="INVALID_PERMISSIONS")
        self.assertEqual(
            post_error(exc),
            (200, {"ok": False, "error": "Missing scope permission", "code": 4006, "name": "INVALID_PERMISSIONS"}),
        )
        exc = DiscordRPCError("something odd", code=4000, name="")
        self.assertEqual(
            post_error(exc),
            (200, {"ok": False, "error": "something odd", "code": 4000, "name": "INVALID_PAYLOAD"}),
        )
        exc = DiscordServiceUnavailable("Discord is not connected yet.")
        self.assertEqual(
            post_error(exc),
            (200, {"ok": False, "unavailable": True, "error": "Discord is not connected yet."}),
        )
        exc = DiscordRPCConnectionError("Discord did not answer AUTHORIZE in time.")
        self.assertEqual(
            post_error(exc),
            (200, {"ok": False, "unavailable": True, "error": "Discord did not answer AUTHORIZE in time."}),
        )
        self.assertEqual(
            post_error(RuntimeError("boom")),
            (200, {"ok": False, "unavailable": True, "error": "Discord authorization failed unexpectedly."}),
        )

        # Direct helper checks.
        self.assertEqual(
            svc._friendly_authorize_error(DiscordRPCError("Access denied", code=5000)),
            "Discord authorization was cancelled or denied.",
        )
        self.assertEqual(
            svc._friendly_authorize_error(
                DiscordRPCError(
                    'OAuth2 Error: invalid_request: Missing "redirect_uri" in request.',
                    code=5000,
                )
            ),
            "Discord needs a redirect URI on your Discord application. Open the Discord "
            "Developer Portal \u2192 OAuth2 \u2192 Redirects, add http://127.0.0.1 as the "
            "first redirect URI, then click Connect Discord again.",
        )
        self.assertEqual(
            svc._friendly_authorize_error(DiscordRPCError("nope", code=None, name="INVALID_CLIENTID")),
            "Discord rejected that Client ID. Check the Application ID in the Discord Developer Portal.",
        )
        self.assertEqual(
            svc._friendly_authorize_error(DiscordRPCError("needs scope", code=None, name="INVALID_PERMISSIONS")),
            "needs scope",
        )
        self.assertEqual(
            svc._friendly_authorize_error(DiscordRPCError("x" * 300, code=5000)),
            "Discord authorization failed: " + "x" * 160,
        )
        self.assertEqual(
            svc._friendly_authorize_error(DiscordRPCError("", code=1234)),
            "Discord authorization failed.",
        )

    def test_reload_and_shutdown_endpoints(self) -> None:
        _server, broker, port, token = self._start_server()
        thread = self._houses[-1][1]
        code, payload = self._http("POST", port, "/reload", payload={}, headers=self._auth(token))
        self.assertEqual((code, payload), (200, {"ok": True}))
        self.assertEqual(broker.reloads, 1)

        code, payload = self._http("POST", port, "/shutdown", payload={}, headers=self._auth(token))
        self.assertEqual((code, payload), (200, {"ok": True}))
        self.assertTrue(wait_for(lambda: broker.stops == 1, timeout=3.0))
        self.assertTrue(wait_for(lambda: not thread.is_alive(), timeout=3.0), "server did not shut down")

    # -- module-level client helpers --------------------------------------

    def test_module_client_helpers_against_server(self) -> None:
        svc = discord_rpc_service
        _server, broker, port, token = self._start_server()
        thread = self._houses[-1][1]
        self._write_state(port, token)

        self.assertEqual(svc.health(self.home)["service"], SERVICE_NAME)
        status_payload = svc.status(self.home)
        self.assertIsNotNone(status_payload)
        self.assertTrue(status_payload["ok"])
        self.assertEqual(status_payload["status"]["service"], SERVICE_NAME)
        self.assertEqual(status_payload["config"], broker.config_summary())

        broker.result = [{"id": "1", "name": "Alpha"}]
        self.assertEqual(
            svc.call("get_guilds", {"after": "1"}, home=self.home),
            [{"id": "1", "name": "Alpha"}],
        )
        self.assertEqual(broker.calls[-1], ("GET_GUILDS", {"after": "1"}))

        with self.assertRaises(DiscordRPCError) as ctx:
            svc.call("DROP_TABLES", home=self.home)
        self.assertEqual(str(ctx.exception), "Unknown Discord RPC command: DROP_TABLES")
        self.assertEqual(len(broker.calls), 1)

        broker.result = {"code": "OAUTH-CODE"}
        args = {"client_id": FAKE_CLIENT_ID, "scopes": ["rpc"], "code_challenge": "c"}
        self.assertEqual(svc.authorize_code(args, home=self.home), "OAUTH-CODE")
        self.assertEqual(broker.calls[-1], ("AUTHORIZE", args))

        broker.result = {"code": ""}
        with self.assertRaises(DiscordRPCError) as ctx:
            svc.authorize_code(args, home=self.home)
        self.assertEqual(str(ctx.exception), "Discord did not return an authorization code.")

        broker.result = None
        broker.error = DiscordRPCError("Unknown Channel", code=4005, name="INVALID_CHANNEL")
        with self.assertRaises(DiscordRPCError) as ctx:
            svc.call("GET_CHANNELS", {"guild_id": "1"}, home=self.home)
        self.assertEqual((ctx.exception.code, ctx.exception.name), (4005, "INVALID_CHANNEL"))
        self.assertNotIsInstance(ctx.exception, DiscordServiceUnavailable)

        broker.error = DiscordServiceUnavailable("Discord desktop app is not running.")
        with self.assertRaises(DiscordServiceUnavailable) as ctx:
            svc.call("GET_GUILDS", home=self.home)
        self.assertEqual(str(ctx.exception), "Discord desktop app is not running.")

        broker.error = ValueError("bad arguments")
        with self.assertRaises(DiscordRPCError) as ctx:
            svc.call("GET_GUILDS", home=self.home)
        self.assertEqual(str(ctx.exception), "bad arguments")

        broker.error = None
        self.assertTrue(svc.reload_service(self.home))
        self.assertEqual(broker.reloads, 1)
        self.assertTrue(svc.shutdown_service(self.home))
        self.assertTrue(wait_for(lambda: broker.stops == 1, timeout=3.0))
        self.assertTrue(wait_for(lambda: not thread.is_alive(), timeout=3.0))
        # The serve loop normally removes the state file; drop it ourselves.
        svc.state_path(self.home).unlink()

        with self.assertRaises(DiscordServiceUnavailable) as ctx:
            svc.call("GET_GUILDS", home=self.home)
        self.assertEqual(
            str(ctx.exception),
            "The Discord bridge is not running. Open Jarvis Pilot Settings under "
            "Integrations and click Connect Discord.",
        )
        with self.assertRaises(DiscordServiceUnavailable) as ctx:
            svc.authorize_code(args, home=self.home, timeout=1.0)
        self.assertIn("The Discord bridge is not running.", str(ctx.exception))
        self.assertIsNone(svc.status(self.home))
        self.assertFalse(svc.reload_service(self.home))
        self.assertFalse(svc.shutdown_service(self.home))
        self.assertIsNone(svc.health(self.home, timeout=0.05))

    def test_client_helpers_when_rejected_or_unreachable(self) -> None:
        svc = discord_rpc_service
        _server, _broker, port, _token = self._start_server(token="right-token")
        self._write_state(port, "wrong-token")

        with self.assertRaises(DiscordServiceUnavailable) as ctx:
            svc.call("GET_GUILDS", home=self.home)
        self.assertEqual(
            str(ctx.exception),
            "The Discord bridge rejected the request. Restart Jarvis or reconnect "
            "Discord in Jarvis Pilot Settings.",
        )
        with self.assertRaises(DiscordServiceUnavailable) as ctx:
            svc.authorize_code({"client_id": FAKE_CLIENT_ID}, home=self.home, timeout=1.0)
        self.assertIn("rejected the request", str(ctx.exception))
        self.assertIsNone(svc.status(self.home))
        self.assertFalse(svc.reload_service(self.home))
        self.assertFalse(svc.shutdown_service(self.home))
        # /health is unauthenticated, so it still answers.
        self.assertEqual(svc.health(self.home, timeout=0.5)["service"], SERVICE_NAME)

        # A state file pointing at an unused port behaves like no bridge.
        closed_port = self._free_port()
        self._write_state(closed_port, "right-token")
        with self.assertRaises(DiscordServiceUnavailable) as ctx:
            svc.call("GET_GUILDS", home=self.home, timeout=0.8)
        self.assertIn("The Discord bridge is not running.", str(ctx.exception))
        self.assertIsNone(svc.status(self.home, timeout=0.5))
        self.assertIsNone(svc.health(self.home, timeout=0.2))

    # -- config / paths / ensure_running ----------------------------------

    def _free_port(self) -> int:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    def test_resolve_port_and_paths(self) -> None:
        svc = discord_rpc_service
        env = dict(os.environ)
        env.pop(svc.ENV_PORT, None)
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(svc.resolve_port(self.home), svc.DEFAULT_PORT)
        self.assertEqual(svc.DEFAULT_PORT, 11436)
        for raw, expected in (
            ("2048", 2048),
            (" 4321 ", 4321),
            ("0", svc.DEFAULT_PORT),
            ("65536", svc.DEFAULT_PORT),
            ("abc", svc.DEFAULT_PORT),
            ("", svc.DEFAULT_PORT),
        ):
            with patch.dict(os.environ, {svc.ENV_PORT: raw}):
                self.assertEqual(svc.resolve_port(self.home), expected, raw)

        self.assertEqual(svc.state_path(self.home), self.home / STATE_FILE)
        self.assertEqual(svc.config_home(self.home), self.home)
        with patch.dict(os.environ, {"OPENJARVIS_HOME": str(self.home)}):
            self.assertEqual(svc.config_home(), self.home)
        blank = dict(os.environ)
        blank.pop("OPENJARVIS_HOME", None)
        with patch.dict(os.environ, blank, clear=True):
            self.assertEqual(svc.config_home(), Path.home() / ".openjarvis")

        # _state_port prefers a valid state-file port and falls back otherwise.
        env.pop(svc.ENV_PORT, None)
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(svc._state_port(self.home), svc.DEFAULT_PORT)
            self._write_state(23456, "tok")
            self.assertEqual(svc._state_port(self.home), 23456)
            self._write_state(0, "tok")
            self.assertEqual(svc._state_port(self.home), svc.DEFAULT_PORT)
            write_json(svc.state_path(self.home), {"port": "nope"})
            self.assertEqual(svc._state_port(self.home), svc.DEFAULT_PORT)
            write_json(svc.state_path(self.home), [1, 2])
            self.assertEqual(svc._state_port(self.home), svc.DEFAULT_PORT)

    def test_configured_variants(self) -> None:
        svc = discord_rpc_service
        ready = make_home(
            self.root / "cfg-ok",
            discord_enabled=True,
            discord_rpc_enabled=True,
            discord_client_id=FAKE_CLIENT_ID,
        )
        self.assertFalse(svc.configured(ready))
        store_tokens(ready)
        self.assertTrue(svc.configured(ready))

        for name, overrides in (
            ("cfg-disabled", {"discord_enabled": False}),
            ("cfg-rpc-off", {"discord_rpc_enabled": False}),
            ("cfg-no-client", {"discord_client_id": ""}),
        ):
            home = make_home(
                self.root / name,
                discord_enabled=True,
                discord_rpc_enabled=True,
                discord_client_id=FAKE_CLIENT_ID,
            )
            write_json(
                home / "integrations.json",
                {
                    "discord_enabled": True,
                    "discord_rpc_enabled": True,
                    "discord_client_id": FAKE_CLIENT_ID,
                    "discord_bot_enabled": False,
                    "discord_default_guild": "",
                    **overrides,
                },
            )
            store_tokens(home)
            self.assertFalse(svc.configured(home), name)
            self.assertFalse(svc.configured(home, require_tokens=False), name)

        no_tokens = make_home(
            self.root / "cfg-no-tokens",
            discord_rpc_enabled=True,
            discord_client_id=FAKE_CLIENT_ID,
        )
        self.assertFalse(svc.configured(no_tokens))
        self.assertTrue(svc.configured(no_tokens, require_tokens=False))

    def test_ensure_running_paths(self) -> None:
        svc = discord_rpc_service
        home = make_home(
            self.root / "ensure-ok",
            discord_rpc_enabled=True,
            discord_client_id=FAKE_CLIENT_ID,
        )
        store_tokens(home)

        # Already healthy: never spawns.
        with patch.object(
            svc, "health", return_value={"ok": True, "service": SERVICE_NAME}
        ), patch.object(svc.subprocess, "Popen") as popen:
            self.assertTrue(svc.ensure_running(home))
        popen.assert_not_called()

        # Not configured / not spawning: returns False without launching.
        unconfigured = make_home(self.root / "ensure-off", discord_rpc_enabled=False)
        with patch.object(svc, "health", return_value=None), patch.object(
            svc.subprocess, "Popen"
        ) as popen:
            self.assertFalse(svc.ensure_running(unconfigured))
            self.assertFalse(svc.ensure_running(home, spawn=False))
        popen.assert_not_called()

        # Configured without tokens: refused unless allow_unauthenticated.
        no_tokens = make_home(
            self.root / "ensure-notokens",
            discord_rpc_enabled=True,
            discord_client_id=FAKE_CLIENT_ID,
        )
        with patch.object(svc, "health", return_value=None), patch.object(
            svc.subprocess, "Popen"
        ) as popen:
            self.assertFalse(svc.ensure_running(no_tokens, spawn=False))
            self.assertFalse(
                svc.ensure_running(no_tokens, allow_unauthenticated=True, spawn=False)
            )
        popen.assert_not_called()

        # allow_unauthenticated lets a token-less, fully enabled config spawn.
        spawned = FakeProcess(None)
        with patch.object(
            svc, "health", side_effect=[None, {"ok": True}]
        ), patch.object(svc.subprocess, "Popen", return_value=spawned) as popen:
            self.assertTrue(svc.ensure_running(no_tokens, allow_unauthenticated=True))
        self.assertEqual(popen.call_count, 1)

        # Spawn path: launches the detached bridge and waits for /health.
        process = FakeProcess(None)
        with patch.object(
            svc, "health", side_effect=[None, {"ok": True}]
        ), patch.object(svc.subprocess, "Popen", return_value=process) as popen:
            self.assertTrue(svc.ensure_running(home))
        popen.assert_called_once()
        cmd = popen.call_args.args[0]
        kwargs = popen.call_args.kwargs
        self.assertEqual(cmd[1:4], ["-X", "utf8", "-B"])
        self.assertEqual(Path(cmd[4]).resolve(), Path(svc.__file__).resolve())
        self.assertEqual(cmd[5:], ["--serve"])
        self.assertIn(Path(cmd[0]).name.lower(), {"python.exe", "pythonw.exe"})
        self.assertEqual(kwargs["env"]["OPENJARVIS_HOME"], str(home))
        self.assertEqual(kwargs["env"]["PYTHONUTF8"], "1")
        self.assertEqual(kwargs["cwd"], str(svc._APP_DIR))
        self.assertTrue(kwargs["close_fds"])
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertIs(kwargs["stdout"], subprocess.DEVNULL)
        self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
        if os.name == "nt":
            self.assertEqual(kwargs["creationflags"], 0x00000008 | 0x00000200)

        # Spawn errors and immediate exits are reported as False.
        with patch.object(svc, "health", return_value=None), patch.object(
            svc.subprocess, "Popen", side_effect=OSError("no python")
        ):
            self.assertFalse(svc.ensure_running(home))
        dead = FakeProcess(1)
        with patch.object(svc, "health", return_value=None), patch.object(
            svc.subprocess, "Popen", return_value=dead
        ):
            self.assertFalse(svc.ensure_running(home))

        # Never becomes healthy before the deadline.
        alive = FakeProcess(None)
        with patch.object(svc, "health", return_value=None), patch.object(
            svc.subprocess, "Popen", return_value=alive
        ), patch.object(svc.time, "sleep"), patch.object(
            svc.time, "monotonic", side_effect=[100.0, 100.1, 105.0]
        ):
            self.assertFalse(svc.ensure_running(home, timeout=1.0))

    # -- serve / CLI / logging --------------------------------------------

    def test_serve_cli_roundtrip(self) -> None:
        svc = discord_rpc_service
        home = make_home(
            self.root / "serve", discord_enabled=False, discord_client_id=""
        )
        port = self._free_port()
        result: dict = {}
        thread = threading.Thread(
            target=lambda: result.setdefault("code", svc.serve(home, port=port)),
            name="serve-test",
            daemon=True,
        )
        thread.start()
        state_file = svc.state_path(home)
        try:
            self.assertTrue(
                wait_for(
                    lambda: state_file.is_file()
                    and svc.health(home, timeout=0.5) is not None,
                    timeout=6.0,
                ),
                "bridge did not start",
            )
            state = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(state["service"], SERVICE_NAME)
            self.assertEqual(state["port"], port)
            self.assertEqual(state["pid"], os.getpid())
            self.assertTrue(state["token"])
            self.assertTrue((home / svc.LOG_FILE).is_file())

            # serve() short-circuits when the bridge already answers /health.
            self.assertEqual(svc.serve(home, port=port), 0)

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = svc.main(["--status", "--home", str(home)])
            self.assertEqual(code, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["health"]["service"], SERVICE_NAME)
            self.assertTrue(payload["status"]["ok"])
            self.assertEqual(payload["status"]["status"]["service"], SERVICE_NAME)
            self.assertFalse(payload["status"]["status"]["ready"])
            self.assertEqual(
                payload["status"]["config"],
                {
                    "discord_enabled": False,
                    "rpc_enabled": False,
                    "client_id_set": False,
                    "tokens_present": False,
                },
            )

            self.assertTrue(svc.reload_service(home))

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = svc.main(["--stop", "--home", str(home)])
            self.assertEqual(code, 0)
            self.assertEqual(out.getvalue().strip(), "stopped")
            thread.join(timeout=8.0)
            self.assertFalse(thread.is_alive(), "serve() did not stop")
            self.assertEqual(result.get("code"), 0)
            self.assertFalse(state_file.exists(), "state file was not cleaned up")
        finally:
            if thread.is_alive():
                svc.shutdown_service(home)
                thread.join(timeout=6.0)

    def test_main_help_and_offline_cli(self) -> None:
        svc = discord_rpc_service
        home = make_home(self.root / "cli", discord_enabled=False)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(svc.main([]), 2)
        self.assertIn("usage", out.getvalue().lower())

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(svc.main(["--status", "--home", str(home)]), 1)
        payload = json.loads(out.getvalue())
        self.assertIsNone(payload["health"])
        self.assertIsNone(payload["status"])

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(svc.main(["--stop", "--home", str(home)]), 0)
        self.assertEqual(out.getvalue().strip(), "not running")

        with patch.object(svc, "serve", return_value=0) as serve:
            self.assertEqual(svc.main(["--serve", "--home", str(home)]), 0)
        serve.assert_called_once_with(str(home))

    def test_setup_logging_and_remove_own_state(self) -> None:
        svc = discord_rpc_service
        logger = logging.getLogger("jarvis-discord-rpc")
        svc.setup_logging(self.home)
        handlers = [h for h in logger.handlers if getattr(h, "_jarvis_discord", False)]
        try:
            self.assertEqual(len(handlers), 1)
            log_file = self.home / svc.LOG_FILE
            self.assertTrue(log_file.is_file())
            logger.info("bridge smoke line")
            handlers[0].flush()
            self.assertIn("bridge smoke line", log_file.read_text(encoding="utf-8"))
            svc.setup_logging(self.home)
            self.assertEqual(
                len(
                    [h for h in logger.handlers if getattr(h, "_jarvis_discord", False)]
                ),
                1,
            )
        finally:
            for handler in [
                h for h in logger.handlers if getattr(h, "_jarvis_discord", False)
            ]:
                logger.removeHandler(handler)
                handler.close()

        state_file = svc.state_path(self.home)
        svc._write_private_json(state_file, {"pid": os.getpid() + 1})
        svc._remove_own_state(self.home)
        self.assertTrue(state_file.exists())
        svc._write_private_json(state_file, {"pid": os.getpid()})
        svc._remove_own_state(self.home)
        self.assertFalse(state_file.exists())
        svc._remove_own_state(self.home)  # Missing state file is harmless.

    def test_safe_error_redacts_and_truncates(self) -> None:
        broker = DiscordBroker(self.home)
        safe = broker._safe_error(
            RuntimeError(f"  boom\n\t{FAKE_BOT_TOKEN} {FAKE_ACCESS} " + "x" * 500)
        )
        self.assertNotIn(FAKE_BOT_TOKEN, safe)
        self.assertNotIn(FAKE_ACCESS, safe)
        self.assertIn("[redacted]", safe)
        self.assertNotIn("\n", safe)
        self.assertLessEqual(len(safe), 300)
        self.assertEqual(broker._safe_error(RuntimeError("")), "RuntimeError")
        self.assertTrue(safe.startswith("boom [redacted]"))
