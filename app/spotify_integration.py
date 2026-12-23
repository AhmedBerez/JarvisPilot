"""Spotify Web API integration for Jarvis Pilot.

Uses the Authorization Code flow with PKCE, so the user only needs a Spotify
Client ID (no client secret).  Tokens are stored per-user in
``<openjarvis home>/spotify_token.json`` and are never displayed, spoken, or
included in error messages.  All network calls use the standard library.

Playback control requires Spotify Premium and an active Spotify device; the
Settings app explains that before connecting.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import secrets
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API_BASE = "https://api.spotify.com/v1"
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8888/callback"
SCOPES = (
    "user-read-playback-state user-modify-playback-state "
    "user-read-currently-playing"
)
DEFAULT_TIMEOUT = 15.0
TOKEN_REFRESH_MARGIN = 90.0


class SpotifyError(RuntimeError):
    """User-facing Spotify failure (never contains tokens or secrets)."""


class OAuthFlowError(SpotifyError):
    """Failure while completing the browser authorization flow."""


# ---------------------------------------------------------------------------
# local configuration + token storage
# ---------------------------------------------------------------------------


def config_home(home: str | Path | None = None) -> Path:
    if home is not None:
        return Path(home).expanduser()
    override = os.environ.get("OPENJARVIS_HOME", "").strip()
    return Path(override).expanduser() if override else Path.home() / ".openjarvis"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


_TOKEN_WRITE_LOCK = threading.RLock()


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    with _TOKEN_WRITE_LOCK:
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


def load_spotify_config(home: str | Path | None = None) -> dict[str, Any]:
    base = config_home(home)
    payload = _read_json(base / "integrations.json")

    def _flag(value: Any, default: bool = False) -> bool:
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in {"1", "true", "yes", "on"}

    return {
        "enabled": _flag(payload.get("spotify_enabled"), False),
        "client_id": str(payload.get("spotify_client_id") or "").strip(),
        "redirect_uri": str(
            payload.get("spotify_redirect_uri") or DEFAULT_REDIRECT_URI
        ).strip()
        or DEFAULT_REDIRECT_URI,
    }


def _token_path(home: str | Path | None = None) -> Path:
    return config_home(home) / "spotify_token.json"


def read_tokens(home: str | Path | None = None) -> dict[str, Any] | None:
    payload = _read_json(_token_path(home))
    return payload or None


def has_tokens(home: str | Path | None = None) -> bool:
    tokens = read_tokens(home) or {}
    return bool(
        str(tokens.get("refresh_token") or "").strip()
        or str(tokens.get("access_token") or "").strip()
    )


def connection_status(home: str | Path | None = None) -> dict[str, Any]:
    cfg = load_spotify_config(home)
    return {
        "enabled": bool(cfg["enabled"]),
        "client_id_set": bool(cfg["client_id"]),
        "connected": has_tokens(home),
        "redirect_uri": cfg["redirect_uri"],
    }


# ---------------------------------------------------------------------------
# HTTP helpers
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
) -> tuple[int, Any, dict[str, str]]:
    """Perform one request and return ``(status, decoded_json, headers)``.

    Network errors are converted to :class:`SpotifyError` without echo'ing
    request headers (which may carry a bearer token).
    """
    request = urllib.request.Request(
        url,
        data=body,
        headers=headers or {},
        method=method,
    )
    try:
        with _open(request, timeout) as response:
            raw = response.read()
            status = int(getattr(response, "status", 200) or 200)
            response_headers = {
                str(k).lower(): str(v) for k, v in response.headers.items()
            }
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        try:
            raw = exc.read()
        except Exception:
            raw = b""
        response_headers = {}
        try:
            response_headers = {
                str(k).lower(): str(v) for k, v in exc.headers.items()
            }
        except Exception:
            pass
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        raise SpotifyError(
            f"Could not reach Spotify ({str(reason)[:120]}). Check your internet connection."
        ) from None
    except TimeoutError:
        raise SpotifyError("Spotify did not respond in time. Try again.") from None
    except OSError as exc:
        raise SpotifyError(f"Could not reach Spotify ({str(exc)[:120]}).") from None

    decoded: Any = None
    if raw:
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except Exception:
            decoded = None
    return status, decoded, response_headers


def _form_request(
    method: str,
    url: str,
    fields: dict[str, str],
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[int, Any]:
    body = urllib.parse.urlencode(fields).encode("utf-8")
    status, payload, _headers = _http_request(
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
    return status, payload


def _oauth_error(payload: Any, status: int) -> str:
    if isinstance(payload, dict):
        code = str(payload.get("error") or "").strip()
        description = str(payload.get("error_description") or "").strip()
        if description:
            return f"Spotify authorization failed ({code or status}): {description[:160]}"
        if code:
            return f"Spotify authorization failed ({code}, HTTP {status})."
    return f"Spotify authorization failed (HTTP {status})."


def _with_timing(payload: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
    result = dict(payload)
    stamp = time.time() if now is None else float(now)
    result["obtained_at"] = stamp
    try:
        expires_in = float(result.get("expires_in") or 3600)
    except (TypeError, ValueError):
        expires_in = 3600.0
    if not math.isfinite(expires_in) or expires_in <= 0:
        expires_in = 3600.0
    result["expires_at"] = stamp + max(60.0, min(expires_in, 86400.0))
    return result


# ---------------------------------------------------------------------------
# OAuth Authorization Code + PKCE
# ---------------------------------------------------------------------------


def create_pkce_pair() -> tuple[str, str]:
    """Return ``(code_verifier, code_challenge)`` for the PKCE S256 method."""
    verifier = secrets.token_urlsafe(64)[:96]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_authorize_url(
    client_id: str,
    redirect_uri: str,
    *,
    state: str,
    code_challenge: str,
    scopes: str = SCOPES,
) -> str:
    query = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": scopes,
            "state": state,
            "code_challenge_method": "S256",
            "code_challenge": code_challenge,
            "show_dialog": "false",
        }
    )
    return f"{AUTHORIZE_URL}?{query}"


def exchange_code(
    client_id: str,
    redirect_uri: str,
    code: str,
    code_verifier: str,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    status, payload = _form_request(
        "POST",
        TOKEN_URL,
        {
            "client_id": client_id,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        },
    )
    if status != 200 or not isinstance(payload, dict) or not payload.get("access_token"):
        raise OAuthFlowError(_oauth_error(payload, status))
    return _with_timing(payload, now=now)


def refresh_access_token(
    client_id: str, refresh_token: str, *, now: float | None = None
) -> dict[str, Any]:
    status, payload = _form_request(
        "POST",
        TOKEN_URL,
        {
            "client_id": client_id,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
    )
    if status != 200 or not isinstance(payload, dict) or not payload.get("access_token"):
        raise SpotifyError(
            "Spotify authorization expired. Reconnect Spotify in Jarvis Pilot Settings."
        )
    return _with_timing(payload, now=now)


def _parse_callback_url(url: str) -> dict[str, str]:
    parsed = urllib.parse.urlparse(url)
    values = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    query = {key: (items[0] if items else "") for key, items in values.items()}
    query["_path"] = parsed.path
    return query


def run_oauth_flow(
    client_id: str,
    redirect_uri: str,
    *,
    opener: Callable[[str], bool] | None = None,
    timeout: float = 180.0,
    exchange: Callable[[str, str, str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run the browser + localhost callback flow and return the token payload."""
    client_id = str(client_id or "").strip()
    redirect_uri = str(redirect_uri or "").strip()
    if not client_id:
        raise OAuthFlowError("Enter your Spotify Client ID before connecting.")
    parsed = urllib.parse.urlparse(redirect_uri)
    host = parsed.hostname or "127.0.0.1"
    if host.lower() not in {"127.0.0.1", "localhost"}:
        raise OAuthFlowError("Spotify redirect URI must point to 127.0.0.1 or localhost.")
    try:
        port = int(parsed.port or 0)
    except ValueError:
        port = 0
    if not port:
        raise OAuthFlowError("Spotify redirect URI must include a port, for example 8888.")
    expected_path = parsed.path or "/"

    # Imported lazily so tests can patch core.spotify_field_errors first.
    bound_state = secrets.token_urlsafe(24)
    verifier, challenge = create_pkce_pair()
    auth_url = build_authorize_url(
        client_id,
        redirect_uri,
        state=bound_state,
        code_challenge=challenge,
    )
    outcome: dict[str, str] = {}
    outcome_lock = threading.Lock()
    settled = {"done": False}
    done = threading.Event()

    def settle(values: dict[str, str]) -> bool:
        with outcome_lock:
            if settled["done"]:
                return False
            settled["done"] = True
            outcome.update(values)
            done.set()
            return True

    class CallbackHandler(BaseHTTPRequestHandler):
        timeout = 10.0

        def log_message(self, _format: str, *args: Any) -> None:  # noqa: A003
            return None

        def _reply(self, status: int, message: str, page_title: str) -> None:
            body = (
                "<!doctype html><html><head><meta charset='utf-8'>"
                f"<title>{page_title}</title></head>"
                "<body style='font-family:Segoe UI,Arial,sans-serif;background:#0b1017;"
                "color:#e8eef6;display:flex;align-items:center;justify-content:center;"
                "height:100vh;margin:0'><div style='max-width:460px;padding:28px 34px;"
                "border:1px solid #1e2a3a;border-radius:12px;background:#121a24'>"
                f"<h2 style='margin-top:0'>{page_title}</h2>"
                f"<p style='color:#9fb0c4;line-height:1.5'>{message}</p></div></body></html>"
            ).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            callback = _parse_callback_url(self.path)
            if callback.get("_path") != expected_path:
                self._reply(404, "This is not the Jarvis Pilot Spotify callback.", "Not found")
                return
            if callback.get("state") != bound_state:
                settle({"error": "state_mismatch"})
                self._reply(
                    400,
                    "The authorization response did not match this request. Close this tab and try again.",
                    "Spotify not connected",
                )
                return
            if done.is_set():
                self._reply(
                    400,
                    "This authorization request was already handled. Close this tab.",
                    "Spotify not connected",
                )
                return
            if callback.get("error"):
                settle({"error": callback.get("error") or "access_denied"})
                self._reply(
                    200,
                    "Spotify did not authorize Jarvis Pilot. You can close this tab.",
                    "Spotify not connected",
                )
                return
            code = callback.get("code", "")
            if not code:
                settle({"error": "missing_code"})
                self._reply(400, "Spotify did not return an authorization code.", "Spotify not connected")
                return
            if not settle({"code": code}):
                self._reply(
                    400,
                    "This authorization request was already handled. Close this tab.",
                    "Spotify not connected",
                )
                return
            self._reply(
                200,
                "Spotify is connected. Close this tab and return to Jarvis Pilot Settings to finish.",
                "Spotify connected",
            )

    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), CallbackHandler)
        server.daemon_threads = True
    except OSError as exc:
        raise OAuthFlowError(
            f"Could not listen on 127.0.0.1:{port} for the Spotify callback ({exc}). "
            "Close the program using that port or change the redirect URI."
        ) from None
    server.timeout = 0.5
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.1},
        name="spotify-oauth-callback",
        daemon=True,
    )
    thread.start()
    try:
        open_browser = opener or webbrowser.open
        try:
            opened = open_browser(auth_url)
        except Exception as exc:  # noqa: BLE001
            raise OAuthFlowError(f"Could not open your web browser: {exc}") from None
        if opened is False:
            raise OAuthFlowError(
                "Could not open your web browser. Set a default browser and try again."
            )
        if not done.wait(timeout):
            raise OAuthFlowError(
                "Timed out waiting for Spotify authorization in the browser."
            )
    finally:
        try:
            server.shutdown()
        except Exception:
            pass
        server.server_close()
        thread.join(timeout=2.0)

    error = outcome.get("error")
    if error == "state_mismatch":
        raise OAuthFlowError(
            "Spotify authorization response did not match this request. Try connecting again."
        )
    if error == "access_denied":
        raise OAuthFlowError("Spotify authorization was cancelled or denied.")
    if error:
        raise OAuthFlowError(f"Spotify authorization failed ({error}).")
    code = outcome.get("code", "")
    if not code:
        raise OAuthFlowError("Spotify did not return an authorization code.")
    exchange_fn = exchange or exchange_code
    return exchange_fn(client_id, redirect_uri, code, verifier)


# ---------------------------------------------------------------------------
# API client
# ---------------------------------------------------------------------------


def _reason(payload: Any) -> str:
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            return str(error.get("reason") or error.get("message") or "").strip()
        if isinstance(error, str):
            return error
    return ""


def _api_error(status: int, payload: Any) -> SpotifyError:
    reason = _reason(payload)
    if status == 403 or reason in {"PREMIUM_REQUIRED", "RESTRICTION_VIOLATED"}:
        return SpotifyError(
            "Spotify refused that command. Playback control needs Spotify Premium "
            "and an active Spotify player."
        )
    if status == 404 and reason == "NO_ACTIVE_DEVICE":
        return SpotifyError(
            "No active Spotify device. Open Spotify on this PC or your phone, "
            "start a track, then try again."
        )
    if status == 404:
        return SpotifyError(
            "Spotify could not find an active player. Open Spotify, start a track, then try again."
        )
    if status == 429:
        return SpotifyError("Spotify is rate limiting requests. Try again in a moment.")
    if status == 401:
        return SpotifyError(
            "Spotify authorization expired. Reconnect Spotify in Jarvis Pilot Settings."
        )
    return SpotifyError(
        f"Spotify request failed (HTTP {status}"
        + (f": {reason[:100]}" if reason else "")
        + ")."
    )


class SpotifyClient:
    """Small Spotify Web API client with automatic token refresh."""

    def __init__(self, *, home: str | Path | None = None) -> None:
        self.home = config_home(home)
        self._tokens: dict[str, Any] | None = None

    # -- configuration / tokens -------------------------------------------

    def config(self) -> dict[str, Any]:
        return load_spotify_config(self.home)

    def _require_enabled(self) -> dict[str, Any]:
        cfg = self.config()
        if not cfg["enabled"]:
            raise SpotifyError(
                "Spotify commands are turned off. Enable Spotify in Jarvis Pilot "
                "Settings under Integrations."
            )
        if not cfg["client_id"]:
            raise SpotifyError(
                "Spotify is missing its Client ID. Open Jarvis Pilot Settings under Integrations."
            )
        return cfg

    def _load_tokens(self) -> dict[str, Any]:
        if self._tokens is None:
            tokens = read_tokens(self.home)
            if not tokens or not (
                str(tokens.get("access_token") or "").strip()
                or str(tokens.get("refresh_token") or "").strip()
            ):
                raise SpotifyError(
                    "Spotify is not connected yet. Open Jarvis Pilot Settings "
                    "under Integrations and click Connect Spotify."
                )
            self._tokens = tokens
        return self._tokens

    def _save_tokens(self, tokens: dict[str, Any]) -> None:
        _write_private_json(self.home / "spotify_token.json", tokens)
        self._tokens = tokens

    def _access_token(self, *, force_refresh: bool = False) -> str:
        tokens = self._load_tokens()
        access = str(tokens.get("access_token") or "").strip()
        try:
            expires_at = float(tokens.get("expires_at") or 0.0)
        except (TypeError, ValueError):
            expires_at = 0.0
        if not math.isfinite(expires_at):
            expires_at = 0.0
        fresh = bool(access) and expires_at > time.time() + TOKEN_REFRESH_MARGIN
        if fresh and not force_refresh:
            return access
        refresh_token = str(tokens.get("refresh_token") or "").strip()
        if not refresh_token:
            raise SpotifyError(
                "Spotify authorization expired. Reconnect Spotify in Jarvis Pilot Settings."
            )
        cfg = self._require_enabled()
        refreshed = refresh_access_token(cfg["client_id"], refresh_token)
        merged = dict(tokens)
        merged.update(refreshed)
        if not merged.get("refresh_token"):
            merged["refresh_token"] = refresh_token
        self._save_tokens(merged)
        return str(merged["access_token"])

    # -- transport ---------------------------------------------------------

    def _api(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        _retry_auth: bool = True,
    ) -> tuple[int, Any]:
        token = self._access_token()
        url = f"{API_BASE}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "JarvisPilot/1.0",
        }
        raw_body: bytes | None = None
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        status, payload, _response_headers = _http_request(
            method, url, headers=headers, body=raw_body
        )
        if status == 401 and _retry_auth:
            # Refresh once and retry the exact same call.
            self._tokens = self._load_tokens()
            self._access_token(force_refresh=True)
            return self._api(
                method, path, params=params, body=body, _retry_auth=False
            )
        return status, payload

    def _checked(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        status, payload = self._api(method, path, params=params, body=body)
        if not 200 <= status < 300:
            raise _api_error(status, payload)
        return payload

    # -- commands ----------------------------------------------------------

    def search_track(self, query: str) -> dict[str, Any]:
        query = str(query or "").strip()
        if not query:
            raise SpotifyError("Tell me what song or artist to play on Spotify.")
        payload = self._checked(
            "GET",
            "/search",
            params={"q": query, "type": "track", "limit": 1},
        )
        items = ((payload or {}).get("tracks") or {}).get("items") or []
        if not items:
            raise SpotifyError(f"I couldn't find '{query[:80]}' on Spotify.")
        track = items[0]
        artists = ", ".join(
            str(artist.get("name") or "").strip()
            for artist in (track.get("artists") or [])
            if str(artist.get("name") or "").strip()
        )
        return {
            "uri": str(track.get("uri") or ""),
            "name": str(track.get("name") or query),
            "artists": artists,
        }

    def play(self, query: str = "") -> dict[str, Any]:
        query = str(query or "").strip()
        body: dict[str, Any] | None = None
        label = "Spotify"
        if query:
            track = self.search_track(query)
            uri = track.get("uri") or ""
            if not uri:
                raise SpotifyError(f"I couldn't find '{query[:80]}' on Spotify.")
            body = {"uris": [uri]}
            label = track["name"]
            if track.get("artists"):
                label = f"{track['name']} by {track['artists']}"
        self._checked("PUT", "/me/player/play", body=body)
        return {
            "ok": True,
            "message": f"Playing {label} on Spotify." if query else "Resumed Spotify.",
            "query": query,
        }

    def resume(self) -> dict[str, Any]:
        self._checked("PUT", "/me/player/play", body={})
        return {"ok": True, "message": "Resumed Spotify."}

    def pause(self) -> dict[str, Any]:
        self._checked("PUT", "/me/player/pause", body={})
        return {"ok": True, "message": "Paused Spotify."}

    def next_track(self) -> dict[str, Any]:
        self._checked("POST", "/me/player/next")
        return {"ok": True, "message": "Skipped to the next track on Spotify."}

    def previous_track(self) -> dict[str, Any]:
        self._checked("POST", "/me/player/previous")
        return {"ok": True, "message": "Went back a track on Spotify."}

    def set_volume(self, percent: int) -> dict[str, Any]:
        value = int(round(float(percent)))
        value = max(0, min(100, value))
        self._checked(
            "PUT", "/me/player/volume", params={"volume_percent": value}
        )
        return {"ok": True, "message": f"Spotify volume {value}%.", "percent": value}

    def now_playing(self) -> dict[str, Any]:
        status, payload = self._api(
            "GET",
            "/me/player/currently-playing",
            params={"additional_types": "track,episode"},
        )
        if status == 204 or not isinstance(payload, dict) or not payload.get("item"):
            return {
                "ok": True,
                "playing": False,
                "message": "Nothing is playing on Spotify right now.",
            }
        if not 200 <= status < 300:
            raise _api_error(status, payload)
        item = payload.get("item") or {}
        is_episode = item.get("type") == "episode" or "show" in item
        name = str(item.get("name") or "Unknown title").strip()
        if is_episode:
            show = item.get("show") or {}
            credit = str(show.get("name") or "").strip()
        else:
            credit = ", ".join(
                str(artist.get("name") or "").strip()
                for artist in (item.get("artists") or [])
                if str(artist.get("name") or "").strip()
            )
        playing = bool(payload.get("is_playing"))
        title = f"{name} by {credit}" if credit else name
        state = "Playing" if playing else "Paused on"
        return {
            "ok": True,
            "playing": playing,
            "track": name,
            "artist": credit,
            "progress_ms": payload.get("progress_ms"),
            "duration_ms": item.get("duration_ms"),
            "message": f"{state} {title} on Spotify.",
        }


__all__ = [
    "AUTHORIZE_URL",
    "API_BASE",
    "DEFAULT_REDIRECT_URI",
    "OAuthFlowError",
    "SCOPES",
    "SpotifyClient",
    "SpotifyError",
    "TOKEN_URL",
    "build_authorize_url",
    "config_home",
    "connection_status",
    "create_pkce_pair",
    "exchange_code",
    "has_tokens",
    "load_spotify_config",
    "read_tokens",
    "refresh_access_token",
    "run_oauth_flow",
]
