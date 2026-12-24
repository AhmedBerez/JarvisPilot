"""Hybrid LLM/vision router for Jarvis.

A lightweight OpenAI-compatible proxy on 127.0.0.1 that both OpenJarvis
(via its OpenAI-compatible engine pointed at this router) and
``screen_click.py`` vision calls go through.  Routing order:

  Local-only  ``~/.openjarvis/router_state.json`` local_only state skips
              every remote provider.
  Custom      user-supplied OpenAI-compatible API and model configured in
              Settings (``integrations.json`` + private ``custom_api_key.json``),
              tried first whenever switched on (unless local-only is active).
              Works for localhost endpoints without an internet probe.
  Tier 1      ``gemini-3.8-flash`` via Google's OpenAI-compatible endpoint
              (``GEMINI_API_KEY``, 5 s timeout, reasoning low, never minimal)
  Tier 2      ``google/gemma-4-31b-it:free`` via OpenRouter
              (``OPENROUTER_API_KEY``) on Tier-1 failure / 429 / 5xx
              Tiers 1-2 stay dormant unless ``JARVIS_CLOUD_TIERS=1`` and the
              cached internet probe (1.5 s TCP, 10 s TTL) succeeds.
  Local       default 100% local two-model routing: ``qwen3.5:2b`` for
              everyday chat/tools/vision and ``qwen3.5:9b`` for hard tasks.
              With cloud tiers enabled, failures fall back to Ollama
              ``qwen3.5:9b`` (vision: the configured vision model), blocked
              while a game is active.

Secrets are read from environment variables, an untracked ``.env``
(``$JARVIS_ENV_FILE``, ``~/.openjarvis/.env``, ``~/JarvisWorkspace/.env``),
or the owner-only ``custom_api_key.json`` private file, and are never logged,
returned, or spoken by this module.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

DEFAULT_PORT = 11435
GEMINI_MODEL = "gemini-3.8-flash"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
OPENROUTER_MODEL = "google/gemma-4-31b-it:free"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
OLLAMA_DEFAULT_MODEL = "qwen3.5:9b"
VISION_DEFAULT_MODEL = "qwen2.5vl:7b"
CUSTOM_PROVIDER = "custom"
_CUSTOM_TIMEOUT = 20.0
_CUSTOM_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,119}$")
_CUSTOM_DOTENV_KEY = "JARVIS_CUSTOM_API_KEY"
_GEMINI_TIMEOUT = 5.0
_OPENROUTER_TIMEOUT = 10.0
_PROBE_TTL = 10.0
_CREATE_NO_WINDOW = 0x08000000
_MAX_BODY_BYTES = 8 * 1024 * 1024
_STATE_WRITE_LOCK = threading.RLock()
_SPAWN_LOCK_STALE_SECONDS = 12.0


class RouterUpstreamError(Exception):
    def __init__(self, message: str, *, status: int | None = None, tier: int = 0):
        super().__init__(message)
        self.status = status
        self.tier = tier


class RouterExhausted(Exception):
    def __init__(self, attempts: list[dict[str, Any]]):
        super().__init__("all router tiers failed")
        self.attempts = attempts


def config_root() -> Path:
    home = os.environ.get("OPENJARVIS_HOME", "").strip()
    if home:
        return Path(home).expanduser().resolve()
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return (Path(xdg).expanduser() / "openjarvis").resolve()
    return (Path.home() / ".openjarvis").resolve()


def router_port() -> int:
    try:
        port = int(os.environ.get("JARVIS_ROUTER_PORT", DEFAULT_PORT))
    except ValueError:
        return DEFAULT_PORT
    return port if 1 <= port <= 65535 else DEFAULT_PORT


def router_base_url() -> str:
    return f"http://127.0.0.1:{router_port()}"


def state_path(path: str | Path | None = None) -> Path:
    if path:
        return Path(path).expanduser()
    override = os.environ.get("JARVIS_ROUTER_STATE", "").strip()
    if override:
        return Path(override).expanduser()
    return config_root() / "router_state.json"


def load_state(path: str | Path | None = None) -> dict[str, Any]:
    target = state_path(path)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return {
                "local_only": bool(payload.get("local_only", False)),
                "force_big": bool(payload.get("force_big", False)),
            }
    except Exception:
        pass
    return {"local_only": False, "force_big": False}


def _atomic_write_text(
    target: Path, text: str, *, private: bool = False
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    temporary = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        if private:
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
                            creationflags=_CREATE_NO_WINDOW,
                            check=False,
                        )
                    except Exception:
                        pass
        os.replace(temporary, target)
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _write_state(payload: dict[str, Any], path: str | Path | None = None) -> dict[str, Any]:
    target = state_path(path)
    full = {
        "local_only": bool(payload.get("local_only", False)),
        "force_big": bool(payload.get("force_big", False)),
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    with _STATE_WRITE_LOCK:
        _atomic_write_text(target, json.dumps(full, indent=2) + "\n")
    return full


def set_local_only(value: bool, path: str | Path | None = None) -> dict[str, Any]:
    state = load_state(path)
    return _write_state({"local_only": bool(value), "force_big": state.get("force_big", False)}, path)


def set_force_big(value: bool, path: str | Path | None = None) -> dict[str, Any]:
    state = load_state(path)
    return _write_state({"local_only": state.get("local_only", False), "force_big": bool(value)}, path)


_STATE_CACHE: tuple[int, dict[str, Any]] | None = None


def _cached_state() -> dict[str, Any]:
    global _STATE_CACHE
    target = state_path()
    try:
        mtime = target.stat().st_mtime_ns
    except OSError:
        return {"local_only": False, "force_big": False}
    if _STATE_CACHE is not None and _STATE_CACHE[0] == mtime:
        return dict(_STATE_CACHE[1])
    state = load_state(target)
    _STATE_CACHE = (mtime, dict(state))
    return state


def _is_local_only() -> bool:
    return bool(_cached_state().get("local_only", False))


def _force_big_requested() -> bool:
    return bool(_cached_state().get("force_big", False))


# ---------------------------------------------------------------------------
# Secrets (presence reporting only — values never leave this module's calls)
# ---------------------------------------------------------------------------


def _dotenv_candidates() -> list[Path]:
    candidates: list[Path] = []
    override = os.environ.get("JARVIS_ENV_FILE", "").strip()
    if override:
        candidates.append(Path(override).expanduser())
    candidates.append(config_root() / ".env")
    workspace = os.environ.get("JARVIS_WORKSPACE", "").strip()
    candidates.append((Path(workspace).expanduser() if workspace else Path.home() / "JarvisWorkspace") / ".env")
    candidates.append(Path.cwd() / ".env")
    seen: set[Path] = set()
    out: list[Path] = []
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except Exception:
            resolved = candidate
        if resolved not in seen:
            seen.add(resolved)
            out.append(candidate)
    return out


_DOTENV_CACHE: dict[str, tuple[tuple[int, int], dict[str, str]]] = {}


def _read_dotenv() -> dict[str, str]:
    values: dict[str, str] = {}
    active: set[str] = set()
    for candidate in _dotenv_candidates():
        try:
            key = str(candidate)
            active.add(key)
            stat = candidate.stat()
            if not candidate.is_file():
                continue
            signature = (stat.st_mtime_ns, stat.st_size)
            cached = _DOTENV_CACHE.get(key)
            if cached is not None and cached[0] == signature:
                parsed = cached[1]
            else:
                parsed = {}
                for line in candidate.read_text(
                    encoding="utf-8", errors="ignore"
                ).splitlines():
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    name, _, value = line.partition("=")
                    name = name.strip().removeprefix("export ").strip()
                    if name in {"GEMINI_API_KEY", "OPENROUTER_API_KEY", _CUSTOM_DOTENV_KEY}:
                        parsed[name] = value.strip().strip('"').strip("'")
                _DOTENV_CACHE[key] = (signature, parsed)
        except OSError:
            continue
        for name, value in parsed.items():
            if name not in values:
                values[name] = value
    for stale in [key for key in _DOTENV_CACHE if key not in active]:
        _DOTENV_CACHE.pop(stale, None)
    return values


def _read_custom_key_file() -> str:
    """Read the custom API key from the owner-only private JSON file."""
    try:
        payload = json.loads(
            (config_root() / "custom_api_key.json").read_text(encoding="utf-8")
        )
        if isinstance(payload, dict):
            return str(payload.get("api_key") or "").strip()
    except Exception:
        pass
    return ""


def get_api_keys() -> dict[str, dict[str, Any]]:
    """Presence/source report per provider.  Secret values are returned too
    (for internal callers only) — never log or serialize this dict."""
    file_values = _read_dotenv()
    report: dict[str, dict[str, Any]] = {}
    for provider, env_name in (
        ("gemini", "GEMINI_API_KEY"),
        ("openrouter", "OPENROUTER_API_KEY"),
        ("custom", _CUSTOM_DOTENV_KEY),
    ):
        env_value = os.environ.get(env_name, "").strip()
        file_value = _read_custom_key_file() if provider == "custom" else ""
        if env_value:
            report[provider] = {"present": True, "source": "env", "value": env_value}
        elif file_values.get(env_name):
            report[provider] = {"present": True, "source": "dotenv", "value": file_values[env_name]}
        elif file_value:
            report[provider] = {"present": True, "source": "file", "value": file_value}
        else:
            report[provider] = {"present": False, "source": "missing", "value": None}
    return report


def key_status() -> dict[str, Any]:
    """Safe-to-log summary: presence and source only, never values."""
    return {
        provider: {"present": bool(info["present"]), "source": info["source"]}
        for provider, info in get_api_keys().items()
    }


def _registry_env_value(name: str) -> str:
    try:
        import winreg

        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, "Environment") as key:
                    value, _kind = winreg.QueryValueEx(key, name)
                    if str(value).strip():
                        return str(value).strip()
            except OSError:
                continue
    except Exception:
        pass
    return ""


def provision_env_file(path: str | Path | None = None) -> dict[str, Any]:
    """Write found keys to ~/.openjarvis/.env (values never returned/logged).

    Sources in order: process env, HKCU registry, HKLM registry, existing
    .env file.  Only keys actually found are written.  Also ensures the
    config directory's .gitignore excludes .env.
    """
    target = Path(path).expanduser() if path else config_root() / ".env"
    existing = _read_dotenv()
    found: dict[str, str] = {}
    written: list[str] = []
    dotenv_names = (
        ("GEMINI_API_KEY", "gemini"),
        ("OPENROUTER_API_KEY", "openrouter"),
        (_CUSTOM_DOTENV_KEY, "custom"),
    )
    for env_name, report_name in dotenv_names:
        value = os.environ.get(env_name, "").strip() or _registry_env_value(env_name) or existing.get(env_name, "")
        if value:
            found[report_name] = "env/registry/file"
            written.append(env_name)
            existing[env_name] = value
    if written:
        target.parent.mkdir(parents=True, exist_ok=True)
        body = "".join(f"{name}={existing[name]}\n" for name, _report in dotenv_names if existing.get(name))
        with _STATE_WRITE_LOCK:
            _atomic_write_text(target, body, private=True)
    # Keep .env out of any repo rooted at the config dir.
    try:
        gitignore = target.parent / ".gitignore"
        current = gitignore.read_text(encoding="utf-8") if gitignore.is_file() else ""
        if ".env" not in [line.strip() for line in current.splitlines()]:
            gitignore.write_text((current.rstrip() + "\n.env\n") if current else ".env\n", encoding="utf-8")
    except OSError:
        pass
    return {"path": str(target), "written": written, "found": found, "present": bool(written)}


# ---------------------------------------------------------------------------
# Internet probe (cached)
# ---------------------------------------------------------------------------

_INTERNET_CACHE: tuple[float, bool] | None = None


def _probe_internet() -> bool:
    try:
        with socket.create_connection(("generativelanguage.googleapis.com", 443), timeout=1.5):
            return True
    except OSError:
        return False


def internet_available(*, force_refresh: bool = False) -> bool:
    global _INTERNET_CACHE
    now = time.monotonic()
    if not force_refresh and _INTERNET_CACHE is not None and now - _INTERNET_CACHE[0] < _PROBE_TTL:
        return _INTERNET_CACHE[1]
    result = _probe_internet()
    _INTERNET_CACHE = (now, result)
    return result


def _cached_internet_available() -> bool:
    """Return the last probe result without blocking on network I/O."""
    return bool(_INTERNET_CACHE[1]) if _INTERNET_CACHE is not None else False


_LOCAL_MODEL_CACHE: tuple[tuple[str, int, int], str] | None = None


def _local_model_name() -> str:
    global _LOCAL_MODEL_CACHE
    env_model = os.environ.get("JARVIS_LOCAL_MODEL", "").strip()
    if env_model:
        return env_model
    try:
        import tomllib

        config_path = config_root() / "config.toml"
        stat = config_path.stat()
        signature = (str(config_path), stat.st_mtime_ns, stat.st_size)
        if _LOCAL_MODEL_CACHE is not None and _LOCAL_MODEL_CACHE[0] == signature:
            return _LOCAL_MODEL_CACHE[1]
        if config_path.is_file():
            payload = tomllib.loads(config_path.read_text(encoding="utf-8"))
            model = str((payload.get("intelligence") or {}).get("default_model") or "").strip()
            if model:
                _LOCAL_MODEL_CACHE = (signature, model)
                return model
    except Exception:
        pass
    return OLLAMA_DEFAULT_MODEL


def _vision_local_model() -> str:
    env_model = os.environ.get("JARVIS_VISION_MODEL", "").strip()
    if env_model:
        return env_model
    try:
        import screen_click

        if screen_click.vision_model_present(VISION_DEFAULT_MODEL):
            return VISION_DEFAULT_MODEL
        selected = screen_click.select_vision_model()
        if selected:
            return selected
    except Exception:
        pass
    return VISION_DEFAULT_MODEL


def _valid_custom_base_url(value: str) -> bool:
    text = str(value or "").strip()
    if not text or len(text) > 400 or any(ch.isspace() or ord(ch) < 32 for ch in text):
        return False
    try:
        from urllib.parse import urlparse

        parsed = urlparse(text)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except Exception:
        return False
    if parsed.scheme not in {"http", "https"} or not host:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.query or parsed.fragment:
        return False
    if parsed.scheme == "http" and host not in {"127.0.0.1", "localhost", "::1"}:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    return True


def custom_chat_endpoint(base_url: str) -> str:
    """Turn a base URL (for example https://host/v1) into a chat URL."""
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def _read_integrations_file() -> dict[str, Any]:
    try:
        payload = json.loads(
            (config_root() / "integrations.json").read_text(encoding="utf-8")
        )
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _custom_enabled_flag(integrations: dict[str, Any]) -> bool:
    raw = os.environ.get("JARVIS_CUSTOM_API_ENABLED")
    if raw is not None and str(raw).strip():
        return str(raw).strip().lower() in {"1", "true", "yes", "on"}
    value = integrations.get("custom_api_enabled")
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _custom_provider_config() -> dict[str, Any]:
    """Resolve the user's custom OpenAI-compatible API settings.

    Internal only: the returned dict contains the API key for outbound calls.
    Use ``custom_provider_status()`` for anything logged or returned over HTTP.
    """
    integrations = _read_integrations_file()
    base_url = (
        os.environ.get("JARVIS_CUSTOM_API_BASE_URL", "").strip()
        or str(integrations.get("custom_api_base_url") or "").strip()
    )
    model = (
        os.environ.get("JARVIS_CUSTOM_API_MODEL", "").strip()
        or str(integrations.get("custom_api_model") or "").strip()
    )
    key_info = get_api_keys().get("custom") or {}
    configured = bool(
        base_url
        and model
        and _valid_custom_base_url(base_url)
        and _CUSTOM_MODEL_RE.match(model)
    )
    return {
        "enabled": _custom_enabled_flag(integrations),
        "base_url": base_url,
        "model": model,
        "configured": configured,
        "endpoint": custom_chat_endpoint(base_url) if configured else "",
        "api_key": key_info.get("value") if key_info.get("present") else None,
        "key_source": key_info.get("source") or "missing",
    }


def custom_provider_status() -> dict[str, Any]:
    """Safe-to-log custom provider summary (never includes the API key)."""
    cfg = _custom_provider_config()
    configured = bool(cfg["configured"])
    return {
        "enabled": bool(cfg["enabled"]),
        "configured": configured,
        "model": cfg["model"] if configured else "",
        "key_present": bool(cfg.get("api_key")),
        "key_source": cfg.get("key_source") or "missing",
    }


def _custom_model_name() -> str:
    cfg = _custom_provider_config()
    if cfg["enabled"] and cfg["configured"]:
        return str(cfg["model"])
    return ""


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", **headers}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        raise RouterUpstreamError(f"HTTP {exc.code}: {detail}".strip(), status=int(exc.code)) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RouterUpstreamError(f"{type(exc).__name__}: {exc}") from exc
    except Exception as exc:
        raise RouterUpstreamError(f"{type(exc).__name__}: {exc}") from exc


def _normalize_cloud_response(data: dict[str, Any], model_used: str) -> dict[str, Any]:
    choices = data.get("choices") or []
    if not choices:
        raise RouterUpstreamError("empty choices in upstream response")
    return {
        "id": data.get("id") or f"chatcmpl-{int(time.time())}",
        "object": "chat.completion",
        "created": int(data.get("created") or time.time()),
        "model": model_used,
        "choices": choices,
        "usage": data.get("usage") or {},
    }


def _call_custom(
    messages, tools, *,
    max_tokens=None, temperature=None, timeout=_CUSTOM_TIMEOUT,
):
    """Call the user's own OpenAI-compatible chat completions API."""
    cfg = _custom_provider_config()
    if not cfg["configured"] or not cfg["base_url"] or not cfg["model"]:
        raise RouterUpstreamError("custom API not configured", tier=CUSTOM_PROVIDER)
    payload: dict[str, Any] = {
        "model": cfg["model"],
        "messages": messages,
        "stream": False,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    if max_tokens:
        payload["max_tokens"] = int(max_tokens)
    if temperature is not None:
        payload["temperature"] = temperature
    headers: dict[str, str] = {}
    key = cfg.get("api_key")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        data = _post_json(str(cfg["endpoint"]), payload, headers, timeout)
        return _normalize_cloud_response(data, str(cfg["model"]))
    except RouterUpstreamError as exc:
        exc.tier = CUSTOM_PROVIDER
        raise


def _call_gemini(messages, tools, *, reasoning="low", max_tokens=None, temperature=None, timeout=_GEMINI_TIMEOUT):
    key = get_api_keys()["gemini"]["value"]
    if not key:
        raise RouterUpstreamError("GEMINI_API_KEY not configured", tier=1)
    payload: dict[str, Any] = {
        "model": GEMINI_MODEL,
        "messages": messages,
        "reasoning_effort": reasoning if reasoning in {"low", "high"} else "low",
        "stream": False,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    if max_tokens:
        payload["max_tokens"] = int(max_tokens)
    if temperature is not None:
        payload["temperature"] = temperature
    try:
        data = _post_json(GEMINI_URL, payload, {"Authorization": f"Bearer {key}"}, timeout)
    except RouterUpstreamError as exc:
        exc.tier = 1
        raise
    return _normalize_cloud_response(data, GEMINI_MODEL)


def _call_openrouter(messages, tools, *, reasoning="low", max_tokens=None, temperature=None, timeout=_OPENROUTER_TIMEOUT):
    key = get_api_keys()["openrouter"]["value"]
    if not key:
        raise RouterUpstreamError("OPENROUTER_API_KEY not configured", tier=2)
    payload: dict[str, Any] = {
        "model": OPENROUTER_MODEL,
        "messages": messages,
        "reasoning_effort": reasoning if reasoning in {"low", "high"} else "low",
        "stream": False,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    if max_tokens:
        payload["max_tokens"] = int(max_tokens)
    if temperature is not None:
        payload["temperature"] = temperature
    try:
        data = _post_json(
            OPENROUTER_URL,
            payload,
            {"Authorization": f"Bearer {key}", "X-Title": "Jarvis Router"},
            timeout,
        )
    except RouterUpstreamError as exc:
        exc.tier = 2
        raise
    return _normalize_cloud_response(data, OPENROUTER_MODEL)


def _ollama_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for message in messages or []:
        role = str(message.get("role", "user"))
        content = message.get("content")
        entry: dict[str, Any] = {"role": role}
        if isinstance(content, list):
            text_parts: list[str] = []
            images: list[str] = []
            for part in content:
                if not isinstance(part, dict):
                    text_parts.append(str(part))
                    continue
                if part.get("type") == "text":
                    text_parts.append(str(part.get("text", "")))
                elif part.get("type") == "image_url":
                    url = str((part.get("image_url") or {}).get("url", ""))
                    if url.startswith("data:") and "," in url:
                        images.append(url.split(",", 1)[1])
                    elif url:
                        images.append(url)
                else:
                    text_parts.append(str(part.get("text", "")))
            entry["content"] = "\n".join(p for p in text_parts if p)
            if images:
                entry["images"] = images
        else:
            entry["content"] = "" if content is None else str(content)
        if message.get("tool_calls"):
            entry["tool_calls"] = message["tool_calls"]
        if message.get("tool_call_id") or role == "tool":
            entry["role"] = "tool"
        converted.append(entry)
    return converted


LIGHT_MODEL = "qwen3.5:2b"


def _light_model_name() -> str:
    """Everyday model: JARVIS_LIGHT_MODEL override, else the built-in default."""
    env_model = os.environ.get("JARVIS_LIGHT_MODEL", "").strip()
    if env_model:
        return env_model
    return LIGHT_MODEL


def _heavy_model_name() -> str:
    env_model = os.environ.get("JARVIS_BIG_MODEL", "").strip()
    if env_model:
        return env_model
    return _local_model_name()


def _call_ollama_model(
    messages, tools, *, model, think=False, keep_alive="10m",
    max_tokens=None, temperature=None, timeout=600.0,
):
    host = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
    payload: dict[str, Any] = {
        "model": model,
        "messages": _ollama_messages(messages),
        "stream": False,
        "think": bool(think),
        "keep_alive": keep_alive,
    }
    options: dict[str, Any] = {}
    if temperature is not None:
        options["temperature"] = temperature
    if max_tokens:
        options["num_predict"] = int(max_tokens)
    if options:
        payload["options"] = options
    if tools:
        payload["tools"] = tools
    try:
        data = _post_json(f"{host}/api/chat", payload, {}, timeout)
    except RouterUpstreamError as exc:
        exc.tier = 3
        raise
    message = data.get("message") or {}
    tool_calls = []
    for index, call in enumerate(message.get("tool_calls") or []):
        fn = call.get("function") or {}
        arguments = fn.get("arguments")
        tool_calls.append({
            "id": f"call_{index}",
            "type": "function",
            "function": {
                "name": str(fn.get("name", "")),
                "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments or {}),
            },
        })
    return {
        "id": data.get("id") or f"chatcmpl-{int(time.time())}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": message.get("content") or "", **({"tool_calls": tool_calls} if tool_calls else {})},
            "finish_reason": "tool_calls" if tool_calls else "stop",
        }],
        "usage": {},
    }


def _call_ollama(messages, tools, *, vision=False, max_tokens=None, temperature=None, timeout=600.0):
    """Legacy single-model local call (cloud-mode Tier 3 fallback)."""
    if vision:
        try:
            import context_guard

            snapshot = context_guard.detect_game_mode()
            if snapshot.get("in_game"):
                raise RouterUpstreamError("blocked_in_game", status=403, tier=3)
        except RouterUpstreamError:
            raise
        except Exception:
            pass
        model = _vision_local_model()
        keep_alive: Any = 0
    else:
        model = _local_model_name()
        keep_alive = "10m"
    return _call_ollama_model(
        messages, tools, model=model, think=False, keep_alive=keep_alive,
        max_tokens=max_tokens, temperature=temperature, timeout=timeout,
    )


def _has_images(messages: list[dict[str, Any]]) -> bool:
    for message in messages or []:
        content = message.get("content")
        if isinstance(content, list) and any(
            isinstance(part, dict) and part.get("type") == "image_url" for part in content
        ):
            return True
    return False


_TIER_COOLDOWNS: dict[Any, float] = {}


def _reset_cooldowns() -> None:
    _TIER_COOLDOWNS.clear()


def _cooldown_active(tier: Any) -> bool:
    until = _TIER_COOLDOWNS.get(tier)
    return until is not None and time.monotonic() < until


def _trip_cooldown(tier: Any, exc: RouterUpstreamError) -> None:
    seconds = 300.0 if exc.status in {401, 403} else 60.0
    _TIER_COOLDOWNS[tier] = time.monotonic() + seconds


def _joined_text(messages: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    parts.append(str(part.get("text", "")))
    return "\n".join(parts)


_BIG_TRIGGER_RE = re.compile(r"\b(think hard|use big model|big model|deep reasoning|deep|complex)\b")
_CODING_RE = re.compile(
    r"\b(code|coding|debug|debugging|refactor|implement|function|script|compile|"
    r"bug fix|pull request|github|presentation|spreadsheet|report|slides)\b"
)


def _is_big_task(payload: dict[str, Any], messages: list[dict[str, Any]]) -> bool:
    if payload.get("deep_reasoning"):
        return True
    if str(payload.get("task_type", "")).lower() in {"coding", "debugging", "deep", "code", "big"}:
        return True
    if _force_big_requested():
        return True
    text = _joined_text(messages)
    low = text.lower()
    if _BIG_TRIGGER_RE.search(low) or _CODING_RE.search(low):
        return True
    if len(text) > 6000 or len(messages or []) > 14:
        return True
    return False


def _in_game() -> bool:
    try:
        import context_guard

        return bool(context_guard.detect_game_mode().get("in_game"))
    except Exception:
        return False


def _unload_all_models() -> list[str]:
    try:
        import context_guard

        return context_guard.unload_idle_models(keep_model=None)
    except Exception:
        return []


def _route_local_two_model(messages, tools, *, vision, payload, attempts):
    """100%-local routing: qwen3.5:2b default, qwen3.5:9b only for big tasks."""
    max_tokens = payload.get("max_tokens")
    temperature = payload.get("temperature")
    in_game = _in_game()
    joined = _joined_text(messages).lower()
    force_override = bool(payload.get("force") or payload.get("override")) or bool(
        re.search(r"\b(override|force)\b", joined)
    )
    light = _light_model_name()
    heavy = _heavy_model_name()
    if vision and in_game and not force_override:
        attempts.append({"tier": 1, "provider": "ollama", "model": light,
                         "status": 403, "error": "blocked_in_game"})
        raise RouterExhausted(attempts)
    big = (not vision) and _is_big_task(payload, messages)
    heavy_tried = False
    if big:
        if in_game and not force_override:
            attempts.append({"tier": 2, "provider": "ollama", "model": heavy,
                             "status": "blocked_in_game", "error": "blocked_in_game"})
            _unload_all_models()
        else:
            heavy_tried = True
            try:
                response = _call_ollama_model(
                    messages, tools, model=heavy, think=True,
                    keep_alive=0 if in_game else "60s",
                    max_tokens=max(int(max_tokens), 1024) if max_tokens else 1024,
                    temperature=temperature,
                )
                attempts.append({"tier": 2, "provider": "ollama", "model": heavy, "status": "ok"})
                response["router"] = {"tier": 2, "provider": "ollama", "model": heavy, "attempts": attempts}
                return response, response["router"]
            except RouterUpstreamError as exc:
                attempts.append({"tier": 2, "provider": "ollama", "model": heavy,
                                 "status": exc.status or "error", "error": str(exc)[:160]})
    try:
        response = _call_ollama_model(
            messages, tools, model=light, think=False,
            keep_alive=0 if in_game else "10m",
            max_tokens=max_tokens, temperature=temperature,
        )
        attempts.append({"tier": 1, "provider": "ollama", "model": light, "status": "ok"})
        response["router"] = {"tier": 1, "provider": "ollama", "model": light, "attempts": attempts}
        return response, response["router"]
    except RouterUpstreamError as exc:
        attempts.append({"tier": 1, "provider": "ollama", "model": light,
                         "status": exc.status or "error", "error": str(exc)[:160]})
        if not heavy_tried and not (in_game and not force_override):
            try:
                response = _call_ollama_model(
                    messages, tools, model=heavy, think=True,
                    keep_alive=0 if in_game else "60s",
                    max_tokens=max(int(max_tokens), 1024) if max_tokens else 1024,
                    temperature=temperature,
                )
                attempts.append({"tier": 2, "provider": "ollama", "model": heavy, "status": "ok"})
                response["router"] = {"tier": 2, "provider": "ollama", "model": heavy, "attempts": attempts}
                return response, response["router"]
            except RouterUpstreamError as exc2:
                attempts.append({"tier": 2, "provider": "ollama", "model": heavy,
                                 "status": exc2.status or "error", "error": str(exc2)[:160]})
        raise RouterExhausted(attempts) from exc


def route_chat(payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Route one OpenAI-style chat request through the 3-tier chain."""
    messages = payload.get("messages") or []
    tools = payload.get("tools") or None
    # Compatibility shim: OpenJarvis's NativeReAct agent speaks a *text*
    # protocol (Thought:/Action:/Final Answer:) and parses tool calls out of
    # the reply text.  When that system prompt is present, withhold the
    # native tools array so models follow the text protocol instead of
    # returning native tool_calls the agent would ignore.  Non-ReAct
    # OpenAI clients keep full native tool calling on every tier.
    _system_text = "\n".join(
        str(m.get("content") or "") for m in messages if isinstance(m, dict) and m.get("role") == "system"
    )
    if tools and "Action:" in _system_text and "Final Answer:" in _system_text:
        tools = None
    max_tokens = payload.get("max_tokens")
    temperature = payload.get("temperature")
    vision = bool(payload.get("vision")) or _has_images(messages)
    reasoning = payload.get("reasoning_effort")
    if reasoning not in {"low", "high"}:
        reasoning = "high" if (
            payload.get("deep_reasoning")
            or str(payload.get("task_type", "")).lower() in {"coding", "debugging", "deep", "code"}
        ) else "low"
    attempts: list[dict[str, Any]] = []
    # Optional user-supplied API/model: tried first whenever the user switched
    # it on, even with the built-in cloud tiers off.  It is not gated on the
    # Google connectivity probe so local/custom endpoints keep working offline.
    # The local_only override still wins and skips every remote provider.
    local_only = _is_local_only()
    cloud_enabled = os.environ.get("JARVIS_CLOUD_TIERS", "").strip().lower() in {"1", "true", "yes"}
    if not local_only:
        custom_cfg = _custom_provider_config()
        if custom_cfg["enabled"]:
            custom_model = str(custom_cfg["model"] or CUSTOM_PROVIDER)
            if not custom_cfg["configured"]:
                attempts.append({
                    "tier": CUSTOM_PROVIDER, "provider": CUSTOM_PROVIDER,
                    "model": custom_model, "status": "skipped_missing_config",
                })
            elif _cooldown_active(CUSTOM_PROVIDER):
                attempts.append({
                    "tier": CUSTOM_PROVIDER, "provider": CUSTOM_PROVIDER,
                    "model": custom_model, "status": "skipped_cooldown",
                })
            else:
                try:
                    response = _call_custom(
                        messages, tools,
                        max_tokens=max_tokens, temperature=temperature,
                    )
                    attempts.append({
                        "tier": CUSTOM_PROVIDER, "provider": CUSTOM_PROVIDER,
                        "model": custom_model, "status": "ok",
                    })
                    _TIER_COOLDOWNS.pop(CUSTOM_PROVIDER, None)
                    response["router"] = {
                        "tier": CUSTOM_PROVIDER, "provider": CUSTOM_PROVIDER,
                        "model": custom_model, "attempts": attempts,
                    }
                    return response, response["router"]
                except RouterUpstreamError as exc:
                    # Keep the custom provider's short cooldown (60 s) so a
                    # corrected key/URL in Settings takes effect quickly,
                    # including when the user saves without restarting.
                    _TIER_COOLDOWNS[CUSTOM_PROVIDER] = time.monotonic() + 60.0
                    attempts.append({
                        "tier": CUSTOM_PROVIDER, "provider": CUSTOM_PROVIDER,
                        "model": custom_model, "status": exc.status or "error",
                        "error": str(exc)[:160],
                    })

    # Phase 5 default: 100% local two-model routing.  The Phase 4 cloud
    # chain (Gemini -> OpenRouter -> local) remains available behind
    # JARVIS_CLOUD_TIERS=1 for explicit opt-in.
    if not cloud_enabled:
        return _route_local_two_model(
            messages, tools, vision=vision, payload=payload, attempts=attempts
        )

    online = cloud_enabled and not local_only and internet_available()
    keys = get_api_keys() if online else {}

    if online and keys["gemini"]["present"] and not _cooldown_active(1):
        try:
            response = _call_gemini(
                messages, tools, reasoning=reasoning,
                max_tokens=max_tokens, temperature=temperature,
            )
            attempts.append({"tier": 1, "provider": "gemini", "model": GEMINI_MODEL, "status": "ok"})
            _TIER_COOLDOWNS.pop(1, None)
            response["router"] = {"tier": 1, "provider": "gemini", "model": GEMINI_MODEL, "attempts": attempts}
            return response, response["router"]
        except RouterUpstreamError as exc:
            _trip_cooldown(1, exc)
            attempts.append({"tier": 1, "provider": "gemini", "model": GEMINI_MODEL,
                             "status": exc.status or "error", "error": str(exc)[:160]})
    elif online and keys["gemini"]["present"]:
        attempts.append({"tier": 1, "provider": "gemini", "model": GEMINI_MODEL, "status": "skipped_cooldown"})
    elif online:
        attempts.append({"tier": 1, "provider": "gemini", "model": GEMINI_MODEL, "status": "skipped_missing_key"})

    if online and keys["openrouter"]["present"] and not _cooldown_active(2):
        try:
            response = _call_openrouter(
                messages, tools, reasoning=reasoning,
                max_tokens=max_tokens, temperature=temperature,
            )
            attempts.append({"tier": 2, "provider": "openrouter", "model": OPENROUTER_MODEL, "status": "ok"})
            _TIER_COOLDOWNS.pop(2, None)
            response["router"] = {"tier": 2, "provider": "openrouter", "model": OPENROUTER_MODEL, "attempts": attempts}
            return response, response["router"]
        except RouterUpstreamError as exc:
            _trip_cooldown(2, exc)
            attempts.append({"tier": 2, "provider": "openrouter", "model": OPENROUTER_MODEL,
                             "status": exc.status or "error", "error": str(exc)[:160]})
    elif online and keys["openrouter"]["present"]:
        attempts.append({"tier": 2, "provider": "openrouter", "model": OPENROUTER_MODEL, "status": "skipped_cooldown"})
    elif online:
        attempts.append({"tier": 2, "provider": "openrouter", "model": OPENROUTER_MODEL, "status": "skipped_missing_key"})

    try:
        response = _call_ollama(
            messages, tools, vision=vision,
            max_tokens=max_tokens, temperature=temperature,
        )
        local_model = response.get("model") or _local_model_name()
        attempts.append({"tier": 3, "provider": "ollama", "model": local_model, "status": "ok"})
        response["router"] = {"tier": 3, "provider": "ollama", "model": local_model, "attempts": attempts}
        return response, response["router"]
    except RouterUpstreamError as exc:
        attempts.append({"tier": 3, "provider": "ollama", "model": _vision_local_model() if vision else _local_model_name(),
                         "status": exc.status or "error", "error": str(exc)[:160]})
        raise RouterExhausted(attempts) from exc


# ---------------------------------------------------------------------------
# HTTP server (loopback only)
# ---------------------------------------------------------------------------


def _models_payload() -> dict[str, Any]:
    ids = [_light_model_name(), _heavy_model_name(), GEMINI_MODEL, OPENROUTER_MODEL, _custom_model_name(), _local_model_name(), _vision_local_model(), "jarvis-auto"]
    seen: list[str] = []
    for model in ids:
        if model and model not in seen:
            seen.append(model)
    return {
        "object": "list",
        "data": [{"id": model, "object": "model", "owned_by": "jarvis-router"} for model in seen],
    }


class _Handler(BaseHTTPRequestHandler):
    server_version = "JarvisRouter/1.0"
    sys_version = ""
    timeout = 30.0

    def log_message(self, format, *args):  # silence access logs (no secrets anyway)
        pass

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass
        finally:
            self.close_connection = True

    def _host_allowed(self) -> bool:
        """Reject DNS-rebinding requests whose Host is not a loopback name."""
        host = str(self.headers.get("Host") or "").strip()
        if not host:
            return True
        name = host
        if host.startswith("["):
            name = host[1:].split("]", 1)[0]
        elif ":" in host:
            name = host.rsplit(":", 1)[0]
        return name.lower() in {"127.0.0.1", "localhost", "::1"}

    def _origin_allowed(self) -> bool:
        """Allow non-browser clients and same-origin loopback browser calls."""
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        try:
            from urllib.parse import urlparse

            parsed = urlparse(origin)
            port = int(self.server.server_address[1])
        except Exception:
            return False
        return (
            parsed.scheme == "http"
            and str(parsed.hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}
            and parsed.port == port
        )

    def do_GET(self) -> None:
        if not self._host_allowed():
            self._send_json(403, {"error": {"message": "forbidden host", "type": "invalid_request_error"}})
            return
        if self.path in {"/health", "/v1/health", "/"}:
            custom = custom_provider_status()
            models = [_light_model_name(), _heavy_model_name(), GEMINI_MODEL, OPENROUTER_MODEL]
            if custom["enabled"] and custom["configured"] and custom["model"]:
                models.append(custom["model"])
            self._send_json(200, {
                "ok": True,
                "local_only": _is_local_only(),
                "force_big": _force_big_requested(),
                "cloud_enabled": os.environ.get("JARVIS_CLOUD_TIERS", "").strip().lower() in {"1", "true", "yes"},
                "internet": _cached_internet_available(),
                "keys": key_status(),
                "custom_api": custom,
                "models": models,
            })
        elif self.path == "/v1/models":
            self._send_json(200, _models_payload())
        elif self.path == "/router/state":
            self._send_json(200, {"local_only": _is_local_only(), "keys": key_status(), "custom_api": custom_provider_status()})
        else:
            self._send_json(404, {"error": {"message": "not found", "type": "invalid_request_error"}})

    def do_POST(self) -> None:
        if not self._host_allowed() or not self._origin_allowed():
            self._send_json(403, {"error": {"message": "forbidden origin", "type": "invalid_request_error"}})
            return
        if self.path not in {"/v1/chat/completions", "/chat/completions"}:
            self._send_json(404, {"error": {"message": "not found", "type": "invalid_request_error"}})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            self._send_json(400, {"error": {"message": "invalid content length", "type": "invalid_request_error"}})
            return
        if length < 0 or length > _MAX_BODY_BYTES:
            self._send_json(413, {"error": {"message": "request body too large", "type": "invalid_request_error"}})
            return
        try:
            raw = self.rfile.read(length) if length else b""
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            self._send_json(400, {"error": {"message": "invalid JSON body", "type": "invalid_request_error"}})
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"error": {"message": "invalid JSON body", "type": "invalid_request_error"}})
            return
        try:
            response, _routing = route_chat(payload)
            self._send_json(200, response)
        except RouterExhausted as exc:
            blocked = any(a.get("error") == "blocked_in_game" for a in exc.attempts)
            self._send_json(
                403 if blocked else 502,
                {"error": {"message": "all router tiers failed", "type": "router_exhausted",
                           "attempts": exc.attempts}},
            )
        except Exception as exc:
            self._send_json(500, {"error": {"message": f"router error: {type(exc).__name__}", "type": "router_error"}})


def make_server(port: int | None = None) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", int(port if port is not None else router_port())), _Handler)
    server.daemon_threads = True
    return server


def health(timeout: float = 1.5) -> bool:
    try:
        timeout = max(0.2, min(float(timeout), 10.0))
        with urllib.request.urlopen(f"{router_base_url()}/health", timeout=timeout) as response:
            if response.status != 200:
                return False
            payload = json.loads(response.read(65536).decode("utf-8"))
            return isinstance(payload, dict) and payload.get("ok") is True
    except Exception:
        return False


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
        return True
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


def ensure_router_running(*, wait_seconds: float = 4.0) -> bool:
    """Start the router detached if it is not already serving."""
    if health(timeout=1.0):
        return True
    lock_path = config_root() / "router_spawn.lock"
    if not _acquire_spawn_lock(lock_path):
        deadline = time.monotonic() + max(0.5, float(wait_seconds))
        while time.monotonic() < deadline:
            if health(timeout=0.5):
                return True
            time.sleep(0.2)
        return health(timeout=0.7)
    try:
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        try:
            subprocess.Popen(
                [sys.executable, "-X", "utf8", "-B", str(Path(__file__).resolve()), "--serve"],
                env=env,
                cwd=str(config_root()) if config_root().is_dir() else None,
                stdin=subprocess.DEVNULL,
                creationflags=_CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
        except Exception:
            return False
        deadline = time.monotonic() + max(0.5, float(wait_seconds))
        while time.monotonic() < deadline:
            if health(timeout=0.7):
                return True
            time.sleep(0.25)
        return health(timeout=1.0)
    finally:
        _release_spawn_lock(lock_path)


def _main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis hybrid LLM router (Phase 4)")
    parser.add_argument("--serve", action="store_true", help="serve HTTP on 127.0.0.1")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--status", action="store_true", help="print config presence/state (no secrets)")
    parser.add_argument("--provision", action="store_true", help="write found env/registry keys to ~/.openjarvis/.env")
    parser.add_argument("--local", action="store_true", help="set local_only=True")
    parser.add_argument("--online", action="store_true", help="set local_only=False")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.local:
        set_local_only(True)
    if args.online:
        set_local_only(False)
    if args.provision:
        provisioned = provision_env_file()
        print(json.dumps(provisioned, indent=2) if args.json else str(provisioned))
        if not args.serve:
            return 0
    if args.status or not args.serve:
        status = {
            "local_only": _is_local_only(),
            "internet": internet_available(),
            "keys": key_status(),
            "custom_api": custom_provider_status(),
            "models": [GEMINI_MODEL, OPENROUTER_MODEL, _custom_model_name(), _local_model_name()],
            "base_url": router_base_url(),
            "running": health(timeout=1.0),
        }
        print(json.dumps(status, indent=2) if args.json else str(status))
        if not args.serve:
            return 0
    server = make_server(args.port)
    print(f"jarvis-router listening on 127.0.0.1:{server.server_address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
