"""Non-blocking verification for Jarvis Phase 2.

Run with the OpenJarvis venv Python:
  python test_phase2.py

Custom-task tests use isolated temp stores/scheduler DBs via env overrides,
so the real ~/.openjarvis/custom_tasks.json is never touched.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parent
sys.path.insert(0, str(WORKSPACE))

import fast_actions
import permissions
import process_manager
import task_automator


class PermissionTests(unittest.TestCase):
    def test_intent_tiers(self) -> None:
        self.assertEqual(permissions.classify("media").tier, 1)
        self.assertEqual(permissions.classify("volume_set").tier, 1)
        self.assertEqual(permissions.classify("open_app").tier, 1)
        self.assertEqual(permissions.classify("close_app").tier, 2)
        self.assertEqual(permissions.classify("service_restart").tier, 2)
        self.assertEqual(permissions.classify("git_push").tier, 2)
        self.assertEqual(permissions.classify("gh_repo_create").tier, 2)
        self.assertEqual(permissions.classify("file_delete").tier, 3)
        self.assertEqual(permissions.classify("git_force_push").tier, 3)
        self.assertEqual(permissions.classify("system_config_edit").tier, 3)
        self.assertEqual(
            permissions.classify("destructive_ui", details={"button": "Purchase"}).tier, 3
        )
        self.assertEqual(
            permissions.classify("run_custom_task", details={"tier": 1}).tier, 1
        )
        self.assertEqual(
            permissions.classify("run_custom_task", details={"tier": 3}).tier, 3
        )

    def test_open_app_deferred_in_game(self) -> None:
        decision = permissions.classify("open_app", in_game=True)
        self.assertFalse(decision.allowed)
        self.assertTrue(decision.deferred)

    def test_text_tiers(self) -> None:
        cases = {
            "delete the file C:\\tmp\\x.txt": 3,
            "git push --force origin main": 3,
            "git push origin main": 2,
            "gh repo create demo": 2,
            "restart spooler service": 2,
            "click the Delete button": 3,
            "click the Purchase button": 3,
            "kill csrss.exe": 3,
            "read the config file": 1,
            "set volume to 40": 1,
            "close discord": 2,
        }
        for text, tier in cases.items():
            self.assertEqual(permissions.classify_text(text).tier, tier, text)

    def test_shell_tiers(self) -> None:
        self.assertEqual(permissions.classify_shell_command("git status").tier, 1)
        self.assertEqual(permissions.classify_shell_command("echo hello").tier, 1)
        self.assertEqual(permissions.classify_shell_command("git push").tier, 2)
        self.assertEqual(permissions.classify_shell_command("rm -rf build").tier, 3)
        self.assertEqual(permissions.classify_shell_command("some-unknown-tool --go").tier, 2)

    def test_file_action_tiers(self) -> None:
        workspace = str(WORKSPACE)
        self.assertEqual(
            permissions.classify_file_action(
                str(WORKSPACE / "draft.md"), operation="create", exists=False, in_workspace=True
            ).tier,
            1,
        )
        self.assertEqual(
            permissions.classify_file_action(
                str(WORKSPACE / "draft.md"), operation="write", exists=True, in_workspace=True
            ).tier,
            2,
        )
        self.assertEqual(
            permissions.classify_file_action("C:\\Windows\\System32\\drivers\\etc\\hosts", operation="write", exists=True).tier,
            3,
        )

    def test_authorize_flows(self) -> None:
        tier1 = permissions.classify("media")
        self.assertTrue(permissions.authorize(tier1))

        tier2 = permissions.classify("close_app")
        self.assertFalse(permissions.authorize(tier2))  # no callback -> blocked
        self.assertFalse(permissions.authorize(tier2, dry_run=True))
        self.assertTrue(permissions.authorize(tier2, confirm=lambda prompt: True))
        self.assertFalse(permissions.authorize(tier2, confirm=lambda prompt: False))
        self.assertTrue(permissions.authorize(tier2, confirmed=True))

        calls: list[str] = []

        def confirm(prompt: str) -> bool:
            calls.append(prompt)
            return True

        tier3 = permissions.classify("file_delete")
        self.assertTrue(permissions.authorize(tier3, confirm=confirm))
        self.assertEqual(len(calls), 2)  # strict: asked twice

        answers = iter([True, False])
        tier3b = permissions.classify("file_delete")
        self.assertFalse(
            permissions.authorize(tier3b, confirm=lambda prompt: next(answers))
        )


class ProcessManagerTests(unittest.TestCase):
    def test_protected_blocklist(self) -> None:
        for name in ("System", "csrss.exe", "wininit.exe", "lsass.exe", "svchost.exe", "dwm.exe", "CSRSS.EXE"):
            self.assertTrue(process_manager.is_protected(name), name)
        self.assertFalse(process_manager.is_protected("discord.exe"))
        self.assertFalse(process_manager.is_protected("chrome.exe"))

    def test_protected_never_closed(self) -> None:
        for query in ("csrss", "wininit", "lsass", "svchost", "dwm"):
            outcome = process_manager.smart_close(query, force=True, confirmed=True)
            self.assertFalse(outcome["ok"], query)
            self.assertIn("protected", outcome["message"].lower(), query)

    def test_lookup_and_resolve_shape(self) -> None:
        resolution = process_manager.resolve_close_targets("discord")
        for key in ("app_name", "matches", "count", "total_ram_mb"):
            self.assertIn(key, resolution)
        self.assertIsInstance(resolution["count"], int)

        status = process_manager.status_summary("discord")
        self.assertIn("message", status)

        # Fuzzy lookup must be sorted by score when anything matches.
        matches = process_manager.lookup_processes("discord")
        scores = [m.score for m in matches]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_frozen_lookup_is_safe(self) -> None:
        matches = process_manager.lookup_processes("frozen app")
        self.assertIsInstance(matches, list)  # empty is fine on a healthy desktop

    def test_smart_close_dry_run_and_unconfirmed(self) -> None:
        dry = process_manager.smart_close("notepad", dry_run=True)
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dry_run"])
        self.assertTrue(
            "Dry run" in dry["message"] or "not running" in dry["message"].lower()
        )

        outcome = process_manager.smart_close("discord")
        # No confirm callback + no confirmed flag must never close a running app.
        if outcome.get("count"):
            self.assertFalse(outcome["ok"])
            self.assertTrue(outcome.get("needs_confirmation"))

    def test_smart_close_probe_window_by_title(self) -> None:
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        probe_script = (
            "import tkinter as tk; "
            "root = tk.Tk(); root.title('Phase2ProbeWindow'); root.geometry('240x80'); "
            "root.mainloop()"
        )
        exe = str(pythonw) if pythonw.exists() else sys.executable
        proc = subprocess.Popen(
            [exe, "-c", probe_script],
            creationflags=0x08000000,
        )
        try:
            deadline = time.time() + 15
            found = None
            while time.time() < deadline:
                resolution = process_manager.resolve_close_targets("Phase2ProbeWindow")
                if resolution.get("count"):
                    found = resolution
                    break
                if proc.poll() is not None:
                    break
                time.sleep(0.5)
            self.assertIsNotNone(found, "probe window should resolve by title")
            self.assertEqual(found["count"], 1)
            outcome = process_manager.smart_close("Phase2ProbeWindow", confirmed=True)
            self.assertTrue(outcome["ok"], outcome.get("message"))
            deadline = time.time() + 10
            while time.time() < deadline and proc.poll() is None:
                time.sleep(0.3)
            self.assertIsNotNone(proc.poll(), "probe process should have exited")
        finally:
            if proc.poll() is None:
                proc.kill()


class TaskAutomatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tasks_path = Path(self._tmpdir.name) / "custom_tasks.json"
        self.db_path = Path(self._tmpdir.name) / "scheduler.db"

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_parse_steps(self) -> None:
        steps = task_automator.parse_steps("open discord then set volume to 40")
        self.assertEqual([s["type"] for s in steps], ["open_app", "set_volume"])
        self.assertEqual(steps[1]["percent"], 40)

        steps = task_automator.parse_steps("that opens Discord then sets volume to 40")
        self.assertEqual([s["type"] for s in steps], ["open_app", "set_volume"])

        steps = task_automator.parse_steps("lower discord volume by 20 then wait 2 seconds")
        self.assertEqual(steps[0]["type"], "set_app_volume")
        self.assertEqual(steps[0]["delta"], 20)
        self.assertEqual(steps[1], {"type": "wait", "seconds": 2})

        steps = task_automator.parse_steps("ask jarvis to summarize the news")
        self.assertEqual(steps[0]["type"], "jarvis_prompt")
        self.assertEqual(steps[0]["prompt"], "summarize the news")

    def test_parse_save_command(self) -> None:
        parsed = task_automator.parse_save_command(
            "save a task called Morning that opens Discord then sets volume to 40"
        )
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["name"], "Morning")
        self.assertEqual([s["type"] for s in parsed["steps"]], ["open_app", "set_volume"])
        self.assertIn("Morning", parsed["trigger_phrases"])

    def test_parse_schedules(self) -> None:
        self.assertEqual(
            task_automator.parse_schedule("every day at 9 am"),
            {"type": "cron", "value": "0 9 * * *"},
        )
        self.assertEqual(
            task_automator.parse_schedule("every 30 minutes"),
            {"type": "interval", "value": "1800"},
        )
        tomorrow = task_automator.parse_schedule("tomorrow at 9 am")
        self.assertEqual(tomorrow["type"], "once")
        self.assertIn("T09:00:00", tomorrow["value"])

    def test_save_list_trigger_delete(self) -> None:
        task = task_automator.save_task(
            "Quiet Hours",
            steps_text="mute",
            path=self.tasks_path,
        )
        self.assertEqual(task["permission_tier"], 1)
        self.assertEqual(task["game_mode_policy"], "allow_silent")
        self.assertEqual(task_automator.find_by_trigger("quiet hours", path=self.tasks_path)["name"], "Quiet Hours")
        self.assertEqual(len(task_automator.list_tasks(path=self.tasks_path)), 1)

        tier2 = task_automator.save_task(
            "Shutdown Apps",
            steps_text="close whatsapp",
            path=self.tasks_path,
        )
        self.assertEqual(tier2["permission_tier"], 2)
        self.assertEqual(tier2["game_mode_policy"], "defer")

        removed = task_automator.delete_task("Quiet Hours", path=self.tasks_path)
        self.assertEqual(removed["name"], "Quiet Hours")
        self.assertIsNone(task_automator.get_task("Quiet Hours", path=self.tasks_path))

    def test_execute_dry_run_has_no_side_effects(self) -> None:
        before = round(fast_actions._get_master() * 100)
        task_automator.save_task(
            "Focus", steps_text="set volume to 17 then open discord", path=self.tasks_path
        )
        result = task_automator.execute_task("Focus", path=self.tasks_path, dry_run=True)
        self.assertTrue(result["ok"], result)
        self.assertIn("Dry run", result["message"])
        self.assertEqual(round(fast_actions._get_master() * 100), before)

    def test_execute_volume_step_real(self) -> None:
        original = round(fast_actions._get_master() * 100)
        target = 23 if original != 23 else 24
        task_automator.save_task(
            "Vol", steps_text=f"set volume to {target}", path=self.tasks_path
        )
        try:
            result = task_automator.execute_task("Vol", path=self.tasks_path)
            self.assertTrue(result["ok"], result)
            self.assertEqual(round(fast_actions._get_master() * 100), target)
        finally:
            fast_actions.handle(f"volume {original}")

    def test_execute_jarvis_prompt_with_runner(self) -> None:
        seen: list[str] = []
        task_automator.save_task(
            "News", steps_text="ask jarvis to summarize the news", path=self.tasks_path
        )
        result = task_automator.execute_task(
            "News",
            path=self.tasks_path,
            prompt_runner=lambda prompt: seen.append(prompt) or "Summary ready.",
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(seen, ["summarize the news"])

    def test_execute_tier2_requires_confirmation(self) -> None:
        task_automator.save_task(
            "Closer", steps_text="close whatsapp", path=self.tasks_path
        )
        blocked = task_automator.execute_task("Closer", path=self.tasks_path)
        self.assertFalse(blocked["ok"])
        self.assertTrue(blocked.get("needs_confirmation"))
        self.assertIn("Tier 2", blocked["message"])

    def test_schedule_registration_temp_db(self) -> None:
        task = task_automator.save_task(
            "Daily Vol",
            steps_text="set volume to 30",
            schedule={"type": "interval", "value": "1800"},
            path=self.tasks_path,
            register=False,
        )
        # Registration uses the default scheduler path; rerun against temp DB.
        scheduler_id, error = task_automator.register_schedule(task, db_path=self.db_path)
        self.assertIsNone(error)
        self.assertTrue(scheduler_id)
        from openjarvis.scheduler.store import SchedulerStore

        store = SchedulerStore(self.db_path)
        try:
            row = store.get_task(scheduler_id)
        finally:
            store.close()
        self.assertIsNotNone(row)
        self.assertIn("custom_task", row["prompt"])
        self.assertEqual(row["schedule_type"], "interval")

        task["scheduler_id"] = scheduler_id
        task_automator.unregister_schedule(task, db_path=self.db_path)
        store = SchedulerStore(self.db_path)
        try:
            self.assertIsNone(store.get_task(scheduler_id))
        finally:
            store.close()


class RouterIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._old_tasks_env = os.environ.get("JARVIS_CUSTOM_TASKS_PATH")
        self._old_db_env = os.environ.get("JARVIS_SCHEDULER_DB")
        os.environ["JARVIS_CUSTOM_TASKS_PATH"] = str(Path(self._tmpdir.name) / "custom_tasks.json")
        os.environ["JARVIS_SCHEDULER_DB"] = str(Path(self._tmpdir.name) / "scheduler.db")
        task_automator._TASK_CACHE = None

    def tearDown(self) -> None:
        if self._old_tasks_env is None:
            os.environ.pop("JARVIS_CUSTOM_TASKS_PATH", None)
        else:
            os.environ["JARVIS_CUSTOM_TASKS_PATH"] = self._old_tasks_env
        if self._old_db_env is None:
            os.environ.pop("JARVIS_SCHEDULER_DB", None)
        else:
            os.environ["JARVIS_SCHEDULER_DB"] = self._old_db_env
        task_automator._TASK_CACHE = None
        self._tmpdir.cleanup()

    def test_save_trigger_and_wake_gate(self) -> None:
        saved = fast_actions.handle(
            "save a task called Focus Mode that sets volume to 25",
            wake_word_verified=True,
        )
        self.assertEqual(saved.action, "save_custom_task")
        self.assertTrue(saved.ok, saved.response)
        self.assertEqual(saved.details["tier"], 1)

        rejected = fast_actions.handle("focus mode", wake_word_verified=False, dry_run=True)
        self.assertEqual(rejected.action, "custom_task_rejected")
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.response, "")

        before = round(fast_actions._get_master() * 100)
        ran = fast_actions.handle("focus mode", wake_word_verified=True, dry_run=True)
        self.assertEqual(ran.action, "run_custom_task")
        self.assertTrue(ran.ok, ran.response)
        self.assertIn("Dry run", ran.response)
        self.assertEqual(round(fast_actions._get_master() * 100), before)

    def test_list_and_delete_with_confirmation(self) -> None:
        fast_actions.handle(
            "save a task called Focus Mode that sets volume to 25",
            wake_word_verified=True,
        )
        listed = fast_actions.handle("list my tasks")
        self.assertEqual(listed.action, "list_custom_tasks")
        self.assertIn("focus", listed.response.lower())

        blocked = fast_actions.handle("delete task Focus Mode", wake_word_verified=True)
        self.assertFalse(blocked.ok)
        self.assertTrue(blocked.details.get("needs_confirmation"))
        self.assertIsNotNone(task_automator.get_task("Focus Mode"))

        prompts: list[str] = []

        def confirm(prompt: str) -> bool:
            prompts.append(prompt)
            return True

        deleted = fast_actions.handle(
            "delete task Focus Mode", wake_word_verified=True, confirm=confirm
        )
        self.assertTrue(deleted.ok, deleted.response)
        self.assertEqual(len(prompts), 1)
        self.assertIsNone(task_automator.get_task("Focus Mode"))

    def test_schedule_via_router(self) -> None:
        fast_actions.handle(
            "save a task called Daily Vol that sets volume to 30",
            wake_word_verified=True,
        )
        scheduled = fast_actions.handle(
            "schedule task Daily Vol every 30 minutes", wake_word_verified=True
        )
        self.assertEqual(scheduled.action, "schedule_custom_task")
        self.assertTrue(scheduled.ok, scheduled.response)
        task = task_automator.get_task("Daily Vol")
        self.assertEqual(task["schedule"], {"type": "interval", "value": "1800"})
        self.assertTrue(task.get("scheduler_id"))

    def test_close_is_tier2_and_open_defers_in_game(self) -> None:
        dry = fast_actions.handle("close whatsapp", dry_run=True)
        self.assertEqual(dry.action, "close_app")
        self.assertEqual(dry.details.get("tier"), 2)
        self.assertIn("Dry run", dry.response)

        blocked = fast_actions.handle("open discord", in_game=True)
        self.assertEqual(blocked.action, "open_app")
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.response, "Blocked.")
        self.assertTrue(blocked.details.get("deferred"))

    def test_service_restart_dry_run(self) -> None:
        result = fast_actions.handle("restart spooler service", dry_run=True)
        self.assertEqual(result.action, "service_restart")
        self.assertTrue(result.ok)
        self.assertIn("Dry run", result.response)
        self.assertEqual(result.details.get("tier"), 2)

    def test_management_matching(self) -> None:
        intent, values = fast_actions.match_intent(
            "save a task called Morning that opens Discord then sets volume to 40"
        )
        self.assertEqual(intent, "save_custom_task")
        self.assertEqual(values["name"], "Morning")
        intent, values = fast_actions.match_intent("run task Morning")
        self.assertEqual(intent, "run_custom_task")
        intent, _ = fast_actions.match_intent("list my tasks")
        self.assertEqual(intent, "list_custom_tasks")


class WorkerIntegrationTests(unittest.TestCase):
    """process_job wiring: guard snapshot + confirm + prompt runner."""

    @classmethod
    def setUpClass(cls) -> None:
        wake_dir = Path(os.environ.get("LOCALAPPDATA", "")) / "OpenJarvis" / "wake"
        sys.path.insert(0, str(wake_dir))
        import jarvis_turn

        cls.turn = jarvis_turn

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.job = Path(self._tmpdir.name) / "job"
        self.job.mkdir()
        (self.job / "command.wav").write_bytes(b"RIFF")
        self.spoken: list[str] = []
        self.history: list[tuple[str, str]] = []

        class _Log:
            def info(self, *a, **k): pass
            def warning(self, *a, **k): pass
            def error(self, *a, **k): pass
            def exception(self, *a, **k): pass
            def debug(self, *a, **k): pass

        self.log = _Log()
        self._patches = []

    def tearDown(self) -> None:
        for patch in reversed(self._patches):
            patch.stop()
        self._tmpdir.cleanup()

    def _patch(self, obj, name, value):
        from unittest.mock import patch

        patcher = patch.object(obj, name, value)
        patcher.start()
        self._patches.append(patcher)
        return value

    def _guard(self, *, in_game: bool):
        return {
            "in_game": in_game,
            "active_app": "cs2.exe" if in_game else "opera.exe",
            "reason": "known game executable" if in_game else "",
            "cpu_percent": 10.0,
            "ram_percent": 50.0,
            "gpu_vram_used_mb": 8000,
        }

    def test_close_app_asks_tier2_confirmation(self) -> None:
        turn = self.turn
        prompts: list[str] = []
        calls: dict = {}

        def fake_confirm(prompt: str, session=None, log=None) -> bool:
            prompts.append(prompt)
            return True

        def fake_smart_close(query, **kwargs):
            calls.update(kwargs)
            approved = kwargs["confirm"]("Tier 2 confirmation. Close WhatsApp? Found 1 process.")
            return {
                "ok": approved,
                "app": "WhatsApp",
                "message": "Closed WhatsApp." if approved else "Cancelled.",
                "count": 1,
                "total_ram_mb": 180.0,
                "matches": [{"exe": "WhatsApp.Root.exe"}],
                "closed": ["WhatsApp.Root.exe"],
                "forced": [],
                "still_running": [],
            }

        self._patch(turn, "_transcribe", lambda s, a, log: "Close WhatsApp.")
        self._patch(turn, "_speak", lambda s, text, log: self.spoken.append(text))
        self._patch(turn, "_voice_confirm_text", fake_confirm)
        self._patch(turn, "_save_history", lambda q, a: self.history.append((q, a)))
        self._patch(turn.common, "beep", lambda kind: None)
        self._patch(turn.context_guard, "detect_game_mode", lambda: self._guard(in_game=False))
        self._patch(process_manager, "smart_close", fake_smart_close)

        def no_agent(runtime, log):
            raise AssertionError("LLM agent must not load for fast close")

        self._patch(turn, "_ensure_agent", no_agent)

        turn.process_job(self.job, object(), {"agent": None}, self.log)
        self.assertTrue((self.job / "done").exists())
        self.assertEqual(len(prompts), 1)
        self.assertIn("WhatsApp", prompts[0])
        self.assertIn("Closed WhatsApp.", self.spoken)
        self.assertIsNotNone(calls.get("confirm"))

    def test_open_app_deferred_in_game_via_worker(self) -> None:
        turn = self.turn
        self._patch(turn, "_transcribe", lambda s, a, log: "open discord")
        self._patch(turn, "_speak", lambda s, text, log: self.spoken.append(text))
        self._patch(turn, "_save_history", lambda q, a: self.history.append((q, a)))
        self._patch(turn.common, "beep", lambda kind: None)
        self._patch(turn.context_guard, "detect_game_mode", lambda: self._guard(in_game=True))
        self._patch(
            process_manager,
            "open_app",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not open in game")),
        )
        turn.process_job(self.job, object(), {"agent": None}, self.log)
        self.assertIn("Blocked.", self.spoken)

    def test_transcript_normalization_and_hotwords(self) -> None:
        turn = self.turn
        self.assertIn("Deafen", turn.STT_HOTWORDS)
        normalized = turn.common.normalize_app_names("Click the death and button on Discord.")
        self.assertIn("deafen", normalized.lower())
        opened = turn.common.normalize_app_names("Hoping Spotify.")
        self.assertTrue(opened.lower().startswith("open"), opened)

    def test_cancel_phrases_recognized_by_worker(self) -> None:
        turn = self.turn
        for phrase in (
            "cancel",
            "Cancel it!",
            "stop",
            "abort",
            "nvm",
            "nevermind",
            "never mind",
            "cancel the shutdown",
        ):
            self.assertTrue(turn._is_cancel_phrase(phrase), phrase)
        for phrase in ("keep going", "continue", "good night", ""):
            self.assertFalse(turn._is_cancel_phrase(phrase), phrase)

    def test_during_speech_cancel_matcher(self) -> None:
        turn = self.turn
        warning = fast_actions._GOODNIGHT_SPEECH
        # Jarvis's own warning echo must not false-trigger.
        self.assertFalse(turn._cancel_beyond_warning_echo(warning))
        self.assertFalse(turn._cancel_beyond_warning_echo(""))
        self.assertFalse(turn._cancel_beyond_warning_echo("the weather is nice today"))
        # Shouts over the TTS leave extra cancel tokens beyond the echo.
        self.assertTrue(turn._cancel_beyond_warning_echo(warning + " cancel"))
        self.assertTrue(turn._cancel_beyond_warning_echo("Cancel!"))
        self.assertTrue(turn._cancel_beyond_warning_echo("stop stop"))
        self.assertTrue(turn._cancel_beyond_warning_echo("nvm"))
        self.assertTrue(turn._cancel_beyond_warning_echo("never mind"))
        self.assertTrue(
            turn._cancel_beyond_warning_echo("shutting down in ten seconds, abort abort")
        )

    def _goodnight_job(self, transcripts, *, pre_cancel_result=False):
        from unittest.mock import patch
        import subprocess as sp

        turn = self.turn
        (self.job / "meta.json").write_text(
            '{"wake_word_verified": true, "wake_age_seconds": 1.0}', encoding="utf-8"
        )
        heard_iter = iter(transcripts)
        script_calls: list = []
        pre_calls: list = []
        post_calls: list = []

        def fake_run_goodnight(*, cancel, dry_run, runner):
            script_calls.append({"cancel": cancel, "dry_run": dry_run})
            return sp.CompletedProcess([], 0, "Starting shutdown in 10 seconds.", "")

        self._patch(turn, "_transcribe", lambda s, a, log: next(heard_iter))
        self._patch(turn, "_speak", lambda s, text, log: self.spoken.append(text))
        self._patch(turn, "_save_history", lambda q, a: self.history.append((q, a)))
        self._patch(turn.common, "beep", lambda kind: None)
        self._patch(
            turn.common,
            "record_until_silence",
            lambda **kwargs: b"RIFF",
        )
        self._patch(turn.context_guard, "detect_game_mode", lambda: self._guard(in_game=False))
        self._patch(fast_actions, "_run_goodnight", fake_run_goodnight)

        def fake_pre_cancel(session, log):
            pre_calls.append(True)
            return pre_cancel_result

        self._patch(turn, "_goodnight_pre_cancel", fake_pre_cancel)
        self._patch(
            turn,
            "_goodnight_cancel_window",
            lambda session, log: post_calls.append(True),
        ),

        def no_agent(runtime, log):
            raise AssertionError("LLM agent must not load for good night")

        self._patch(turn, "_ensure_agent", no_agent)
        with patch.dict(os.environ):
            os.environ.pop("JARVIS_GOODNIGHT_DRYRUN", None)
            turn.process_job(self.job, object(), {"agent": None}, self.log)
        return script_calls, pre_calls, post_calls

    def test_goodnight_cancel_shouted_during_speech_skips_script(self) -> None:
        warning = fast_actions._GOODNIGHT_SPEECH
        script_calls, pre_calls, _post = self._goodnight_job(
            ["good night", warning + " cancel"]
        )
        self.assertEqual(script_calls, [])  # shutdown script never ran
        self.assertEqual(pre_calls, [])  # during-speech check already caught it
        self.assertIn("Shutdown cancelled.", self.spoken)

    def test_goodnight_warning_only_still_runs_script(self) -> None:
        warning = fast_actions._GOODNIGHT_SPEECH
        script_calls, pre_calls, post_calls = self._goodnight_job(
            ["good night", warning]
        )
        self.assertEqual(len(script_calls), 1)
        self.assertFalse(script_calls[0]["cancel"])
        self.assertEqual(len(pre_calls), 1)  # post-speech listen consulted
        self.assertEqual(len(post_calls), 1)  # countdown listen armed

    def test_custom_task_trigger_via_worker(self) -> None:
        turn = self.turn
        original = round(fast_actions._get_master() * 100)
        target = 31 if original != 31 else 32
        with tempfile.TemporaryDirectory() as tmp:
            tasks_path = Path(tmp) / "custom_tasks.json"
            task_automator.save_task(
                "Focus Mode", steps_text=f"set volume to {target}", path=tasks_path
            )
            old_env = os.environ.get("JARVIS_CUSTOM_TASKS_PATH")
            os.environ["JARVIS_CUSTOM_TASKS_PATH"] = str(tasks_path)
            task_automator._TASK_CACHE = None
            try:
                (self.job / "meta.json").write_text(
                    '{"wake_word_verified": true, "wake_age_seconds": 1.0}',
                    encoding="utf-8",
                )
                self._patch(turn, "_transcribe", lambda s, a, log: "focus mode")
                self._patch(turn, "_speak", lambda s, text, log: self.spoken.append(text))
                self._patch(turn, "_save_history", lambda q, a: self.history.append((q, a)))
                self._patch(turn.common, "beep", lambda kind: None)
                self._patch(
                    turn.context_guard, "detect_game_mode", lambda: self._guard(in_game=False)
                )

                def no_agent(runtime, log):
                    raise AssertionError("LLM agent must not load for Tier-1 task")

                self._patch(turn, "_ensure_agent", no_agent)
                turn.process_job(self.job, object(), {"agent": None}, self.log)
            finally:
                if old_env is None:
                    os.environ.pop("JARVIS_CUSTOM_TASKS_PATH", None)
                else:
                    os.environ["JARVIS_CUSTOM_TASKS_PATH"] = old_env
                task_automator._TASK_CACHE = None
                fast_actions.handle(f"volume {original}")
        self.assertTrue(any("Task" in s or "Volume" in s for s in self.spoken), self.spoken)


class OpenJarvisToolTests(unittest.TestCase):
    def test_custom_task_tool_registered_and_works(self) -> None:
        import openjarvis.tools  # noqa: F401
        from openjarvis.core.registry import ToolRegistry
        from openjarvis.tools.custom_task import CustomTaskTool

        self.assertTrue(ToolRegistry.contains("custom_task"))
        tool = CustomTaskTool()
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("JARVIS_CUSTOM_TASKS_PATH")
            os.environ["JARVIS_CUSTOM_TASKS_PATH"] = str(Path(tmp) / "custom_tasks.json")
            task_automator._TASK_CACHE = None
            try:
                saved = tool.execute(
                    action="save",
                    name="ToolTask",
                    steps="set volume to 44",
                )
                self.assertTrue(saved.success, saved.content)
                listed = tool.execute(action="list")
                self.assertTrue(listed.success)
                self.assertIn("ToolTask", listed.content)
                refused = tool.execute(action="delete", name="ToolTask")
                self.assertFalse(refused.success)
                self.assertIn("confirmation", refused.content.lower())
                deleted = tool.execute(action="delete", name="ToolTask", confirmed=True)
                self.assertTrue(deleted.success, deleted.content)
            finally:
                if old is None:
                    os.environ.pop("JARVIS_CUSTOM_TASKS_PATH", None)
                else:
                    os.environ["JARVIS_CUSTOM_TASKS_PATH"] = old
                task_automator._TASK_CACHE = None


if __name__ == "__main__":
    unittest.main(verbosity=2)
