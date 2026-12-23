"""Warm speech worker for the wake listener.

Started by ``jarvis_wake.py`` when the wake word is heard. It loads Whisper,
Kokoro, and the agent once, processes spoken jobs from the queue, and exits
after five minutes without a command so no heavy memory stays resident.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wake_common as common  # noqa: E402

WORKSPACE = Path(
    os.environ.get("JARVIS_WORKSPACE", str(Path.home() / "JarvisWorkspace"))
)
if WORKSPACE.is_dir():
    sys.path.insert(0, str(WORKSPACE))

import context_guard  # noqa: E402
import fast_actions  # noqa: E402

WAKE_DIR = common.WAKE_DIR
JOBS_DIR = WAKE_DIR / "jobs"
HISTORY_PATH = WAKE_DIR / "history.json"
DEFAULT_IDLE_SECONDS = 300.0
FORCE_RE = re.compile(r"\b(?:force|override)\b", re.IGNORECASE)
STT_HOTWORDS = (
    "Jarvis. App and site names: WhatsApp, YouTube, Gmail, Spotify, Discord, "
    "Telegram, Instagram, Facebook, Netflix, Steam, Opera GX, Visual Studio "
    "Code, VS Code, Notepad++. "
    "Discord voice controls: Deafen, Undeafen, Mute, Unmute, headphones, "
    "microphone, camera, screen share, push to talk."
)


class _NullConsole:
    def print(self, *args, **kwargs) -> None:
        return None


_NULL_CONSOLE = _NullConsole()


def _read_history() -> list[dict]:
    try:
        payload = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)][-6:]
    except Exception:
        pass
    return []


def _read_wake_meta(job: Path) -> dict:
    try:
        payload = json.loads((job / "meta.json").read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _save_history(user_text: str, answer: str) -> None:
    items = _read_history()
    items.append({"role": "user", "content": user_text})
    if answer:
        items.append({"role": "assistant", "content": answer})
    try:
        HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        temporary = HISTORY_PATH.with_suffix(HISTORY_PATH.suffix + ".tmp")
        temporary.write_text(
            json.dumps(items[-6:], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(temporary, HISTORY_PATH)
    except Exception:
        pass


def _load_context():
    from openjarvis.agents._stubs import AgentContext
    from openjarvis.core.types import Message, Role

    context = AgentContext()
    for item in _read_history():
        role = Role.USER if item.get("role") == "user" else Role.ASSISTANT
        content = str(item.get("content", "")).strip()
        if content:
            context.conversation.add(Message(role=role, content=content))
    return context


def _transcribe(session, audio: bytes, log) -> str:
    backend = session.get_stt_backend()
    if backend is None:
        log.error("no speech-to-text backend is available")
        return ""
    kwargs = {"format": "wav", "language": session.get_stt_language()}
    try:
        try:
            result = backend.transcribe(audio, hotwords=_stt_hotwords(), **kwargs)
        except TypeError:
            result = backend.transcribe(audio, **kwargs)
    except Exception:
        log.warning("transcription failed", exc_info=True)
        return ""
    text = (getattr(result, "text", "") or "").strip()
    log.debug("transcript: %r", text)
    if text:
        log.info("transcribed speech (%d chars)", len(text))
    return text


def _split_sentences(text: str) -> list[str]:
    """Split cleaned speech into speakable chunks (first chunk plays first)."""
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", str(text or "")) if p.strip()]
    chunks: list[str] = []
    for part in parts:
        while len(part) > 180:
            cut = part.rfind(" ", 0, 180)
            if cut <= 40:
                cut = 180
            chunks.append(part[:cut].strip())
            part = part[cut:].strip()
        if part:
            chunks.append(part)
    return chunks or ([str(text).strip()] if str(text or "").strip() else [])


def _speak(session, text: str, log) -> None:
    text = common.clean_for_speech(text)
    if not text:
        return
    try:
        from openjarvis.cli._voice_chat import speak

        # Streaming-style playback: synthesize + play sentence by sentence so
        # the first clause is audible well before a long reply finishes
        # synthesizing.  Still fully synchronous per chunk — the good-night
        # warning (spoken via _speak_while_listening) only returns after the
        # final chunk, so shutdown never starts before audio completes.
        for chunk in _split_sentences(text):
            speak(chunk, _NULL_CONSOLE, session)
    except Exception:
        log.warning("speech playback failed", exc_info=True)


def _stt_hotwords() -> str:
    """Wake phrase, assistant name, and app names ranked for transcription."""
    try:
        wake = common.wake_selection()["phrase"]
        name = common.assistant_name()
        prefix = f"{wake}. {name}. "
        if prefix.lower().split(".")[0].strip() != "jarvis":
            prefix = wake + ". " + name + ". "
        else:
            prefix = f"{wake}. "
        return prefix + STT_HOTWORDS.removeprefix("Jarvis. ")
    except Exception:
        return STT_HOTWORDS


def _preload_tts(session, log) -> None:
    try:
        backend = session.get_tts_backend()
        if backend is None:
            log.warning("no TTS backend is available")
            return
        if getattr(backend, "backend_id", "") != "kokoro":
            log.info(
                "TTS backend %s is not preloaded",
                getattr(backend, "backend_id", "?"),
            )
            return
        session._synthesize(backend, "Ready.", session.synth_kwargs_for(backend))
        log.info("TTS preloaded")
    except Exception as exc:
        log.warning("TTS preload failed: %s", exc)


def _ask_yes_no(spoken_prompt: str, session, log) -> bool:
    log.debug("confirmation requested: %s", spoken_prompt[:250])
    _speak(session, spoken_prompt, log)
    try:
        audio = common.record_until_silence(
            silence_seconds=1.2,
            startup_silence_seconds=8.0,
            max_seconds=10.0,
        )
    except Exception:
        log.warning("confirmation recording failed", exc_info=True)
        return False
    if audio is None:
        _speak(session, "Cancelled.", log)
        return False
    heard = _transcribe(session, audio, log)
    approved = common.is_yes(heard)
    log.debug("confirmation transcript=%r", heard)
    log.info("confirmation response approved=%s", approved)
    _speak(session, "Okay." if approved else "Cancelled.", log)
    return approved


def _voice_confirm(prompt: str, session, log) -> bool:
    approved = _ask_yes_no(common.describe_confirmation(prompt), session, log)
    if approved:
        # Tier 3 executor prompts (delete, force-push, destructive UI) must
        # be confirmed twice before the tool runs.
        try:
            import permissions

            tier = int(permissions.classify_text(prompt).tier)
        except Exception:
            lowered = prompt.lower()
            tier = (
                3
                if any(word in lowered for word in ("delete", "format", "purchase", "--force"))
                else 1
            )
        if tier >= 3:
            log.info("tier 3 tool confirmation: asking a second time")
            approved = _ask_yes_no(
                "Are you absolutely sure? Say confirm again.", session, log
            )
    return approved


def _voice_confirm_text(prompt: str, session, log) -> bool:
    """Speak a fast-path Tier 2/3 read-back prompt verbatim, then listen."""
    return _ask_yes_no(prompt, session, log)


def _build_agent(jarvis, config, engine, model_name, session, log):
    import openjarvis.agents  # noqa: F401
    import openjarvis.tools  # noqa: F401
    from openjarvis.cli.ask import _build_tools
    from openjarvis.core.registry import AgentRegistry

    raw = getattr(config.tools, "enabled", "")
    if isinstance(raw, str):
        names = [part.strip() for part in raw.split(",") if part.strip()]
    else:
        names = [str(part).strip() for part in raw if str(part).strip()]
    try:
        import access_control

        allowed_names = access_control.filter_tool_names(names)
        if allowed_names != names:
            log.info(
                "access settings hid %d tool(s): %s",
                len(names) - len(allowed_names),
                ", ".join(name for name in names if name not in allowed_names),
            )
        names = allowed_names
    except Exception:
        log.debug("access-control tool filtering skipped", exc_info=True)
    tools = _build_tools(names, config, engine, model_name)
    log.info("tools: %s", ", ".join(tool.spec.name for tool in tools) or "(none)")

    agent_name = (
        getattr(config.agent, "default_agent", "") or "native_react"
    ).strip()
    agent_cls = AgentRegistry.get(agent_name)
    accepts_tools = getattr(agent_cls, "accepts_tools", False)

    kwargs = {
        "bus": jarvis._bus,
        "temperature": config.intelligence.temperature,
        "max_tokens": config.intelligence.max_tokens,
        "agent_id": agent_name,
    }
    if accepts_tools:
        kwargs["tools"] = tools
        kwargs["max_turns"] = config.agent.max_turns
        kwargs["interactive"] = True
        kwargs["confirm_callback"] = lambda prompt: _voice_confirm(
            prompt, session, log
        )
    if getattr(jarvis, "_capability_policy", None) is not None:
        kwargs["capability_policy"] = jarvis._capability_policy
    if getattr(jarvis, "_rate_limiter", None) is not None:
        kwargs["rate_limiter"] = jarvis._rate_limiter

    return agent_cls(engine, model_name, **kwargs)


def _strip_wake_prefix(text: str) -> str:
    """Strip the active configured wake phrase (and legacy Hey Jarvis)."""
    try:
        phrase = common.wake_selection()["phrase"]
    except Exception:
        phrase = None
    return common.strip_wake_prefix(text, phrase)


def prepare(log):
    """Load speech models once; the LLM agent is built lazily on demand."""
    started = time.monotonic()

    from openjarvis.cli._voice_chat import VoiceSession
    from openjarvis.core.config import load_config

    config = load_config()
    session = VoiceSession(config)

    stt = session.get_stt_backend()
    if stt is None:
        raise RuntimeError("no speech-to-text backend; check [speech] config")
    ensure_model = getattr(stt, "_ensure_model", None)
    if callable(ensure_model):
        ensure_model()
    log.info("STT ready in %.1fs", time.monotonic() - started)

    threading.Thread(
        target=_preload_tts,
        args=(session, log),
        name="tts-preload",
        daemon=True,
    ).start()

    # Phase 4B warmups: compile fast-path regexes and prime shared caches so
    # the first spoken command never pays import/compile latency.
    try:
        for _sample in (
            "volume 40",
            "next track",
            "go local",
            "click the deafen button on discord",
            "list my tasks",
        ):
            fast_actions.match_intent(_sample)
        import llm_router  # noqa: F401
        import permissions  # noqa: F401
        import process_manager
        import task_automator  # noqa: F401

        process_manager._snapshot()
        context_guard.detect_game_mode()

        def _warm_screen_tools() -> None:
            try:
                import screen_click

                screen_click._ocr_engine()
            except Exception:
                pass

        threading.Thread(
            target=_warm_screen_tools, name="ocr-warmup", daemon=True
        ).start()
    except Exception:
        log.debug("fast-path warmup skipped", exc_info=True)

    from openjarvis.sdk import Jarvis

    # Preload app control so the first "open/close <app>" fast action does not
    # pay the module-import cost while the user is waiting.
    try:
        import openjarvis.tools.open_app  # noqa: F401
    except Exception:
        log.debug("app control preload skipped", exc_info=True)

    jarvis = Jarvis(config=config)
    # Phase 4: the configured engine points at the local hybrid router.
    # Make sure it is serving before resolving the engine; if it is still
    # unreachable, fall back to the direct Ollama engine for this worker so
    # voice never hard-fails because of the router.
    try:
        import llm_router

        if llm_router.ensure_router_running():
            log.info("llm router ready at %s", llm_router.router_base_url())
    except Exception:
        log.debug("llm router ensure skipped", exc_info=True)
    try:
        jarvis._ensure_engine()
    except Exception:
        log.warning(
            "preferred engine unavailable; falling back to ollama for this worker",
            exc_info=True,
        )
        config.intelligence.preferred_engine = "ollama"
        jarvis._engine = None
        jarvis._ensure_engine()
    engine = jarvis._engine

    model_name = (config.intelligence.default_model or "").strip()
    if not model_name:
        models = engine.list_models()
        model_name = models[0] if models else "default"

    runtime = {
        "jarvis": jarvis,
        "config": config,
        "engine": engine,
        "model_name": model_name,
        "session": session,
        "agent": None,
    }
    log.info(
        "warm worker ready in %.1fs (model=%s, agent lazy)",
        time.monotonic() - started,
        model_name,
    )
    return session, runtime


def _ensure_agent(runtime: dict, log):
    if runtime.get("agent") is not None:
        return runtime["agent"]
    started = time.monotonic()
    runtime["agent"] = _build_agent(
        runtime["jarvis"],
        runtime["config"],
        runtime["engine"],
        runtime["model_name"],
        runtime["session"],
        log,
    )
    log.info("agent built in %.1fs", time.monotonic() - started)
    return runtime["agent"]


def _speak_short(session, text: str, log, *, limit_words: int | None = None) -> None:
    cleaned = common.clean_for_speech(text)
    if not cleaned:
        return
    if limit_words:
        words = cleaned.split()
        if len(words) > limit_words:
            cleaned = " ".join(words[:limit_words]).rstrip(".,;:") + "."
    _speak(session, cleaned, log)


_CANCEL_PHRASE_RE = re.compile(
    r"\b(cancel\w*|abort\w*|stop\w*|nvm|nevermind|never\s+mind)\b"
)


def _is_cancel_phrase(text: str) -> bool:
    return bool(_CANCEL_PHRASE_RE.search(str(text or "").lower()))


_CANCEL_ECHO_WORDS = frozenset(
    {
        "cancel",
        "cancels",
        "cancelled",
        "canceling",
        "cancelling",
        "abort",
        "aborts",
        "aborted",
        "aborting",
        "stop",
        "stops",
        "stopped",
        "stopping",
        "nvm",
        "nevermind",
    }
)


def _cancel_beyond_warning_echo(transcript: str) -> bool:
    """True if a recording made *during* the warning contains a cancel word
    beyond the warning's own "…say cancel to abort" echo.

    Compares token multisets: the warning's tokens (one "cancel", one
    "abort") are subtracted; any remaining cancel/stop/nvm token — or a
    "never mind" pair — means the user actually shouted over the TTS.
    """
    heard_tokens = re.findall(r"[a-z']+", str(transcript or "").lower())
    if not heard_tokens:
        return False
    # A short transcript that is only a cancel word is the user shouting
    # over the TTS (the full echo would transcribe as the whole warning).
    if len(heard_tokens) <= 3 and _is_cancel_phrase(transcript):
        return True
    warning_tokens = re.findall(
        r"[a-z']+", fast_actions._GOODNIGHT_SPEECH.lower()
    )
    extra = Counter(heard_tokens) - Counter(warning_tokens)
    extra_words = set(extra.elements())
    if extra_words & _CANCEL_ECHO_WORDS:
        return True
    return "never" in extra_words and "mind" in extra_words


def _listen_for_cancel(
    session,
    log,
    *,
    label: str,
    startup_silence_seconds: float,
    max_seconds: float,
    silence_seconds: float,
) -> bool:
    log.info("goodnight %s cancel listen open", label)
    try:
        audio = common.record_until_silence(
            silence_seconds=silence_seconds,
            startup_silence_seconds=startup_silence_seconds,
            max_seconds=max_seconds,
        )
    except Exception:
        log.warning("goodnight cancel recording failed", exc_info=True)
        return False
    if not audio:
        return False
    heard = _transcribe(session, audio, log)
    matched = _is_cancel_phrase(heard)
    log.debug("goodnight cancel transcript=%r (%s)", heard, label)
    log.info("goodnight cancel check (%s) cancel=%s", label, matched)
    return matched


def _speak_while_listening(session, text: str, log, cell: dict) -> None:
    """Play the good-night warning while recording the mic concurrently.

    A cancel shouted over the TTS is detected with echo-aware matching and
    stashed in ``cell['cancelled']`` so the fast-path hook can abort before
    the shutdown script runs.  Playback itself is not interrupted (it is a
    short sentence), but the cancel takes priority over everything after it.
    """
    audio_box: dict = {}

    def _record() -> None:
        try:
            audio_box["audio"] = common.record_until_silence(
                silence_seconds=1.2,
                startup_silence_seconds=9.0,
                max_seconds=12.0,
            )
        except Exception:
            audio_box["audio"] = None

    recorder = threading.Thread(
        target=_record, name="goodnight-cancel-recorder", daemon=True
    )
    recorder.start()
    try:
        _speak(session, text, log)
    finally:
        recorder.join(timeout=13.0)
    audio = audio_box.get("audio")
    if not audio:
        cell["cancelled"] = False
        return
    heard = _transcribe(session, audio, log)
    matched = _cancel_beyond_warning_echo(heard)
    log.debug("goodnight during-speech cancel transcript=%r", heard)
    log.info("goodnight during-speech cancel check cancel=%s", matched)
    cell["cancelled"] = matched


def _goodnight_pre_cancel(session, log) -> bool:
    """Listen for cancel/stop right after the warning, before apps close."""
    return _listen_for_cancel(
        session,
        log,
        label="pre-shutdown",
        startup_silence_seconds=7.0,
        max_seconds=8.0,
        silence_seconds=0.8,
    )


def _goodnight_cancel_window(session, log) -> None:
    """Listen for cancel/stop during the 10-second shutdown countdown."""
    if not _listen_for_cancel(
        session,
        log,
        label="countdown",
        startup_silence_seconds=6.0,
        max_seconds=7.0,
        silence_seconds=0.7,
    ):
        return
    result = fast_actions.handle("cancel shutdown")
    log.info("goodnight cancellation ok=%s", result.ok)
    _speak(
        session,
        "Shutdown cancelled." if result.ok else "I could not cancel the shutdown.",
        log,
    )


def process_job(job: Path, session, runtime: dict, log) -> None:
    """Handle one spoken command and always leave a 'done' marker."""
    started = time.monotonic()
    try:
        try:
            audio = (job / "command.wav").read_bytes()
        except OSError:
            log.error("job %s has no readable command.wav", job.name)
            return

        raw_query = _transcribe(session, audio, log)
        if not raw_query:
            _speak(session, "I didn't catch that. Please try again.", log)
            return

        meta = _read_wake_meta(job)
        wake_verified = bool(meta.get("wake_word_verified"))
        wake_age = meta.get("wake_age_seconds")
        if not meta and common.mentions_wake_phrase(raw_query):
            wake_verified = True
            wake_age = None

        query = common.normalize_app_names(_strip_wake_prefix(raw_query))
        log.debug("query: %s", query)
        log.info("query received (%d chars)", len(query))

        try:
            guard = context_guard.detect_game_mode()
        except Exception as exc:
            log.warning("game mode check failed; continuing normally: %s", exc)
            guard = {"in_game": False}
        log.info(
            "game mode in_game=%s app=%s reason=%s cpu=%.1f ram=%.1f vram_mb=%s",
            guard.get("in_game"),
            guard.get("active_app"),
            guard.get("reason"),
            guard.get("cpu_percent", 0.0),
            guard.get("ram_percent", 0.0),
            guard.get("gpu_vram_used_mb"),
        )

        def _run_prompt(prompt_text: str) -> str:
            """Run one jarvis_prompt custom-task step through the lazy agent."""
            prompt_agent = _ensure_agent(runtime, log)
            try:
                prompt_result = prompt_agent.run(prompt_text, context=_load_context())
            except Exception:
                log.exception("custom task jarvis_prompt failed")
                return ""
            answer = (getattr(prompt_result, "content", "") or "").strip()
            for tool_result in getattr(prompt_result, "tool_results", []) or []:
                log.info(
                    "tool %s success=%s",
                    getattr(tool_result, "tool_name", "?"),
                    getattr(tool_result, "success", "?"),
                )
                log.debug(
                    "tool %s result=%s",
                    getattr(tool_result, "tool_name", "?"),
                    (getattr(tool_result, "content", "") or "")[:200].replace("\n", " "),
                )
            if answer:
                _speak_short(
                    session,
                    answer,
                    log,
                    limit_words=12 if guard.get("in_game") else None,
                )
            _save_history(prompt_text, answer)
            return answer

        dry_run_env = os.environ.get("JARVIS_GOODNIGHT_DRYRUN", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        intent, _values = fast_actions.match_intent(query)
        dry_run = dry_run_env and intent in {"goodnight", "cancel_shutdown"}

        _goodnight_cell: dict = {"cancelled": False}

        def _speak_for_fast(text: str) -> None:
            if not dry_run and text == fast_actions._GOODNIGHT_SPEECH:
                _speak_while_listening(session, text, log, _goodnight_cell)
            else:
                _speak(session, text, log)

        def _goodnight_cancel_hook() -> bool:
            if _goodnight_cell.get("cancelled"):
                return True
            return _goodnight_pre_cancel(session, log)

        fast = fast_actions.handle(
            query,
            wake_word_verified=wake_verified,
            wake_age_seconds=wake_age,
            speak=_speak_for_fast,
            dry_run=dry_run,
            in_game=bool(guard.get("in_game")),
            confirm=lambda prompt: _voice_confirm_text(prompt, session, log),
            prompt_runner=_run_prompt,
            cancel_hook=(None if dry_run else _goodnight_cancel_hook),
        )
        if fast.handled:
            log.info(
                "fast action=%s ok=%s spoken=%s",
                fast.action,
                fast.ok,
                fast.spoken,
            )
            log.debug("fast action details=%s", fast.details)
            if fast.action == "goodnight_rejected":
                log.warning(
                    "goodnight rejected: %s",
                    fast.details.get("reason", "wake word not verified"),
                )
                return
            if (
                fast.action == "goodnight"
                and fast.ok
                and not dry_run
                and not fast.details.get("cancelled_before_shutdown")
            ):
                _goodnight_cancel_window(session, log)
            if fast.response and not fast.spoken:
                _speak(session, fast.response, log)
            _save_history(query, fast.response or fast.action)
            log.info("turn finished in %.1fs", time.monotonic() - started)
            return

        if guard.get("in_game") and not FORCE_RE.search(query):
            try:
                unloaded = context_guard.unload_idle_models()
            except Exception:
                unloaded = []
            common.beep("captured")
            _speak(session, "Blocked.", log)
            _save_history(
                query,
                "Game mode: heavy reasoning deferred. Say force or override to run it.",
            )
            log.info(
                "LLM deferred in game mode; unloaded=%s",
                ", ".join(unloaded) or "(none)",
            )
            log.info("turn finished in %.1fs", time.monotonic() - started)
            return

        context = _load_context()
        agent = _ensure_agent(runtime, log)
        try:
            result = agent.run(query, context=context)
        except Exception:
            log.exception("agent run failed")
            _speak(session, "Something went wrong while I was working on that.", log)
            return

        answer = (getattr(result, "content", "") or "").strip()
        for tool_result in getattr(result, "tool_results", []) or []:
            log.info(
                "tool %s success=%s",
                getattr(tool_result, "tool_name", "?"),
                getattr(tool_result, "success", "?"),
            )
            log.debug(
                "tool %s result=%s",
                getattr(tool_result, "tool_name", "?"),
                (getattr(tool_result, "content", "") or "")[:200].replace("\n", " "),
            )
        log.debug("answer: %s", answer[:600] or "(empty)")
        if answer:
            log.info("answer ready (%d chars)", len(answer))

        if answer:
            _speak_short(
                session,
                answer,
                log,
                limit_words=12 if guard.get("in_game") else None,
            )
        else:
            _speak(session, "I couldn't complete that request.", log)
        _save_history(query, answer)
        log.info("turn finished in %.1fs", time.monotonic() - started)
    finally:
        try:
            (job / "done").write_text("1", encoding="utf-8")
        except OSError:
            pass


def _next_job() -> Path | None:
    try:
        entries = [entry for entry in JOBS_DIR.iterdir() if entry.is_dir()]
    except OSError:
        return None
    ordered: list[tuple[int, Path]] = []
    for entry in entries:
        try:
            ordered.append((entry.stat().st_mtime_ns, entry))
        except OSError:
            continue
    ordered.sort(key=lambda item: item[0])
    for _mtime, entry in ordered:
        try:
            if (entry / "command.wav").is_file() and not (entry / "done").exists():
                return entry
        except OSError:
            continue
    return None


def serve(session, runtime: dict, log) -> int:
    try:
        idle_seconds = float(
            os.environ.get("JARVIS_WORKER_IDLE_SECONDS", DEFAULT_IDLE_SECONDS)
        )
    except (TypeError, ValueError):
        idle_seconds = DEFAULT_IDLE_SECONDS
    idle_seconds = max(15.0, min(idle_seconds, 3600.0))
    log.info("serve mode; exits after %.0fs without a command", idle_seconds)
    last_activity = time.monotonic()
    while True:
        job = _next_job()
        if job is not None:
            log.info("picked up job %s", job.name)
            try:
                process_job(job, session, runtime, log)
            except Exception:
                log.exception("job %s failed", job.name)
                try:
                    (job / "done").write_text("1", encoding="utf-8")
                except OSError:
                    pass
            last_activity = time.monotonic()
            continue
        if time.monotonic() - last_activity >= idle_seconds:
            log.info("idle timeout; exiting to release memory")
            return 0
        time.sleep(0.25)


def main() -> int:
    log = common.setup_logging("jarvis-worker")
    common.lower_priority()

    if len(sys.argv) < 2:
        log.error("usage: jarvis_turn.py --serve | <job-dir>")
        return 2

    try:
        session, runtime = prepare(log)
    except Exception:
        log.exception("worker setup failed")
        return 3

    if sys.argv[1] == "--serve":
        return serve(session, runtime, log)

    job = Path(sys.argv[1])
    if not job.is_dir():
        log.error("job directory does not exist: %s", job)
        return 4
    process_job(job, session, runtime, log)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
