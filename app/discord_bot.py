"""Discord bot REST integration for Jarvis Pilot.

Standard library only.  Uses a user-created Discord bot token (Authorization:
``Bot <token>``) against ``https://discord.com/api/v10`` for the server-side
actions Discord's local RPC cannot do: sending and reading messages, creating
invites, deleting the bot's own messages, and creating channels.

A bot cannot control the local microphone, deafen state, or the user's
account status; those stay on the local RPC/hotkey paths.  The token is read
from ``<openjarvis home>/discord_bot_token.json`` (stored privately by the
Settings app) and is never logged, returned, or included in error messages.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

API_BASE = "https://discord.com/api/v10"
DEFAULT_TIMEOUT = 15.0
USER_AGENT = "DiscordBot (https://github.com/jarvis-pilot, 1.0) JarvisPilot/1.0"
SNOWFLAKE_RE = re.compile(r"^\d{15,25}$")
TOKEN_MIN_LENGTH = 20
TOKEN_MAX_LENGTH = 200
MESSAGE_MAX_LENGTH = 2000

#: View Channels + Manage Channels + Send Messages + Manage Messages +
#: Read Message History + Create Invite = 76817.
BOT_PERMISSIONS = 1 + 16 + 1024 + 2048 + 8192 + 65536

#: Channel types a bot can post messages in (text, announcement, threads, forum).
TEXT_CHANNEL_TYPES = frozenset({0, 5, 10, 11, 12, 15})
#: Voice and stage channels.
VOICE_CHANNEL_TYPES = frozenset({2, 13})

_FALSE_VALUES = {"0", "false", "no", "off", "disabled"}
_TRUE_VALUES = {"1", "true", "yes", "on"}


class DiscordBotError(RuntimeError):
    """User-facing Discord bot failure (never contains the bot token)."""


# ---------------------------------------------------------------------------
# local configuration + token storage helpers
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


def _flag(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if not text:
        return default
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    return default


def load_bot_config(home: str | Path | None = None) -> dict[str, Any]:
    payload = _read_json(config_home(home) / "integrations.json")
    return {
        "enabled": _flag(payload.get("discord_enabled"), True),
        "bot_enabled": _flag(payload.get("discord_bot_enabled"), False),
        "default_guild": str(payload.get("discord_default_guild") or "").strip(),
    }


def bot_token_path(home: str | Path | None = None) -> Path:
    return config_home(home) / "discord_bot_token.json"


def read_bot_token(home: str | Path | None = None) -> str:
    return str(_read_json(bot_token_path(home)).get("token") or "").strip()


def has_bot_token(home: str | Path | None = None) -> bool:
    return bot_token_error(read_bot_token(home)) is None


def clean_bot_token(token: Any) -> str:
    return str(token or "").strip()


def bot_token_error(token: Any) -> str | None:
    """Human-readable problem with a pasted bot token, or None."""
    value = clean_bot_token(token)
    if not value:
        return "Paste your Discord bot token."
    if any(ch.isspace() for ch in value) or any(ord(ch) < 33 for ch in value):
        return "Discord bot tokens cannot contain spaces or line breaks."
    if len(value) < TOKEN_MIN_LENGTH:
        return "That doesn't look like a Discord bot token (it is too short)."
    if len(value) > TOKEN_MAX_LENGTH:
        return "That Discord bot token is too long."
    return None


def is_valid_bot_token(token: Any) -> bool:
    return bot_token_error(token) is None


def redact_token(text: Any, token: Any = "") -> str:
    """Replace any occurrence of ``token`` in ``text`` with ``[redacted]``."""
    value = clean_bot_token(token)
    result = str(text or "")
    if value:
        result = result.replace(value, "[redacted]")
    return result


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

    Network errors become :class:`DiscordBotError` without echo'ing headers.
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
        raise DiscordBotError(
            f"Could not reach Discord ({str(reason)[:120]}). Check your internet connection."
        ) from None
    except TimeoutError:
        raise DiscordBotError("Discord did not respond in time. Try again.") from None
    except OSError as exc:
        raise DiscordBotError(f"Could not reach Discord ({str(exc)[:120]}).") from None

    decoded: Any = None
    if raw:
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except Exception:
            decoded = None
    return status, decoded, response_headers


def _error_reason(payload: Any) -> str:
    if isinstance(payload, dict):
        message = str(payload.get("message") or "").strip()
        if message:
            return message
        error = payload.get("error")
        if isinstance(error, str) and error.strip():
            return error.strip()
    return ""


def _api_error(status: int, payload: Any, token: str = "") -> DiscordBotError:
    reason = redact_token(_error_reason(payload), token)
    if status == 401:
        return DiscordBotError(
            "Discord rejected the bot token. Open Jarvis Pilot Settings under "
            "Integrations and save a valid bot token."
        )
    if status == 403:
        return DiscordBotError(
            "The Discord bot doesn't have permission to do that. Check the bot's "
            "role permissions and channel access."
        )
    if status == 404:
        return DiscordBotError(
            "Discord couldn't find that channel, server, or message. Check the name or ID."
        )
    if status == 429:
        retry = payload.get("retry_after") if isinstance(payload, dict) else None
        try:
            seconds = int(round(float(retry))) if retry is not None else 0
        except (TypeError, ValueError):
            seconds = 0
        if seconds > 0:
            return DiscordBotError(
                f"Discord is rate limiting requests. Try again in {seconds} second(s)."
            )
        return DiscordBotError(
            "Discord is rate limiting requests. Try again in a moment."
        )
    if status == 400:
        suffix = f": {reason[:120]}" if reason else "."
        if suffix and not suffix.startswith((".", ":")):
            suffix = ". " + suffix
        return DiscordBotError("Discord rejected the request" + suffix)
    return DiscordBotError(
        f"Discord request failed (HTTP {status}"
        + (f": {reason[:100]}" if reason else "")
        + ")."
    )


# ---------------------------------------------------------------------------
# name / ID helpers
# ---------------------------------------------------------------------------


def is_snowflake(value: Any) -> bool:
    return bool(SNOWFLAKE_RE.match(str(value or "").strip()))


def channel_key(name: Any) -> str:
    """Case/punctuation-insensitive key so 'voice chat' == 'voice-chat'."""
    text = str(name or "").strip()
    mention = re.fullmatch(r"<#(\d+)>", text)
    if mention:
        return mention.group(1)
    return re.sub(r"[^a-z0-9]+", "", text.lstrip("#").lower())


def bot_invite_url(client_id: str, *, permissions: int = BOT_PERMISSIONS) -> str:
    """OAuth2 URL that adds the bot to a server with the needed permissions."""
    cid = str(client_id or "").strip()
    if not SNOWFLAKE_RE.match(cid):
        return ""
    query = urllib.parse.urlencode(
        {
            "client_id": cid,
            "scope": "bot applications.commands",
            "permissions": str(int(permissions)),
        },
        quote_via=urllib.parse.quote,
    )
    return f"https://discord.com/oauth2/authorize?{query}"


# ---------------------------------------------------------------------------
# REST client
# ---------------------------------------------------------------------------


class DiscordBotClient:
    """Small Discord REST v10 client using a bot token."""

    def __init__(
        self,
        *,
        home: str | Path | None = None,
        token: str | None = None,
    ) -> None:
        self.home = config_home(home)
        self._explicit_token = clean_bot_token(token) if token else ""
        self._me: dict[str, Any] | None = None

    # -- configuration / tokens -------------------------------------------

    def config(self) -> dict[str, Any]:
        return load_bot_config(self.home)

    def _require_enabled(self) -> dict[str, Any]:
        cfg = self.config()
        if not cfg["enabled"]:
            raise DiscordBotError(
                "Discord commands are turned off in Jarvis Pilot Settings under Integrations."
            )
        if not cfg["bot_enabled"]:
            raise DiscordBotError(
                "Discord bot commands are turned off. Turn on the Discord bot in "
                "Jarvis Pilot Settings under Integrations."
            )
        return cfg

    def token(self) -> str:
        value = self._explicit_token or read_bot_token(self.home)
        if not value:
            raise DiscordBotError(
                "Discord bot is not configured. Paste your bot token in Jarvis Pilot "
                "Settings under Integrations and click Save."
            )
        problem = bot_token_error(value)
        if problem:
            raise DiscordBotError(problem)
        return value

    # -- transport ---------------------------------------------------------

    def _api(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        enforce_enabled: bool = True,
    ) -> tuple[int, Any, str]:
        if enforce_enabled:
            self._require_enabled()
        token = self.token()
        url = f"{API_BASE}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {
            "Authorization": f"Bot {token}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        raw_body: bytes | None = None
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            status, payload, _response_headers = _http_request(
                method, url, headers=headers, body=raw_body, timeout=DEFAULT_TIMEOUT
            )
        except DiscordBotError as exc:
            raise DiscordBotError(redact_token(str(exc), token)) from None
        return status, payload, token

    def _checked(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        enforce_enabled: bool = True,
    ) -> Any:
        status, payload, token = self._api(
            method,
            path,
            params=params,
            body=body,
            enforce_enabled=enforce_enabled,
        )
        if not 200 <= status < 300:
            raise _api_error(status, payload, token)
        return payload

    # -- identity / guilds / channels -------------------------------------

    def bot_user(self, *, refresh: bool = False) -> dict[str, Any]:
        if self._me is None or refresh:
            payload = self._checked("GET", "/users/@me")
            self._me = payload if isinstance(payload, dict) else {}
        return dict(self._me)

    def bot_user_id(self) -> str:
        return str(self.bot_user().get("id") or "")

    def list_guilds(self) -> list[dict[str, Any]]:
        payload = self._checked("GET", "/users/@me/guilds")
        guilds: list[dict[str, Any]] = []
        for entry in payload if isinstance(payload, list) else []:
            if not isinstance(entry, dict):
                continue
            guild_id = str(entry.get("id") or "").strip()
            if not guild_id:
                continue
            guilds.append({"id": guild_id, "name": str(entry.get("name") or guild_id)})
        guilds.sort(key=lambda item: item["name"].lower())
        return guilds

    def list_channels(self, guild_id: str) -> list[dict[str, Any]]:
        payload = self._checked("GET", f"/guilds/{guild_id}/channels")
        channels: list[dict[str, Any]] = []
        for entry in payload if isinstance(payload, list) else []:
            if not isinstance(entry, dict):
                continue
            channel_id = str(entry.get("id") or "").strip()
            if not channel_id:
                continue
            channels.append(
                {
                    "id": channel_id,
                    "name": str(entry.get("name") or channel_id),
                    "type": entry.get("type"),
                    "position": entry.get("position", 0),
                    "parent_id": str(entry.get("parent_id") or ""),
                }
            )
        channels.sort(key=lambda item: (item.get("position") or 0, item["name"].lower()))
        return channels

    def resolve_guild(self, guild: str = "") -> dict[str, Any] | None:
        """Resolve a guild name or ID; empty uses the default or the only guild."""
        raw = str(guild or "").strip()
        if not raw:
            raw = str(self.config().get("default_guild") or "").strip()
        if not raw:
            guilds = self.list_guilds()
            if not guilds:
                return None
            if len(guilds) == 1:
                return guilds[0]
            names = ", ".join(g["name"] for g in guilds[:8])
            raise DiscordBotError(
                f"Tell me which Discord server to use ({names}), or set a default "
                "server in Jarvis Pilot Settings under Integrations."
            )
        if is_snowflake(raw):
            return {"id": raw, "name": raw}
        guilds = self.list_guilds()
        low = raw.lstrip("@").strip().lower()
        key = channel_key(raw)
        exact = [g for g in guilds if g["name"].strip().lower() == low]
        matches = exact or [g for g in guilds if key and channel_key(g["name"]) == key]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            names = ", ".join(g["name"] for g in matches[:4])
            raise DiscordBotError(
                f"More than one Discord server matches '{raw[:60]}' ({names}). "
                "Use the server ID or set a default server in Settings."
            )
        names = ", ".join(g["name"] for g in guilds[:6])
        hint = (
            f" Available servers: {names}."
            if names
            else " The bot isn't in any servers yet — copy the bot invite link in Settings to add it."
        )
        raise DiscordBotError(f"I couldn't find a Discord server called '{raw[:60]}'.{hint}")

    def resolve_channel(
        self,
        target: str,
        *,
        guild: str = "",
        types: frozenset[int] | set[int] | None = None,
        label: str = "channel",
    ) -> dict[str, Any]:
        """Resolve a channel snowflake, #mention, or name (optionally in a guild)."""
        raw = str(target or "").strip()
        mention = re.fullmatch(r"<#(\d+)>", raw)
        if mention:
            raw = mention.group(1)
        if not raw:
            raise DiscordBotError(f"Tell me which Discord {label} to use.")
        if is_snowflake(raw):
            info: Any = None
            try:
                info = self._checked("GET", f"/channels/{raw}")
            except DiscordBotError:
                info = None
            if isinstance(info, dict):
                return {
                    "id": raw,
                    "name": str(info.get("name") or raw),
                    "type": info.get("type"),
                    "guild_id": str(info.get("guild_id") or ""),
                    "guild_name": "",
                }
            return {"id": raw, "name": raw, "type": None, "guild_id": "", "guild_name": ""}

        guild_name = str(guild or "").strip()
        if not guild_name:
            guild_name = str(self.config().get("default_guild") or "").strip()
        if guild_name:
            resolved = self.resolve_guild(guild_name)
            guilds = [resolved] if resolved else []
        else:
            guilds = self.list_guilds()
        if not guilds:
            raise DiscordBotError(
                "The Discord bot isn't in any servers yet. Copy the bot invite link "
                "in Jarvis Pilot Settings to add it."
            )

        wanted_low = raw.lstrip("#").strip().lower()
        wanted_key = channel_key(raw)
        exact: list[dict[str, Any]] = []
        loose: list[dict[str, Any]] = []
        available: list[str] = []
        for entry in guilds:
            try:
                channels = self.list_channels(entry["id"])
            except DiscordBotError:
                if guild_name:
                    raise
                continue
            guild_label = str(entry.get("name") or entry["id"])
            for channel in channels:
                if types is not None and channel.get("type") not in types:
                    continue
                name = str(channel.get("name") or "")
                available.append(name)
                item = {
                    "id": channel["id"],
                    "name": name,
                    "type": channel.get("type"),
                    "guild_id": entry["id"],
                    "guild_name": guild_label,
                }
                if name.strip().lower() == wanted_low:
                    exact.append(item)
                elif wanted_key and channel_key(name) == wanted_key:
                    loose.append(item)

        matches = exact or loose
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            servers = ", ".join(
                sorted({m.get("guild_name") or m["guild_id"] for m in matches})
            )
            raise DiscordBotError(
                f"More than one Discord {label} matches '{raw[:60]}' (in {servers}). "
                "Include the server name or set a default server in Settings."
            )
        where = f" in {guild_name}" if guild_name else ""
        hint = ""
        if available:
            hint = " Available: " + ", ".join(available[:10]) + "."
        raise DiscordBotError(
            f"I couldn't find a Discord {label} called '{raw[:60]}'{where}.{hint}"
        )

    # -- messages ----------------------------------------------------------

    def send_message(
        self,
        channel: str,
        content: str,
        *,
        guild: str = "",
        reply_to: str | None = None,
    ) -> dict[str, Any]:
        self._require_enabled()
        text = str(content or "").strip()
        if not text:
            raise DiscordBotError("Tell me what message to send on Discord.")
        if len(text) > MESSAGE_MAX_LENGTH:
            raise DiscordBotError(
                f"Discord messages can be at most {MESSAGE_MAX_LENGTH} characters "
                f"(that one is {len(text)})."
            )
        target = self.resolve_channel(
            channel, guild=guild, types=TEXT_CHANNEL_TYPES, label="text channel"
        )
        # Never let assistant-composed text ping @everyone, roles, or users.
        body: dict[str, Any] = {
            "content": text,
            "allowed_mentions": {"parse": [], "replied_user": False},
        }
        if reply_to:
            body["message_reference"] = {"message_id": str(reply_to)}
        result = self._checked("POST", f"/channels/{target['id']}/messages", body=body)
        result = result if isinstance(result, dict) else {}
        preview = text if len(text) <= 120 else text[:117] + "..."
        return {
            "ok": True,
            "channel_id": target["id"],
            "channel_name": target["name"],
            "message_id": str(result.get("id") or ""),
            "message": f"Sent to #{target['name']} on Discord: {preview}",
        }

    def read_messages(
        self, channel: str, *, guild: str = "", limit: int = 5
    ) -> dict[str, Any]:
        self._require_enabled()
        try:
            count = int(limit)
        except (TypeError, ValueError):
            count = 5
        count = max(1, min(20, count))
        target = self.resolve_channel(
            channel, guild=guild, types=TEXT_CHANNEL_TYPES, label="text channel"
        )
        payload = self._checked(
            "GET", f"/channels/{target['id']}/messages", params={"limit": count}
        )
        messages: list[dict[str, str]] = []
        lines: list[str] = []
        for entry in payload if isinstance(payload, list) else []:
            if not isinstance(entry, dict):
                continue
            author = entry.get("author") if isinstance(entry.get("author"), dict) else {}
            name = str(
                author.get("global_name") or author.get("username") or "unknown"
            ).strip()
            content = " ".join(str(entry.get("content") or "").split()).strip()
            if not content:
                if entry.get("attachments"):
                    content = "[attachment]"
                elif entry.get("sticker_items"):
                    content = "[sticker]"
                else:
                    continue
            preview = content if len(content) <= 150 else content[:147] + "..."
            messages.append(
                {
                    "id": str(entry.get("id") or ""),
                    "author": name,
                    "content": preview,
                    "timestamp": str(entry.get("timestamp") or ""),
                }
            )
            lines.append(f"{name}: {preview}")
        if not lines:
            message = f"No messages found in #{target['name']} on Discord."
        else:
            message = (
                f"Last {len(lines)} message(s) in #{target['name']} on Discord: "
                + "; ".join(lines)
            )
            if len(message) > 900:
                message = message[:897] + "..."
        return {
            "ok": True,
            "channel_id": target["id"],
            "channel_name": target["name"],
            "messages": messages,
            "message": message,
        }

    def delete_last_message(self, channel: str, *, guild: str = "") -> dict[str, Any]:
        self._require_enabled()
        target = self.resolve_channel(
            channel, guild=guild, types=TEXT_CHANNEL_TYPES, label="text channel"
        )
        me = self.bot_user()
        my_id = str(me.get("id") or "")
        payload = self._checked(
            "GET", f"/channels/{target['id']}/messages", params={"limit": 50}
        )
        found: dict[str, Any] | None = None
        for entry in payload if isinstance(payload, list) else []:
            if not isinstance(entry, dict):
                continue
            author = entry.get("author") if isinstance(entry.get("author"), dict) else {}
            if my_id and str(author.get("id") or "") == my_id:
                found = entry
                break
        if found is None:
            raise DiscordBotError(
                f"I couldn't find a recent message from me in #{target['name']} to delete."
            )
        message_id = str(found.get("id") or "")
        self._checked(
            "DELETE", f"/channels/{target['id']}/messages/{message_id}"
        )
        return {
            "ok": True,
            "channel_id": target["id"],
            "channel_name": target["name"],
            "message_id": message_id,
            "message": f"Deleted my last message in #{target['name']} on Discord.",
        }

    def create_invite(
        self,
        channel: str,
        *,
        guild: str = "",
        max_age: int = 3600,
        max_uses: int = 0,
    ) -> dict[str, Any]:
        self._require_enabled()
        target = self.resolve_channel(
            channel, guild=guild, types=TEXT_CHANNEL_TYPES, label="text channel"
        )
        data = self._checked(
            "POST",
            f"/channels/{target['id']}/invites",
            body={
                "max_age": int(max_age),
                "max_uses": int(max_uses),
                "temporary": False,
                "unique": True,
            },
        )
        data = data if isinstance(data, dict) else {}
        code = str(data.get("code") or "").strip()
        if not code:
            raise DiscordBotError("Discord did not return an invite code.")
        url = f"https://discord.gg/{code}"
        return {
            "ok": True,
            "code": code,
            "url": url,
            "channel_id": target["id"],
            "channel_name": target["name"],
            "message": f"Created an invite to #{target['name']} on Discord: {url}",
        }

    def create_channel(
        self, name: str, *, guild: str = "", kind: str = "text"
    ) -> dict[str, Any]:
        self._require_enabled()
        raw = str(name or "").strip()
        if not raw:
            raise DiscordBotError("Tell me what to name the new Discord channel.")
        cleaned = re.sub(r"[^a-z0-9_-]+", "-", raw.lower().replace(" ", "-"))
        cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-_")[:100]
        if len(cleaned) < 2:
            raise DiscordBotError(
                "Discord channel names need at least two letters or numbers."
            )
        guild_name = str(guild or "").strip()
        if not guild_name:
            guild_name = str(self.config().get("default_guild") or "").strip()
        resolved = self.resolve_guild(guild_name)
        if resolved is None:
            raise DiscordBotError(
                "The Discord bot isn't in any servers yet. Copy the bot invite link "
                "in Jarvis Pilot Settings to add it."
            )
        channel_type = 2 if str(kind or "").strip().lower() == "voice" else 0
        data = self._checked(
            "POST",
            f"/guilds/{resolved['id']}/channels",
            body={"name": cleaned, "type": channel_type},
        )
        data = data if isinstance(data, dict) else {}
        final_name = str(data.get("name") or cleaned)
        label = "voice channel" if channel_type == 2 else "text channel"
        server_label = str(resolved.get("name") or resolved["id"])
        return {
            "ok": True,
            "channel_id": str(data.get("id") or ""),
            "name": final_name,
            "guild_id": resolved["id"],
            "guild_name": server_label,
            "message": f"Created {label} #{final_name} in {server_label} on Discord.",
        }


__all__ = [
    "API_BASE",
    "BOT_PERMISSIONS",
    "DiscordBotClient",
    "DiscordBotError",
    "MESSAGE_MAX_LENGTH",
    "TEXT_CHANNEL_TYPES",
    "VOICE_CHANNEL_TYPES",
    "bot_invite_url",
    "bot_token_error",
    "bot_token_path",
    "channel_key",
    "clean_bot_token",
    "config_home",
    "has_bot_token",
    "is_snowflake",
    "is_valid_bot_token",
    "load_bot_config",
    "read_bot_token",
    "redact_token",
]
