"""Phase 1 optimizer for the local OpenJarvis voice stack.

Applies a small, reversible set of voice-first settings:
  * config.toml: 8k context values are in env; cap max_tokens and max_turns
  * user environment: one Ollama model, one parallel slot, 8k context, 10m keep-alive
  * verifies Whisper VAD, warm-worker caching, and voice prompt rules

The script is idempotent and backs up config.toml before the first change.
Run it with the OpenJarvis virtualenv Python.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000

DESIRED_ENV = {
    "OLLAMA_CONTEXT_LENGTH": "8192",
    "OLLAMA_KEEP_ALIVE": "10m",
    "OLLAMA_MAX_LOADED_MODELS": "1",
    "OLLAMA_NUM_PARALLEL": "1",
    "OLLAMA_FLASH_ATTENTION": "1",
    "OLLAMA_KV_CACHE_TYPE": "q8_0",
    "JARVIS_NUM_CTX": "8192",
    "JARVIS_WORKER_IDLE_SECONDS": "300",
}

DESIRED_CONFIG = {
    "intelligence": {"max_tokens": "512", "preferred_engine": '"vllm"'},
    "agent": {"max_turns": "6"},
    "engine.vllm": {"host": '"http://127.0.0.1:11435"'},
}

VOICE_PROMPT_RULES = (
    "Final answers are read aloud. Keep them to one or two short sentences.",
    "Do not read code, markdown, tables, or URLs aloud",
)


def config_root() -> Path:
    home = os.environ.get("OPENJARVIS_HOME", "").strip()
    if home:
        return Path(home).expanduser().resolve()
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return (Path(xdg).expanduser() / "openjarvis").resolve()
    return (Path.home() / ".openjarvis").resolve()


def config_path() -> Path:
    return config_root() / "config.toml"


def workspace() -> Path:
    return Path(__file__).resolve().parent


def _nvidia() -> dict:
    try:
        completed = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,driver_version",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=3,
            creationflags=CREATE_NO_WINDOW,
        )
        name, total, driver = [part.strip() for part in completed.stdout.splitlines()[0].split(",")]
        return {"name": name, "vram_mb": int(float(total)), "driver": driver}
    except Exception:
        return {}


def _ram_gb() -> float:
    try:
        import psutil

        return round(psutil.virtual_memory().total / (1024**3), 1)
    except Exception:
        return 0.0


def _section_bounds(lines: list[str], section: str) -> tuple[int, int] | None:
    header = f"[{section}]"
    start = None
    for index, line in enumerate(lines):
        if line.strip() == header:
            start = index
            break
    if start is None:
        return None
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if lines[index].lstrip().startswith("["):
            end = index
            break
    return start, end


def _set_config_value(text: str, section: str, key: str, value: str) -> tuple[str, bool]:
    lines = text.splitlines()
    bounds = _section_bounds(lines, section)
    if bounds is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"[{section}]")
        lines.append(f"{key} = {value}")
    else:
        start, end = bounds
        pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
        replaced = False
        for index in range(start + 1, end):
            if pattern.match(lines[index]):
                lines[index] = f"{key} = {value}"
                replaced = True
                break
        if not replaced:
            lines.insert(start + 1, f"{key} = {value}")
    new_text = "\n".join(lines).rstrip() + "\n"
    return new_text, new_text != text


def _read_user_env() -> dict[str, str]:
    try:
        import winreg

        values: dict[str, str] = {}
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            index = 0
            while True:
                try:
                    name, value, _kind = winreg.EnumValue(key, index)
                except OSError:
                    break
                values[name] = str(value)
                index += 1
        return values
    except Exception:
        return {}


def _write_user_env(changes: dict[str, str]) -> list[str]:
    import ctypes
    import winreg

    written = []
    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE
    ) as key:
        for name, value in changes.items():
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
            written.append(name)
    try:
        ctypes.windll.user32.SendMessageTimeoutW(
            0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, None
        )
    except Exception:
        pass
    return written


def _check_whisper_vad() -> dict:
    try:
        import inspect

        from openjarvis.speech.faster_whisper import FasterWhisperBackend

        source = inspect.getsource(FasterWhisperBackend.transcribe)
        return {
            "vad_filter_always_on": '"vad_filter" in transcribe_params' in source,
            "hotwords_supported": FasterWhisperBackend.supports_hotwords,
        }
    except Exception as exc:
        return {"error": str(exc)}


def _check_prompt() -> dict:
    path = config_root() / "agents" / "native_react" / "system_prompt.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {"path": str(path), "exists": False, "missing_rules": list(VOICE_PROMPT_RULES)}
    return {
        "path": str(path),
        "exists": True,
        "missing_rules": [rule for rule in VOICE_PROMPT_RULES if rule.lower() not in text.lower()],
    }


def _check_worker_caching() -> dict:
    wake_dir = Path(os.environ.get("LOCALAPPDATA", "")) / "OpenJarvis" / "wake"
    worker = wake_dir / "jarvis_turn.py"
    if not worker.exists():
        return {"worker": str(worker), "exists": False}
    text = worker.read_text(encoding="utf-8", errors="ignore")
    match = re.search(r"^DEFAULT_IDLE_SECONDS\s*=\s*([\d.]+)", text, re.MULTILINE)
    listener = wake_dir / "jarvis_wake.py"
    listener_text = (
        listener.read_text(encoding="utf-8", errors="ignore")
        if listener.exists()
        else ""
    )
    return {
        "worker": str(worker),
        "exists": True,
        "warm_worker_serve_mode": "--serve" in text,
        "history_cap_6": "[-6:]" in text,
        "default_worker_idle_seconds": float(match.group(1)) if match else None,
        "game_mode_unload_hook": "detect_game_mode" in text,
        "wake_meta_written": "wake_age_seconds" in listener_text,
        "listener_game_unload": "unload_idle_models" in listener_text,
    }


def _check_tool_cap() -> dict:
    # Resolve the install via LOCALAPPDATA instead of hardcoding a user name.
    local = os.environ.get("LOCALAPPDATA", "")
    candidate = (
        Path(local)
        / "OpenJarvis"
        / "src"
        / "src"
        / "openjarvis"
        / "agents"
        / "native_react.py"
    )
    try:
        text = candidate.read_text(encoding="utf-8")
    except OSError:
        return {"path": str(candidate), "exists": False}
    return {
        "path": str(candidate),
        "exists": True,
        "observation_cap_chars": 4000 if "MAX_OBSERVATION_CHARS = 4000" in text else None,
        "cap_applied": "_observation_text(" in text,
    }


def _ensure_workspace_path() -> None:
    ws = str(workspace())
    if ws not in sys.path:
        sys.path.insert(0, ws)


def _check_fast_actions() -> dict:
    _ensure_workspace_path()
    try:
        import fast_actions

        return {
            "router": str(Path(fast_actions.__file__)),
            "goodnight_speech_present": "Good night, sir." in fast_actions._GOODNIGHT_SPEECH,
            "goodnight_script_present": (workspace() / "goodnight.ps1").exists(),
        }
    except Exception as exc:
        return {"error": str(exc)}


def _check_phase2() -> dict:
    _ensure_workspace_path()
    try:
        import permissions
        import process_manager
        import task_automator

        wake_text = ""
        worker = Path(os.environ.get("LOCALAPPDATA", "")) / "OpenJarvis" / "wake" / "jarvis_turn.py"
        if worker.is_file():
            wake_text = worker.read_text(encoding="utf-8", errors="ignore")
        return {
            "permissions_module": str(Path(permissions.__file__)),
            "process_manager_module": str(Path(process_manager.__file__)),
            "task_automator_module": str(Path(task_automator.__file__)),
            "custom_tasks_path": str(task_automator.custom_tasks_path()),
            "scheduler_db_path": str(task_automator.scheduler_db_path()),
            "protected_blocklist_present": {
                name: process_manager.is_protected(name)
                for name in ("System", "csrss.exe", "wininit.exe", "lsass.exe", "svchost.exe", "dwm.exe")
            },
            "worker_confirm_hook": "_voice_confirm_text" in wake_text,
            "worker_game_snapshot_before_fast": wake_text.find("detect_game_mode()") < wake_text.find("fast = fast_actions.handle(")
            if "fast = fast_actions.handle(" in wake_text
            else False,
        }
    except Exception as exc:
        return {"error": str(exc)}


def _check_phase3() -> dict:
    _ensure_workspace_path()
    import importlib.util

    packages = {
        name: importlib.util.find_spec(name) is not None
        for name in ("pptx", "docx", "openpyxl", "mss", "rapidocr_onnxruntime", "PIL", "pyautogui")
    }
    result: dict = {"packages": packages, "packages_ok": all(packages.values())}
    try:
        import screen_click

        result["vision_model"] = screen_click.select_vision_model()
        result["vision_model_present"] = screen_click.vision_model_present()
        try:
            monitors = screen_click.list_monitors()
            result["monitor_count"] = len(monitors)
            result["monitors"] = monitors
        except Exception as exc:
            result["monitor_count"] = None
            result["monitor_error"] = str(exc)
    except Exception as exc:
        result["screen_click_error"] = str(exc)
    try:
        config_text = config_path().read_text(encoding="utf-8")
        result["tools_enabled"] = {
            name: (f'"{name}"' in config_text)
            for name in ("create_document", "custom_task", "apply_patch", "close_app")
        }
    except OSError:
        result["tools_enabled"] = {}
    return result


def _check_phase4() -> dict:
    _ensure_workspace_path()
    try:
        import llm_router

        return {
            "router_module": str(Path(llm_router.__file__)),
            "base_url": llm_router.router_base_url(),
            "running": llm_router.health(timeout=1.0),
            "local_only": llm_router.load_state().get("local_only", False),
            "state_path": str(llm_router.state_path()),
            "keys": llm_router.key_status(),
            "custom_api": llm_router.custom_provider_status(),
            "models": [
                llm_router.GEMINI_MODEL,
                llm_router.OPENROUTER_MODEL,
                llm_router._custom_model_name(),
                llm_router._local_model_name(),
            ],
        }
    except Exception as exc:
        return {"error": str(exc)}


def apply(apply_env: bool, write_config: bool = True) -> dict:
    path = config_path()
    before = path.read_text(encoding="utf-8") if path.exists() else ""
    after = before
    changed_sections = []
    for section, values in DESIRED_CONFIG.items():
        for key, value in values.items():
            after, changed = _set_config_value(after, section, key, value)
            if changed:
                changed_sections.append(f"{section}.{key}")
    # Parse-validate the candidate before touching the user's file.
    import tomllib

    tomllib.loads(after)
    backup = ""
    if after != before and write_config:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            backup_path = path.with_name(
                f"config.toml.bak-{time.strftime('%Y%m%d-%H%M%S')}"
            )
            shutil.copy2(path, backup_path)
            backup = str(backup_path)
        import tempfile

        fd, temp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                handle.write(after)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            os.replace(temp_name, path)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    env_before = _read_user_env()
    env_changes = {
        name: value
        for name, value in DESIRED_ENV.items()
        if env_before.get(name) != value
    }
    written_env = _write_user_env(env_changes) if apply_env and env_changes else []

    return {
        "hardware": {
            "os": platform.platform(),
            "cpu": platform.processor(),
            "ram_gb": _ram_gb(),
            "gpu": _nvidia(),
        },
        "config_path": str(path),
        "config_changed": bool(after != before),
        "config_written": bool(after != before and write_config),
        "config_keys_changed": changed_sections,
        "config_backup": backup,
        "env_path": "HKCU\\Environment",
        "env_changes_required": env_changes,
        "env_written": written_env,
        "whisper": _check_whisper_vad(),
        "prompt": _check_prompt(),
        "worker": _check_worker_caching(),
        "tool_cap": _check_tool_cap(),
        "fast_actions": _check_fast_actions(),
        "phase2": _check_phase2(),
        "phase3": _check_phase3(),
        "phase4": _check_phase4(),
        "effective_for_new_workers": {
            **DESIRED_ENV,
            **{f"{section}.{key}": value for section, values in DESIRED_CONFIG.items() for key, value in values.items()},
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Optimize Jarvis Phase 1 resources")
    parser.add_argument("--apply", action="store_true", help="write config and user env")
    parser.add_argument("--json", action="store_true", help="JSON output")
    parser.add_argument("--no-env", action="store_true", help="skip user environment writes")
    args = parser.parse_args()
    report = apply(
        apply_env=args.apply and not args.no_env,
        write_config=args.apply,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print("Jarvis Phase 1 optimizer")
        print("  config:", report["config_path"])
        print("  changed:", report["config_changed"], report["config_keys_changed"])
        print("  written:", report["config_written"])
        print("  env changes required:", report["env_changes_required"])
        print("  env written:", report["env_written"])
        print("  whisper:", report["whisper"])
        print("  prompt:", report["prompt"])
        print("  worker:", report["worker"])
        print("  tool cap:", report["tool_cap"])
        print("  fast actions:", report["fast_actions"])
        print("  phase 2:", report["phase2"])
        print("  phase 3:", report["phase3"])
        print("  phase 4:", report["phase4"])
        if not args.apply:
            print("  dry check only; use --apply to write")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
