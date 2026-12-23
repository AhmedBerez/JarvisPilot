"""Non-blocking verification for the Phase 5 two-model local routing.

Run with the OpenJarvis venv Python:
  python test_phase5.py

All model calls are injected fakes: no network, no VRAM, no real clicks.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

WORKSPACE = Path(__file__).resolve().parent
sys.path.insert(0, str(WORKSPACE))

import fast_actions
import llm_router


def _fake_response(text: str, model: str) -> dict:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
        "usage": {},
    }


class TwoModelRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._old_state = os.environ.get("JARVIS_ROUTER_STATE")
        self._old_cloud = os.environ.get("JARVIS_CLOUD_TIERS")
        os.environ["JARVIS_ROUTER_STATE"] = str(Path(self._tmpdir.name) / "router_state.json")
        os.environ.pop("JARVIS_CLOUD_TIERS", None)  # default: 100% local
        llm_router._STATE_CACHE = None
        llm_router._reset_cooldowns()
        self.calls: list[dict] = []

    def tearDown(self) -> None:
        for name, old in (("JARVIS_ROUTER_STATE", self._old_state), ("JARVIS_CLOUD_TIERS", self._old_cloud)):
            if old is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old
        llm_router._STATE_CACHE = None
        self._tmpdir.cleanup()

    def _fake_model_call(self, messages, tools, *, model, think=False, keep_alive="10m", **kwargs):
        self.calls.append({"model": model, "think": think, "keep_alive": keep_alive, **kwargs})
        return _fake_response("ok", model)

    def _route(self, payload, *, in_game=False):
        with (
            patch.object(llm_router, "_call_ollama_model", side_effect=self._fake_model_call),
            patch.object(llm_router, "_in_game", return_value=in_game),
            patch.object(llm_router, "_unload_all_models", return_value=[]) as unload_mock,
            patch.object(llm_router, "internet_available", side_effect=AssertionError("cloud must not be probed in local mode")),
        ):
            response, routing = llm_router.route_chat(payload)
        return response, routing, unload_mock

    def test_simple_query_routes_to_light_model(self) -> None:
        _response, routing, _unload = self._route(
            {"messages": [{"role": "user", "content": "what time is it"}]}
        )
        self.assertEqual(routing["tier"], 1)
        self.assertEqual(routing["model"], "qwen3.5:2b")
        self.assertEqual(self.calls[0]["think"], False)
        self.assertEqual(self.calls[0]["keep_alive"], "10m")

    def test_light_model_env_override(self) -> None:
        with patch.dict(os.environ, {"JARVIS_LIGHT_MODEL": "qwen3.5:1.5b"}):
            _response, routing, _unload = self._route(
                {"messages": [{"role": "user", "content": "what time is it"}]}
            )
        self.assertEqual(routing["model"], "qwen3.5:1.5b")
        self.assertEqual(self.calls[0]["model"], "qwen3.5:1.5b")

    def test_simple_tool_call_routes_to_light_model(self) -> None:
        tools = [{"type": "function", "function": {"name": "open_app", "parameters": {"type": "object", "properties": {}}}}]
        _response, routing, _unload = self._route({
            "messages": [{"role": "user", "content": "open discord"}],
            "tools": tools,
        })
        self.assertEqual(routing["tier"], 1)
        self.assertEqual(self.calls[0]["model"], "qwen3.5:2b")

    def test_big_triggers_route_to_heavy_model(self) -> None:
        prompts = [
            "think hard about this architecture problem",
            "give me a deep analysis of the logs",
            "this is a complex scheduling problem",
            "use big model for this one",
            "refactor this Python function and fix the bug",
            "create a presentation report about sales",
            "write a script to rename these files",
        ]
        for prompt in prompts:
            self.calls.clear()
            _response, routing, _unload = self._route(
                {"messages": [{"role": "user", "content": prompt}]}
            )
            self.assertEqual(routing["tier"], 2, prompt)
            self.assertEqual(routing["model"], "qwen3.5:9b", prompt)
            self.assertTrue(self.calls[0]["think"], prompt)
            self.assertEqual(self.calls[0]["keep_alive"], "60s", prompt)

    def test_deep_reasoning_and_force_big_state(self) -> None:
        _r, routing, _u = self._route({
            "messages": [{"role": "user", "content": "hello"}],
            "deep_reasoning": True,
        })
        self.assertEqual(routing["tier"], 2)

        self.calls.clear()
        llm_router.set_force_big(True)
        llm_router._STATE_CACHE = None
        _r, routing, _u = self._route({"messages": [{"role": "user", "content": "hello"}]})
        self.assertEqual(routing["tier"], 2)
        self.assertEqual(self.calls[0]["model"], "qwen3.5:9b")

    def test_long_prompt_routes_big(self) -> None:
        long_text = "summarize this. " + ("word " * 2000)
        _r, routing, _u = self._route({"messages": [{"role": "user", "content": long_text}]})
        self.assertEqual(routing["tier"], 2)

    def test_in_game_blocks_heavy_and_unloads(self) -> None:
        _r, routing, unload_mock = self._route(
            {"messages": [{"role": "user", "content": "think hard about this refactor bug"}]},
            in_game=True,
        )
        self.assertEqual(routing["tier"], 1)
        self.assertEqual(routing["model"], "qwen3.5:2b")
        self.assertEqual(self.calls[0]["keep_alive"], 0)  # light model also unloaded after
        unload_mock.assert_called_once()
        statuses = [a["status"] for a in routing["attempts"]]
        self.assertIn("blocked_in_game", statuses)

    def test_in_game_force_override_allows_heavy_with_zero_keepalive(self) -> None:
        _r, routing, _u = self._route(
            {"messages": [{"role": "user", "content": "think hard about this refactor, override"}]},
            in_game=True,
        )
        self.assertEqual(routing["tier"], 2)
        self.assertEqual(self.calls[0]["keep_alive"], 0)

    def test_light_failure_falls_back_to_heavy(self) -> None:
        def flaky(messages, tools, *, model, **kwargs):
            self.calls.append({"model": model, **kwargs})
            if model == "qwen3.5:2b":
                raise llm_router.RouterUpstreamError("boom", tier=3)
            return _fake_response("ok", model)

        with (
            patch.object(llm_router, "_call_ollama_model", side_effect=flaky),
            patch.object(llm_router, "_in_game", return_value=False),
        ):
            _r, routing = llm_router.route_chat({"messages": [{"role": "user", "content": "hello"}]})
        self.assertEqual(routing["tier"], 2)
        self.assertEqual([c["model"] for c in self.calls], ["qwen3.5:2b", "qwen3.5:9b"])

    def test_vision_always_light_even_for_complex_words(self) -> None:
        payload = {
            "vision": True,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "click the complex button"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
            ]}],
        }
        _r, routing, _u = self._route(payload)
        self.assertEqual(routing["tier"], 1)
        self.assertEqual(self.calls[0]["model"], "qwen3.5:2b")

    def test_vision_blocked_in_game(self) -> None:
        payload = {
            "vision": True,
            "messages": [{"role": "user", "content": "click settings"}],
        }
        with (
            patch.object(llm_router, "_call_ollama_model", side_effect=self._fake_model_call),
            patch.object(llm_router, "_in_game", return_value=True),
        ):
            with self.assertRaises(llm_router.RouterExhausted) as ctx:
                llm_router.route_chat(payload)
        self.assertEqual(ctx.exception.attempts[0]["error"], "blocked_in_game")
        self.assertEqual(self.calls, [])


class VoiceTogglePhase5Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.state = str(Path(self._tmpdir.name) / "router_state.json")
        self._old = os.environ.get("JARVIS_ROUTER_STATE")
        os.environ["JARVIS_ROUTER_STATE"] = self.state
        llm_router._STATE_CACHE = None

    def tearDown(self) -> None:
        if self._old is None:
            os.environ.pop("JARVIS_ROUTER_STATE", None)
        else:
            os.environ["JARVIS_ROUTER_STATE"] = self._old
        llm_router._STATE_CACHE = None
        self._tmpdir.cleanup()

    def test_big_and_fast_mode_toggles(self) -> None:
        rejected = fast_actions.handle("use big model", wake_word_verified=False)
        self.assertEqual(rejected.action, "mode_rejected")
        self.assertFalse(llm_router.load_state()["force_big"])

        big = fast_actions.handle("use big model", wake_word_verified=True)
        self.assertEqual(big.action, "big_mode")
        self.assertEqual(big.response, "Big model.")
        self.assertTrue(llm_router.load_state()["force_big"])

        fast = fast_actions.handle("fast mode", wake_word_verified=True)
        self.assertEqual(fast.action, "fast_mode")
        self.assertEqual(fast.response, "Fast mode.")
        self.assertFalse(llm_router.load_state()["force_big"])

    def test_toggle_phrase_routing(self) -> None:
        self.assertEqual(fast_actions.match_intent("use big model")[0], "big_mode")
        self.assertEqual(fast_actions.match_intent("big model")[0], "big_mode")
        self.assertEqual(fast_actions.match_intent("fast mode")[0], "fast_mode")
        # Fast PC controls are untouched by mode toggles.
        self.assertEqual(fast_actions.match_intent("volume 40")[0], "volume_set")
        self.assertEqual(fast_actions.match_intent("good night")[0], "goodnight")


class AppScanTests(unittest.TestCase):
    def test_scan_apps_groups_filters_and_writes_manifest(self) -> None:
        import screen_click

        monitors = [
            {"index": 1, "left": 0, "top": 0, "width": 1920, "height": 1080, "primary": True},
            {"index": 2, "left": -1080, "top": -480, "width": 1080, "height": 1920, "primary": False},
        ]
        windows = [
            (111, 4242, (0, 0, 800, 600), "Discord"),
            (222, 5151, (-1080, -480, -200, 300), "Spotify - Web"),
            (333, 9999, (10, 10, 50, 50), "Gadget"),  # too small: filtered
        ]
        infos = {
            4242: ("Discord.exe", r"C:\Apps\Discord\Discord.exe"),
            5151: ("Spotify.exe", r"C:\Apps\Spotify.exe"),
            9999: ("Rainmeter.exe", r"C:\Apps\Rainmeter.exe"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "screen_apps.json"
            manifest = screen_click.scan_apps(
                target, windows=windows, monitors=monitors,
                proc_info=lambda pid: infos[pid],
            )
            self.assertTrue(target.is_file())
            loaded = screen_click.load_app_manifest(target)
        self.assertEqual(len(manifest["apps"]), 2)
        by_title = {a["title"]: a for a in manifest["apps"]}
        self.assertEqual(by_title["Discord"]["monitor"], 1)
        self.assertEqual(by_title["Spotify - Web"]["monitor"], 2)
        self.assertEqual(loaded["apps"][0]["exe_name"], "Discord.exe")

    def test_find_app_in_manifest_by_title_and_exe(self) -> None:
        import screen_click

        manifest = {"apps": [
            {"title": "Rocket League - Discord", "exe_name": "Discord.exe", "exe_path": r"C:\Apps\Discord.exe", "pid": 7, "hwnd": 9, "monitor": 2, "x": -1087, "y": 144, "w": 1094, "h": 631},
        ]}
        found = screen_click.find_app_in_manifest("discord", manifest)
        self.assertIsNotNone(found)
        self.assertEqual(found["monitor"], 2)
        self.assertIsNone(screen_click.find_app_in_manifest("spotify", manifest))

    def test_manifest_hint_result(self) -> None:
        import screen_click

        fake = {"apps": [{"title": "Discord", "exe_name": "Discord.exe", "exe_path": "", "pid": 42, "hwnd": 99, "monitor": 2, "x": -100, "y": 50, "w": 800, "h": 600}]}
        with patch.object(screen_click, "load_app_manifest", return_value=fake):
            rect, pid, hwnd = screen_click._manifest_hint_result("discord")
        self.assertEqual(rect, (-100, 50, 700, 650))
        self.assertEqual((pid, hwnd), (42, 99))

    def test_listener_schedules_app_scan(self) -> None:
        wake_text = (
            Path(os.environ.get("LOCALAPPDATA", "")) / "OpenJarvis" / "wake" / "jarvis_wake.py"
        ).read_text(encoding="utf-8")
        self.assertIn("screen-app-scan", wake_text)
        self.assertIn("scan_apps", wake_text)
        self.assertIn("time.sleep(300)", wake_text)


class ScreenClickModelPrefTests(unittest.TestCase):
    def test_default_vision_model_is_light(self) -> None:
        import screen_click

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JARVIS_VISION_MODEL", None)
            with patch.object(screen_click, "ollama_model_names", return_value=["qwen3.5:2b", "qwen3.5:9b", "qwen2.5vl:7b"]):
                self.assertEqual(screen_click.select_vision_model(), "qwen3.5:2b")
        self.assertEqual(screen_click._DEFAULT_VISION_MODEL, "qwen3.5:2b")


if __name__ == "__main__":
    unittest.main(verbosity=2)
