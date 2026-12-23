"""Non-blocking verification for Jarvis Phase 1.

Run with the OpenJarvis venv Python:
  python test_phase1.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parent
sys.path.insert(0, str(WORKSPACE))

import context_guard
import fast_actions
import optimizer


class RouterTests(unittest.TestCase):
    def test_router_speed(self) -> None:
        start = time.perf_counter()
        for _ in range(2000):
            fast_actions.match_intent("lower discord volume by 20")
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed / 2000 * 1000, 50.0)

    def test_media_and_volume_are_handled_without_llm(self) -> None:
        for phrase, action in (
            ("next track", "media"),
            ("volume 50", "volume_set"),
            ("volume up 10", "volume_step"),
            ("mute", "mute"),
            ("set discord volume to 30", "app_volume_set"),
            ("lower discord volume by 20", "app_volume_step"),
            ("answer the call", "call_answer"),
            ("hang up", "call_hangup"),
        ):
            result = fast_actions.handle(phrase, dry_run=True)
            self.assertTrue(result.handled, phrase)
            self.assertEqual(result.action, action, phrase)

    def test_volume_phrasings(self) -> None:
        cases = {
            # Whisper merges words: "SetVolume to 90%" (observed live).
            "SetVolume to 90%": ("volume_set", {"percent": 90}),
            "volumeup": ("volume_step", {"direction": "up", "amount": 10}),
            "volume down 5": ("volume_step", {"direction": "down", "amount": 5}),
            "turn volume up": ("volume_step", {"direction": "up", "amount": 10}),
            "turn it down": ("volume_step", {"direction": "down", "amount": 10}),
            "make it louder": ("volume_step", {"direction": "up", "amount": 10}),
            "increase the volume by 20": (
                "volume_step",
                {"direction": "up", "amount": 20},
            ),
            "decrease volume": ("volume_step", {"direction": "down", "amount": 10}),
            "lower the volume": ("volume_step", {"direction": "down", "amount": 10}),
            "volume 90 percent": ("volume_set", {"percent": 90}),
            "set volume to 90 percent": ("volume_set", {"percent": 90}),
            # "please mute" must mute (regression: split()[0] was "please").
            "please mute": ("mute", {"muted": True}),
            "please unmute": ("mute", {"muted": False}),
            "mute": ("mute", {"muted": True}),
        }
        for phrase, expected in cases.items():
            self.assertEqual(fast_actions.match_intent(phrase), expected, phrase)
        # Per-app phrasing still routes per-app, not to master.
        intent, values = fast_actions.match_intent("increase discord volume by 20")
        self.assertEqual(intent, "app_volume_step")
        self.assertEqual(values["app"], "discord")

    def test_master_volume_step_math(self) -> None:
        # Regression: _get_master() is a 0..1 scalar; step math must convert.
        current = round(fast_actions._get_master() * 100)
        up = fast_actions.handle("volume up 10", dry_run=True)
        self.assertEqual(up.details["percent"], min(100, current + 10))
        down = fast_actions.handle("volume down 10", dry_run=True)
        self.assertEqual(down.details["percent"], max(0, current - 10))

    def test_voice_understanding_phrasings(self) -> None:
        intent, values = fast_actions.match_intent("play this song currently shown on Spotify")
        self.assertEqual(intent, "media")
        self.assertEqual(values["key"], "play_pause")
        intent, values = fast_actions.match_intent("pause the music")
        self.assertEqual(intent, "media")
        # A specific unseen voice message is NOT a media-key press.
        intent, _values = fast_actions.match_intent("play the voice message in WhatsApp")
        self.assertEqual(intent, "")
        # STT mishears of Discord's Deafen button normalize to the target.
        intent, values = fast_actions.match_intent("click the death and button on Discord")
        self.assertEqual(intent, "screen_click")
        self.assertIn("deafen", values["target"])
        intent, values = fast_actions.match_intent("click the defen button on Discord")
        self.assertEqual(values["target"], "deafen button on discord")
        intent, values = fast_actions.match_intent("Press the Deafen button on Discord")
        self.assertEqual(intent, "screen_click")
        self.assertEqual(values["target"], "deafen button on discord")

    def test_non_fast_command_falls_through(self) -> None:
        self.assertFalse(fast_actions.handle("what is the weather", dry_run=True).handled)
        self.assertFalse(fast_actions.handle("close the door", dry_run=True).handled)
        self.assertFalse(fast_actions.handle("open a new tab", dry_run=True).handled)

    def test_app_open_and_close_are_fast_actions(self) -> None:
        intent, values = fast_actions.match_intent("close whatsapp")
        self.assertEqual(intent, "close_app")
        self.assertEqual(values["app"], "whatsapp")
        self.assertFalse(values["force"])

        intent, values = fast_actions.match_intent("force close whatsapp")
        self.assertEqual(intent, "close_app")
        self.assertTrue(values["force"])

        intent, values = fast_actions.match_intent("close it")
        self.assertEqual(intent, "close_app")
        self.assertEqual(values["app"], "it")

        # Whisper 'base' sometimes hears "close" as "clothes".
        intent, values = fast_actions.match_intent("clothes steam")
        self.assertEqual(intent, "close_app")
        self.assertEqual(values["app"], "steam")

        intent, values = fast_actions.match_intent("open discord")
        self.assertEqual(intent, "open_app")
        self.assertEqual(values["app"], "discord")

        intent, values = fast_actions.match_intent("launch vs code")
        self.assertEqual(intent, "open_app")
        self.assertEqual(values["app"], "vs code")

    def test_app_actions_dry_run(self) -> None:
        close = fast_actions.handle("close whatsapp", dry_run=True)
        self.assertTrue(close.handled)
        self.assertEqual(close.action, "close_app")
        self.assertIn("Dry run", close.response)

        opened = fast_actions.handle("open discord", dry_run=True)
        self.assertTrue(opened.handled)
        self.assertEqual(opened.action, "open_app")
        self.assertIn("Dry run", opened.response)


class GoodnightGateTests(unittest.TestCase):
    def _run(self, text: str, verified: bool, age: float | None):
        events: list[tuple[str, str]] = []

        def speak(value: str) -> None:
            events.append(("speak", value))

        def runner(command: list[str]):
            events.append(("script", " ".join(command)))
            return subprocess.CompletedProcess(command, 0, "DRY RUN", "")

        result = fast_actions.handle(
            text,
            wake_word_verified=verified,
            wake_age_seconds=age,
            speak=speak,
            dry_run=True,
            script_runner=runner,
        )
        return result, events

    def test_bare_goodnight_is_silently_rejected(self) -> None:
        result, events = self._run("good night", False, None)
        self.assertEqual(result.action, "goodnight_rejected")
        self.assertFalse(result.ok)
        self.assertEqual(events, [])

    def test_goodnight_after_five_seconds_is_rejected(self) -> None:
        result, events = self._run("good night", True, 5.1)
        self.assertEqual(result.action, "goodnight_rejected")
        self.assertEqual(events, [])

    def test_goodnight_within_five_seconds_speaks_then_executes(self) -> None:
        result, events = self._run("good night", True, 1.2)
        self.assertEqual(result.action, "goodnight")
        self.assertTrue(result.ok)
        self.assertTrue(result.spoken)
        self.assertEqual([event[0] for event in events], ["speak", "script"])
        self.assertIn("Good night, sir. Shutting down in 10 seconds", events[0][1])
        self.assertIn("say cancel to abort", events[0][1])
        self.assertIn("-DryRun", events[1][1])

    def test_one_utterance_goodnight_is_allowed_after_five_seconds(self) -> None:
        for text in ("good night jarvis", "Hey Jarvis, good night"):
            result, events = self._run(text, True, 30.0)
            self.assertEqual(result.action, "goodnight", text)
            self.assertEqual([event[0] for event in events], ["speak", "script"])

    def test_goodnight_phrase_without_active_session_is_rejected(self) -> None:
        result, events = self._run("good night jarvis", False, None)
        self.assertEqual(result.action, "goodnight_rejected")
        self.assertEqual(events, [])

    def test_speech_failure_cancels_shutdown(self) -> None:
        events: list[str] = []

        def broken_speak(value: str) -> None:
            events.append("speak")
            raise RuntimeError("audio device lost")

        def runner(command: list[str]):
            events.append("script")
            return subprocess.CompletedProcess(command, 0, "", "")

        result = fast_actions.handle(
            "good night",
            wake_word_verified=True,
            wake_age_seconds=1.0,
            speak=broken_speak,
            script_runner=runner,
        )
        self.assertEqual(result.action, "goodnight")
        self.assertFalse(result.ok)
        self.assertEqual(events, ["speak"])
        self.assertIn("cancelled the shutdown", result.response)

    def test_cancel_shutdown_dry_run(self) -> None:
        result, events = self._run("cancel shutdown", False, None)
        self.assertEqual(result.action, "cancel_shutdown")
        self.assertIn("-Cancel", events[0][1])
        self.assertIn("-DryRun", events[0][1])

    def test_cancel_phrase_variants(self) -> None:
        for phrase in (
            "cancel",
            "stop",
            "abort",
            "nvm",
            "nevermind",
            "never mind",
            "cancel it",
            "abort the shutdown",
            "stop the shutdown",
        ):
            intent, _values = fast_actions.match_intent(phrase)
            self.assertEqual(intent, "cancel_shutdown", phrase)
        result, events = self._run("nvm", False, None)
        self.assertEqual(result.action, "cancel_shutdown")
        self.assertIn("-Cancel", events[0][1])

    def test_goodnight_cancel_hook_skips_script(self) -> None:
        events: list[str] = []

        def hook() -> bool:
            events.append("hook")
            return True

        def runner(command: list[str]):
            events.append("script")
            return subprocess.CompletedProcess(command, 0, "", "")

        result = fast_actions.handle(
            "good night",
            wake_word_verified=True,
            wake_age_seconds=1.0,
            speak=lambda text: events.append("speak"),
            script_runner=runner,
            cancel_hook=hook,
        )
        self.assertEqual(result.action, "goodnight")
        self.assertTrue(result.ok)
        self.assertEqual(result.response, "Shutdown cancelled.")
        self.assertTrue(result.details.get("cancelled_before_shutdown"))
        self.assertEqual(events, ["speak", "hook"])  # script never ran

        events.clear()
        result = fast_actions.handle(
            "good night",
            wake_word_verified=True,
            wake_age_seconds=1.0,
            speak=lambda text: events.append("speak"),
            script_runner=runner,
            cancel_hook=lambda: events.append("hook") or False,
        )
        self.assertTrue(result.ok)
        self.assertEqual(events, ["speak", "hook", "script"])

    def test_goodnight_ps1_dry_run(self) -> None:
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(WORKSPACE / "goodnight.ps1"),
                "-DryRun",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(completed.returncode, 0)
        self.assertIn("WOULD RUN: shutdown.exe /s /t 10", completed.stdout)
        self.assertNotIn("CLOSE REQUEST", completed.stdout)

    def test_cancel_ps1_dry_run(self) -> None:
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(WORKSPACE / "goodnight.ps1"),
                "-Cancel",
                "-DryRun",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(completed.returncode, 0)
        self.assertIn("would run shutdown.exe /a", completed.stdout)


class GuardTests(unittest.TestCase):
    def test_detection_shape(self) -> None:
        snapshot = context_guard.detect_game_mode()
        for key in (
            "in_game",
            "active_app",
            "cpu_percent",
            "ram_percent",
            "gpu_vram_used_mb",
        ):
            self.assertIn(key, snapshot)
        self.assertIsInstance(snapshot["in_game"], bool)
        self.assertIsInstance(snapshot["active_app"], str)

    def test_game_classification(self) -> None:
        self.assertTrue(
            context_guard.classify_activity(
                exe="cs2.exe",
                exe_path="C:\\Games\\CS2\\cs2.exe",
                fullscreen=False,
                gpu_util_percent=10,
                gpu_vram_used_mb=1000,
            )
        )
        self.assertFalse(
            context_guard.classify_activity(
                exe="opera.exe",
                exe_path="C:\\Program Files\\Opera GX\\opera.exe",
                fullscreen=True,
                gpu_util_percent=90,
                gpu_vram_used_mb=6000,
            )
        )
        self.assertTrue(
            context_guard.classify_activity(
                exe="unknown.exe",
                exe_path="D:\\SteamLibrary\\steamapps\\common\\SomeGame\\unknown.exe",
                fullscreen=False,
                gpu_util_percent=10,
                gpu_vram_used_mb=1000,
            )
        )
        self.assertTrue(
            context_guard.classify_activity(
                exe="custom.exe",
                exe_path="C:\\Games\\custom.exe",
                fullscreen=True,
                gpu_util_percent=10,
                gpu_vram_used_mb=1000,
            )
        )


class DependencyTests(unittest.TestCase):
    def test_phase1_modules_import(self) -> None:
        import comtypes  # noqa: F401
        import pycaw  # noqa: F401
        import win32api  # noqa: F401
        import win32gui  # noqa: F401
        import uiautomation  # noqa: F401

    def test_audio_sessions_are_readable(self) -> None:
        sessions = fast_actions._audio_sessions()
        self.assertGreaterEqual(len(sessions), 1)


class OptimizerTests(unittest.TestCase):
    def test_tool_output_is_capped(self) -> None:
        from openjarvis.agents.native_react import MAX_OBSERVATION_CHARS, _observation_text

        text = _observation_text("x" * (MAX_OBSERVATION_CHARS + 500))
        self.assertLess(len(text), MAX_OBSERVATION_CHARS + 100)
        self.assertIn("[Output truncated]", text)

    def test_optimizer_is_idempotent(self) -> None:
        report = optimizer.apply(apply_env=False, write_config=False)
        self.assertFalse(report["config_written"])
        self.assertFalse(report["config_changed"])
        self.assertEqual(report["whisper"]["vad_filter_always_on"], True)
        self.assertEqual(report["prompt"]["missing_rules"], [])
        self.assertTrue(report["worker"]["warm_worker_serve_mode"])
        self.assertTrue(report["fast_actions"]["goodnight_script_present"])

    def test_persisted_environment(self) -> None:
        report = optimizer.apply(apply_env=False, write_config=False)
        self.assertEqual(report["env_changes_required"], {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
