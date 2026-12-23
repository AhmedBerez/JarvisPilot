"""Always-on 'Hey Jarvis' listener (light idle footprint).

While waiting, this process holds only:
  * one 16 kHz microphone stream
  * openWakeWord's three small ONNX models
  * NumPy / sounddevice / onnxruntime

Whisper, Kokoro, torch, and the LLM live in a separate warm worker. The worker
is started when you say the wake word, stays warm for 5 minutes after the last
command (fast follow-ups), then exits and returns all memory to Windows.
"""

from __future__ import annotations

import json
import os
import shutil
import site
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wake_common as common  # noqa: E402

WAKE_DIR = common.WAKE_DIR
JOBS_DIR = WAKE_DIR / "jobs"
WORKER = WAKE_DIR / "jarvis_turn.py"
WORKSPACE = Path(os.environ.get("JARVIS_WORKSPACE", str(Path.home() / "JarvisWorkspace")))
if WORKSPACE.is_dir():
    sys.path.insert(0, str(WORKSPACE))
THRESHOLD = common.wake_threshold()
MIC_GAIN = common.mic_gain()  # software pre-amp: headset mics often score low
UNLOAD_IDLE_SECONDS = 300.0  # free Ollama VRAM 5 min after the last command
WORKER_TIMEOUT = 900.0


class OllamaUnloader(threading.Thread):
    """Unload Ollama models after inactivity or while a game is active."""

    def __init__(self, log) -> None:
        super().__init__(name="ollama-idle-unloader", daemon=True)
        self.log = log
        self.last_activity: float | None = None
        self.busy = False
        self._game_active = False
        self._stop_event = threading.Event()

    def note_activity(self) -> None:
        self.last_activity = time.monotonic()

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        while not self._stop_event.wait(60.0):
            if self.busy:
                continue
            try:
                from context_guard import detect_game_mode, unload_idle_models

                snapshot = detect_game_mode()
            except Exception as exc:
                self.log.debug("game mode check skipped: %s", exc)
                snapshot = None
            if snapshot is not None and snapshot.get("in_game"):
                if not self._game_active:
                    self.log.info(
                        "game mode active: %s (%s); protecting VRAM",
                        snapshot.get("active_app"),
                        snapshot.get("reason"),
                    )
                self._game_active = True
                try:
                    unloaded = unload_idle_models()
                except Exception as exc:
                    self.log.debug("game-mode Ollama unload skipped: %s", exc)
                else:
                    if unloaded:
                        self.log.info(
                            "game mode unloaded Ollama model(s): %s",
                            ", ".join(unloaded),
                        )
                continue
            if self._game_active:
                self.log.info("game mode ended; normal idle policy resumed")
                self._game_active = False
            if self.last_activity is None:
                continue
            if time.monotonic() - self.last_activity < UNLOAD_IDLE_SECONDS:
                continue
            try:
                self._unload()
            except Exception as exc:
                self.log.debug("idle Ollama unload skipped: %s", exc)
            else:
                self.last_activity = None

    def _unload(self) -> None:
        with urllib.request.urlopen(
            "http://127.0.0.1:11434/api/ps", timeout=3
        ) as response:
            models = json.load(response).get("models", [])
        if not models:
            return
        for item in models:
            name = item.get("name") or item.get("model")
            if not name:
                continue
            body = json.dumps({"model": name, "keep_alive": 0}).encode("utf-8")
            request = urllib.request.Request(
                "http://127.0.0.1:11434/api/generate",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=15) as response:
                response.read()
            self.log.info("Unloaded Ollama model %s after idle", name)


def load_wake_model(selection: dict, log, *, model_cls=None, download_fn=None, onnx_path_fn=None):
    """Load the configured openWakeWord model, downloading presets if needed.

    Returns ``(model, effective_selection)``.  A missing or broken custom
    model logs an error and falls back to Hey Jarvis so the listener keeps
    working instead of exiting.
    """
    if model_cls is None:
        from openwakeword.model import Model as model_cls  # type: ignore[no-redef]
    if download_fn is None or onnx_path_fn is None:
        import openwakeword

        if onnx_path_fn is None:
            def onnx_path_fn(name: str) -> Path:
                entry = getattr(openwakeword, "MODELS", {}).get(name) or {}
                path = str(entry.get("model_path") or "")
                return Path(path.replace(".tflite", ".onnx"))

        if download_fn is None:
            from openwakeword.utils import download_models

            def download_fn(names: list[str]) -> None:
                download_models(list(names))

    def load_preset(name: str):
        def build():
            return model_cls(wakeword_models=[name], inference_framework="onnx")

        try:
            return build()
        except Exception as first_error:
            try:
                target = Path(onnx_path_fn(name))
                if not target.is_file():
                    log.info("downloading openWakeWord preset '%s'", name)
                    download_fn([name])
                return build()
            except Exception:
                if name != common.DEFAULT_WAKE_MODEL:
                    log.warning(
                        "wake model '%s' could not be loaded (%s); falling back to Hey Jarvis",
                        name,
                        str(first_error)[:160],
                    )
                    return build_default()
                raise

    def build_default():
        return model_cls(
            wakeword_models=[common.DEFAULT_WAKE_MODEL], inference_framework="onnx"
        )

    if selection.get("mode") == "custom":
        path = Path(str(selection.get("path") or "")).expanduser()
        try:
            if not path.is_file():
                raise FileNotFoundError(f"file not found: {path}")
            suffix = path.suffix.lower()
            framework = "tflite" if suffix == ".tflite" else "onnx"
            model = model_cls(wakeword_models=[str(path)], inference_framework=framework)
            return model, selection
        except Exception as exc:
            log.error(
                "could not load custom wake model '%s' (%s); falling back to Hey Jarvis",
                path,
                str(exc)[:180],
            )
            fallback = common.wake_selection({"JARVIS_WAKE_MODEL": common.DEFAULT_WAKE_MODEL})
            return load_preset(common.DEFAULT_WAKE_MODEL), fallback

    name = str(selection.get("model") or common.DEFAULT_WAKE_MODEL)
    try:
        model = load_preset(name)
        return model, selection
    except Exception:
        if name != common.DEFAULT_WAKE_MODEL:
            log.warning("wake model '%s' unavailable; falling back to Hey Jarvis", name)
            fallback = common.wake_selection({"JARVIS_WAKE_MODEL": common.DEFAULT_WAKE_MODEL})
            return build_default(), fallback
        raise


def wait_for_wake(model, log) -> None:
    import numpy as np
    import sounddevice as sd

    model.reset()
    with sd.RawInputStream(
        samplerate=common.SAMPLE_RATE,
        channels=1,
        dtype="int16",
        blocksize=common.WAKE_CHUNK,
        device=common.input_device(),
    ) as stream:
        while True:
            raw, _overflowed = stream.read(common.WAKE_CHUNK)
            audio = np.frombuffer(bytes(raw), dtype=np.int16)
            if MIC_GAIN != 1.0:
                audio = np.clip(
                    audio.astype(np.int32) * MIC_GAIN, -32768, 32767
                ).astype(np.int16)
            scores = model.predict(audio)
            score = max((float(value) for value in scores.values()), default=0.0)
            if score >= THRESHOLD:
                log.info("wake word detected (score %.3f)", score)
                return
            if score >= 0.20:
                level = float(
                    np.sqrt(np.mean(audio.astype(np.float32) ** 2))
                ) / MIC_GAIN
                log.info(
                    "wake candidate score %.3f (rms %.0f)", score, level
                )


def worker_environment() -> tuple[str, dict]:
    """Launch the real interpreter, not the py.exe shim in Scripts.

    The venv's Scripts\\python.exe is a copy of the Python Launcher: it spawns
    a child and exits, which makes the worker untrackable. The base
    interpreter plus the venv's site-packages keeps one PID and one process.
    """
    base = getattr(sys, "_base_executable", sys.executable)
    venv_root = Path(sys.executable).resolve().parent.parent
    source_root = venv_root.parent / "src"  # editable install target
    env = os.environ.copy()
    paths = [str(source_root), str(venv_root), *site.getsitepackages()]
    if WORKSPACE.is_dir():
        paths.insert(2, str(WORKSPACE))
    existing = env.get("PYTHONPATH", "").strip()
    if existing:
        paths.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(paths))
    env["VIRTUAL_ENV"] = str(venv_root)
    scripts = str(venv_root / "Scripts")
    env["PATH"] = scripts + os.pathsep + env.get("PATH", "")
    return base, env


def spawn_worker(log):
    """Start the warm speech worker in serve mode."""
    python, env = worker_environment()
    try:
        proc = subprocess.Popen(
            [python, str(WORKER), "--serve"],
            cwd=str(WAKE_DIR),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=0x08000000,  # CREATE_NO_WINDOW
        )
    except Exception:
        log.exception("could not start the speech worker")
        return None
    log.info("warm speech worker started (pid=%s)", proc.pid)
    return proc


def stop_worker(proc, log) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        log.warning("speech worker pid=%s force-killed", proc.pid)


def ensure_worker(holder: dict, log):
    proc = holder.get("proc")
    if proc is None or proc.poll() is not None:
        proc = spawn_worker(log)
        holder["proc"] = proc
    return proc


def wait_for_done(job: Path, proc, log, timeout: float = WORKER_TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if (job / "done").exists():
            return True
        if proc is None or proc.poll() is not None:
            log.error("speech worker exited before finishing the job")
            return False
        time.sleep(0.3)
    log.warning("spoken command timed out after %.0fs", timeout)
    return False


def cleanup_old_jobs(log) -> None:
    cutoff = time.time() - 86400
    for entry in JOBS_DIR.glob("*"):
        try:
            if entry.is_dir() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
                log.info("removed stale job dir %s", entry.name)
        except OSError:
            pass


def main() -> int:
    log = common.setup_logging("jarvis-wake")
    mutex = common.acquire_single_instance()
    if mutex is None:
        log.info("another wake listener is already running; exiting")
        return 0

    common.lower_priority()
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    cleanup_old_jobs(log)
    selection = common.wake_selection()
    log.info(
        "starting wake listener pid=%s threshold=%.2f gain=%.1f wake=%r "
        "(idle: wake model only; worker exits after 5 min unused)",
        os.getpid(),
        THRESHOLD,
        MIC_GAIN,
        selection.get("phrase"),
    )

    unloader = OllamaUnloader(log)
    unloader.start()

    # Phase 4: keep the hybrid LLM router serving for OpenJarvis + vision.
    try:
        import llm_router

        if llm_router.ensure_router_running():
            log.info("llm router ready at %s", llm_router.router_base_url())
        else:
            log.warning("llm router did not come up; local Ollama paths still work")
    except Exception:
        log.warning("llm router start skipped", exc_info=True)

    # Full Discord control: keep the local RPC bridge alive while it is configured
    # so Discord keeps Jarvis's voice settings between commands.
    try:
        import discord_rpc_service

        if discord_rpc_service.ensure_running(timeout=5.0):
            log.info("Discord RPC bridge ready")
        elif discord_rpc_service.configured():
            log.warning("Discord RPC bridge did not start; Discord voice commands fall back where possible")
    except Exception:
        log.warning("Discord RPC bridge start skipped", exc_info=True)

    def _app_scan_loop() -> None:
        # First full dual-monitor app scan 5 minutes after startup (apps settled),
        # then refresh every 5 minutes so click targeting knows where apps live.
        time.sleep(300)
        while True:
            try:
                import screen_click

                manifest = screen_click.scan_apps()
                counts: dict = {}
                for app in manifest.get("apps", []):
                    counts[app.get("monitor")] = counts.get(app.get("monitor"), 0) + 1
                log.info("screen app scan complete: %s", counts)
            except Exception:
                log.debug("screen app scan skipped", exc_info=True)
            time.sleep(300)

    threading.Thread(target=_app_scan_loop, name="screen-app-scan", daemon=True).start()
    log.info("screen app scan scheduled (first scan in 5 minutes)")
    worker: dict = {"proc": None}

    try:
        import sounddevice as sd

        override = common.input_device()
        info = (
            sd.query_devices(override, "input")
            if override is not None
            else sd.query_devices(kind="input")
        )
        log.info(
            "microphone: %s%s",
            info["name"],
            f" (index {override})" if override is not None else " (system default)",
        )
    except Exception as exc:
        log.warning("could not query the microphone: %s", exc)

    try:
        import numpy as np
        from openwakeword.model import Model
    except Exception:
        log.exception("openwakeword is not available in this Python environment")
        return 1

    try:
        model, active_wake = load_wake_model(selection, log)
        model.predict(np.zeros(common.WAKE_CHUNK, dtype=np.int16))
        model.reset()
    except Exception:
        log.exception("could not load the wake model")
        return 1

    log.info(
        "wake model ready: %s; say '%s'",
        active_wake.get("label", active_wake.get("model")),
        active_wake.get("phrase"),
    )

    try:
        while True:
            try:
                wait_for_wake(model, log)
                wake_epoch = time.time()
                common.beep("wake")

                proc = ensure_worker(worker, log)
                time.sleep(0.2)

                timing: dict = {}
                command_started = time.time()
                try:
                    audio = common.record_until_silence(
                        startup_silence_seconds=8.0,
                        max_seconds=20.0,
                        timing=timing,
                    )
                except Exception:
                    log.exception("command recording failed")
                    audio = None

                if audio is None:
                    log.info("no speech detected; staying idle")
                    common.beep("none")
                    model.reset()
                    continue

                if proc is None:
                    log.error("no speech worker available; command dropped")
                    common.beep("error")
                    model.reset()
                    continue

                stamp = time.strftime("%Y%m%d-%H%M%S")
                job = JOBS_DIR / f"{stamp}-{time.time_ns() % 1_000_000}"
                job.mkdir(parents=True, exist_ok=True)
                common.write_wav_atomic(job / "command.wav", audio)
                onset = float(timing.get("speech_onset_seconds", 0.0) or 0.0)
                wake_age = max(0.0, (command_started - wake_epoch) + onset)
                common.write_json_atomic(
                    job / "meta.json",
                    {
                        "wake_word": active_wake.get("model", "hey_jarvis"),
                        "wake_phrase": active_wake.get("phrase", "Hey Jarvis"),
                        "wake_word_verified": True,
                        "wake_epoch": wake_epoch,
                        "command_started_epoch": command_started,
                        "speech_onset_seconds": round(onset, 3),
                        "wake_age_seconds": round(wake_age, 3),
                    },
                )
                common.beep("captured")
                log.info(
                    "command captured (%d bytes); job=%s wake_age=%.2fs",
                    len(audio),
                    job.name,
                    wake_age,
                )

                unloader.busy = True
                finished = wait_for_done(job, proc, log)
                unloader.busy = False
                unloader.note_activity()

                if not finished:
                    stop_worker(proc, log)
                    worker["proc"] = None
                shutil.rmtree(job, ignore_errors=True)
                model.reset()
                time.sleep(0.2)

            except KeyboardInterrupt:
                break
            except Exception:
                log.exception("listener cycle failed; retrying in 2 seconds")
                time.sleep(2.0)
    finally:
        stop_worker(worker.get("proc"), log)
        unloader.stop()
        log.info("wake listener stopped")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
