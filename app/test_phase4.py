"""Non-blocking verification for Jarvis Phase 4 (hybrid LLM router).

Run with the OpenJarvis venv Python:
  python test_phase4.py

Cloud tiers are simulated with injected fakes — no network, no real keys.
Secret values used here are obvious fakes and must never appear in output.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

WORKSPACE = Path(__file__).resolve().parent
sys.path.insert(0, str(WORKSPACE))

import fast_actions
import llm_router


class EnvDetectionTests(unittest.TestCase):
    def test_env_vars_detected_without_echoing(self) -> None:
        fake = "FAKE-SECRET-DO-NOT-PRINT-12345"
        with patch.dict(os.environ, {"GEMINI_API_KEY": fake}):
            status = llm_router.key_status()
            self.assertTrue(status["gemini"]["present"])
            self.assertEqual(status["gemini"]["source"], "env")
            self.assertNotIn(fake, json.dumps(status))

    def test_dotenv_file_detected_without_echoing(self) -> None:
        fake = "FAKE-DOTENV-SECRET-67890"
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(f"# comment\nOPENROUTER_API_KEY={fake}\n", encoding="utf-8")
            with patch.dict(os.environ, {"JARVIS_ENV_FILE": str(env_file)}):
                os.environ.pop("OPENROUTER_API_KEY", None)
                status = llm_router.key_status()
            self.assertTrue(status["openrouter"]["present"])
            self.assertEqual(status["openrouter"]["source"], "dotenv")
            self.assertNotIn(fake, json.dumps(status))

    def test_missing_keys_reported(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with tempfile.TemporaryDirectory() as tmp:
                with patch.dict(os.environ, {"JARVIS_ENV_FILE": str(Path(tmp) / "absent.env")}):
                    with patch.object(llm_router, "_dotenv_candidates", return_value=[]):
                        status = llm_router.key_status()
        self.assertFalse(status["gemini"]["present"])
        self.assertFalse(status["openrouter"]["present"])


class StatePersistenceTests(unittest.TestCase):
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

    def test_local_online_persistence(self) -> None:
        self.assertFalse(llm_router.load_state()["local_only"])
        llm_router.set_local_only(True)
        self.assertTrue(Path(self.state).is_file())
        self.assertTrue(json.loads(Path(self.state).read_text())["local_only"])
        llm_router._STATE_CACHE = None
        self.assertTrue(llm_router.load_state()["local_only"])
        llm_router.set_local_only(False)
        llm_router._STATE_CACHE = None
        self.assertFalse(llm_router.load_state()["local_only"])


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


class FailoverTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._old_state = os.environ.get("JARVIS_ROUTER_STATE")
        os.environ["JARVIS_ROUTER_STATE"] = str(Path(self._tmpdir.name) / "router_state.json")
        llm_router._STATE_CACHE = None
        llm_router._reset_cooldowns()
        self._old_cloud = os.environ.get("JARVIS_CLOUD_TIERS")
        os.environ["JARVIS_CLOUD_TIERS"] = "1"  # Phase 5: cloud chain is opt-in
        self._old_gemini = os.environ.get("GEMINI_API_KEY")
        self._old_or = os.environ.get("OPENROUTER_API_KEY")
        os.environ["GEMINI_API_KEY"] = "fake-gemini-key"
        os.environ["OPENROUTER_API_KEY"] = "fake-openrouter-key"

    def tearDown(self) -> None:
        for name, old in (("JARVIS_ROUTER_STATE", self._old_state),
                          ("GEMINI_API_KEY", self._old_gemini),
                          ("OPENROUTER_API_KEY", self._old_or),
                          ("JARVIS_CLOUD_TIERS", self._old_cloud)):
            if old is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old
        llm_router._STATE_CACHE = None
        self._tmpdir.cleanup()

    def test_tier1_success_no_failover(self) -> None:
        with (
            patch.object(llm_router, "internet_available", return_value=True),
            patch.object(llm_router, "_call_gemini", return_value=_fake_response("hi", llm_router.GEMINI_MODEL)) as gemini,
            patch.object(llm_router, "_call_openrouter", side_effect=AssertionError("tier2 must not run")) as openrouter,
        ):
            response, routing = llm_router.route_chat({"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(routing["tier"], 1)
        self.assertEqual(response["router"]["model"], llm_router.GEMINI_MODEL)
        kwargs = gemini.call_args.kwargs
        self.assertEqual(kwargs.get("reasoning"), "low")

    def test_tier1_timeout_fails_over_to_tier2(self) -> None:
        def boom(*a, **k):
            raise llm_router.RouterUpstreamError("timed out", tier=1)

        with (
            patch.object(llm_router, "internet_available", return_value=True),
            patch.object(llm_router, "_call_gemini", side_effect=boom),
            patch.object(llm_router, "_call_openrouter", return_value=_fake_response("yo", llm_router.OPENROUTER_MODEL)),
        ):
            _response, routing = llm_router.route_chat({"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(routing["tier"], 2)
        self.assertEqual([a["tier"] for a in routing["attempts"]], [1, 2])

    def test_tier1_429_and_tier2_5xx_fall_to_local(self) -> None:
        def rate_limited(*a, **k):
            raise llm_router.RouterUpstreamError("HTTP 429", status=429, tier=1)

        def server_error(*a, **k):
            raise llm_router.RouterUpstreamError("HTTP 503", status=503, tier=2)

        with (
            patch.object(llm_router, "internet_available", return_value=True),
            patch.object(llm_router, "_call_gemini", side_effect=rate_limited),
            patch.object(llm_router, "_call_openrouter", side_effect=server_error),
            patch.object(llm_router, "_call_ollama", return_value=_fake_response("local", "qwen3.5:9b")) as ollama,
        ):
            _response, routing = llm_router.route_chat({"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(routing["tier"], 3)
        self.assertEqual([a["tier"] for a in routing["attempts"]], [1, 2, 3])
        self.assertEqual(ollama.call_args.kwargs.get("vision"), False)

    def test_local_only_skips_cloud(self) -> None:
        llm_router.set_local_only(True)
        llm_router._STATE_CACHE = None
        with (
            patch.object(llm_router, "internet_available", side_effect=AssertionError("must not probe when local_only")),
            patch.object(llm_router, "_call_gemini", side_effect=AssertionError("tier1 must be skipped")),
            patch.object(llm_router, "_call_openrouter", side_effect=AssertionError("tier2 must be skipped")),
            patch.object(llm_router, "_call_ollama", return_value=_fake_response("local", "qwen3.5:9b")),
        ):
            _response, routing = llm_router.route_chat({"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(routing["tier"], 3)

    def test_offline_skips_cloud_and_minimal_reasoning_coerced(self) -> None:
        with (
            patch.object(llm_router, "internet_available", return_value=False),
            patch.object(llm_router, "_call_gemini", side_effect=AssertionError("offline must skip tier1")),
            patch.object(llm_router, "_call_ollama", return_value=_fake_response("local", "qwen3.5:9b")),
        ):
            _response, routing = llm_router.route_chat(
                {"messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "minimal"}
            )
        self.assertEqual(routing["tier"], 3)

    def test_react_text_mode_strips_native_tools(self) -> None:
        seen: dict = {}

        def fake_gemini(messages, tools, **kwargs):
            seen["tools"] = tools
            return _fake_response("ok", llm_router.GEMINI_MODEL)

        system = "You are ReAct. Respond with Thought:, Action:, or Final Answer:."
        tools = [{"type": "function", "function": {"name": "calculator", "parameters": {"type": "object", "properties": {}}}}]
        with (
            patch.object(llm_router, "internet_available", return_value=True),
            patch.object(llm_router, "_call_gemini", side_effect=fake_gemini),
        ):
            llm_router.route_chat({
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": "2+2?"}],
                "tools": tools,
            })
        self.assertIsNone(seen["tools"])

    def test_cloud_cooldown_skips_retry_within_window(self) -> None:
        calls = {"gemini": 0}

        def flaky_gemini(*a, **k):
            calls["gemini"] += 1
            raise llm_router.RouterUpstreamError("HTTP 503", status=503, tier=1)

        with (
            patch.object(llm_router, "internet_available", return_value=True),
            patch.object(llm_router, "_call_gemini", side_effect=flaky_gemini),
            patch.object(llm_router, "_call_openrouter", side_effect=llm_router.RouterUpstreamError("HTTP 429", status=429, tier=2)),
            patch.object(llm_router, "_call_ollama", return_value=_fake_response("local", "qwen3.5:9b")),
        ):
            llm_router.route_chat({"messages": [{"role": "user", "content": "hi"}]})
            _resp, routing = llm_router.route_chat({"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(calls["gemini"], 1)  # second call skipped Tier 1
        self.assertEqual(routing["attempts"][0]["status"], "skipped_cooldown")
        self.assertEqual(routing["tier"], 3)

    def test_exhausted_raises_with_attempts(self) -> None:
        def boom(*a, **k):
            raise llm_router.RouterUpstreamError("down", tier=3)

        with (
            patch.object(llm_router, "internet_available", return_value=True),
            patch.object(llm_router, "_call_gemini", side_effect=boom),
            patch.object(llm_router, "_call_openrouter", side_effect=boom),
            patch.object(llm_router, "_call_ollama", side_effect=boom),
        ):
            with self.assertRaises(llm_router.RouterExhausted) as ctx:
                llm_router.route_chat({"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual([a["tier"] for a in ctx.exception.attempts], [1, 2, 3])


class CustomProviderTests(unittest.TestCase):
    """User-supplied OpenAI-compatible API/model, simulated with fakes."""

    FAKE_KEY = "tk-test-custom-key-DO-NOT-PRINT"

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "home"
        self.home.mkdir()
        self.env_file = self.home / ".env"
        self._saved_env = {
            name: os.environ.get(name)
            for name in (
                "OPENJARVIS_HOME",
                "JARVIS_ENV_FILE",
                "JARVIS_ROUTER_STATE",
                "JARVIS_CLOUD_TIERS",
                "JARVIS_CUSTOM_API_ENABLED",
                "JARVIS_CUSTOM_API_BASE_URL",
                "JARVIS_CUSTOM_API_MODEL",
                "JARVIS_CUSTOM_API_KEY",
                "GEMINI_API_KEY",
                "OPENROUTER_API_KEY",
            )
        }
        for name in self._saved_env:
            os.environ.pop(name, None)
        os.environ["OPENJARVIS_HOME"] = str(self.home)
        os.environ["JARVIS_ENV_FILE"] = str(self.home / "absent.env")
        os.environ["JARVIS_ROUTER_STATE"] = str(
            Path(self._tmpdir.name) / "router_state.json"
        )
        self._dotenv_patch = patch.object(
            llm_router, "_dotenv_candidates", return_value=[self.env_file]
        )
        self._dotenv_patch.start()
        llm_router._STATE_CACHE = None
        llm_router._reset_cooldowns()

    def tearDown(self) -> None:
        self._dotenv_patch.stop()
        for name, old in self._saved_env.items():
            if old is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old
        llm_router._STATE_CACHE = None
        llm_router._reset_cooldowns()
        self._tmpdir.cleanup()

    def _configure(
        self,
        *,
        enabled: bool = True,
        url: str = "https://api.example.com/v1",
        model: str = "deepseek-chat",
        key: str | None = FAKE_KEY,
    ) -> None:
        (self.home / "integrations.json").write_text(
            json.dumps(
                {
                    "custom_api_enabled": enabled,
                    "custom_api_base_url": url,
                    "custom_api_model": model,
                }
            ),
            encoding="utf-8",
        )
        key_file = self.home / "custom_api_key.json"
        if key is None:
            try:
                key_file.unlink()
            except FileNotFoundError:
                pass
        else:
            key_file.write_text(json.dumps({"api_key": key}), encoding="utf-8")

    def test_endpoint_building(self) -> None:
        self.assertEqual(
            llm_router.custom_chat_endpoint("https://api.example.com/v1"),
            "https://api.example.com/v1/chat/completions",
        )
        self.assertEqual(
            llm_router.custom_chat_endpoint("https://api.example.com/v1/"),
            "https://api.example.com/v1/chat/completions",
        )
        self.assertEqual(
            llm_router.custom_chat_endpoint(
                "https://api.example.com/v1/chat/completions"
            ),
            "https://api.example.com/v1/chat/completions",
        )
        self.assertEqual(llm_router.custom_chat_endpoint(""), "")

    def test_config_reads_integrations_and_private_key_file(self) -> None:
        self._configure()
        cfg = llm_router._custom_provider_config()
        status = llm_router.custom_provider_status()
        keys = llm_router.key_status()
        models = llm_router._models_payload()
        self.assertTrue(cfg["enabled"])
        self.assertTrue(cfg["configured"])
        self.assertEqual(
            cfg["endpoint"], "https://api.example.com/v1/chat/completions"
        )
        self.assertEqual(cfg["api_key"], self.FAKE_KEY)
        self.assertEqual(cfg["key_source"], "file")
        self.assertTrue(status["enabled"])
        self.assertTrue(status["configured"])
        self.assertTrue(status["key_present"])
        self.assertEqual(status["key_source"], "file")
        self.assertEqual(status["model"], "deepseek-chat")
        self.assertEqual(keys["custom"], {"present": True, "source": "file"})
        self.assertEqual(llm_router._custom_model_name(), "deepseek-chat")
        for safe in (status, keys, models):
            self.assertNotIn(self.FAKE_KEY, json.dumps(safe))
        self.assertIn(
            "deepseek-chat", [m["id"] for m in models["data"]]
        )

    def test_disabled_or_invalid_config_does_not_expose_model(self) -> None:
        self._configure(enabled=False)
        self.assertFalse(llm_router.custom_provider_status()["enabled"])
        self.assertEqual(llm_router._custom_model_name(), "")
        self.assertNotIn(
            "deepseek-chat",
            [m["id"] for m in llm_router._models_payload()["data"]],
        )
        # Non-localhost http:// and malformed URLs are rejected even if the
        # file was edited by hand.
        for bad_url in (
            "http://api.example.com/v1",
            "not-a-url",
            "https://user:pass@api.example.com/v1",
        ):
            self._configure(url=bad_url)
            cfg = llm_router._custom_provider_config()
            self.assertFalse(cfg["configured"], bad_url)
            self.assertEqual(llm_router._custom_model_name(), "")

    def test_env_overrides_and_keyless_server(self) -> None:
        self._configure(enabled=False, key=None)
        with patch.dict(
            os.environ,
            {
                "JARVIS_CUSTOM_API_ENABLED": "1",
                "JARVIS_CUSTOM_API_BASE_URL": "https://env.example.com/v1",
                "JARVIS_CUSTOM_API_MODEL": "env-model",
                "JARVIS_CUSTOM_API_KEY": "tk-env-key",
            },
        ):
            cfg = llm_router._custom_provider_config()
            status = llm_router.custom_provider_status()
        self.assertTrue(cfg["enabled"])
        self.assertTrue(cfg["configured"])
        self.assertEqual(cfg["model"], "env-model")
        self.assertEqual(cfg["api_key"], "tk-env-key")
        self.assertEqual(cfg["key_source"], "env")
        self.assertNotIn("tk-env-key", json.dumps(status))
        # Local servers without authentication are supported.
        self._configure(url="http://localhost:1234/v1", key=None)
        cfg = llm_router._custom_provider_config()
        self.assertTrue(cfg["configured"])
        self.assertIsNone(cfg["api_key"])
        self.assertFalse(llm_router.custom_provider_status()["key_present"])
        # A .env file is also honored.
        self._configure(enabled=False, key=None)
        self.env_file.write_text(
            "JARVIS_CUSTOM_API_KEY=tk-dotenv-key\n", encoding="utf-8"
        )
        self.assertEqual(
            llm_router.key_status()["custom"], {"present": True, "source": "dotenv"}
        )

    def test_call_custom_posts_openai_payload(self) -> None:
        self._configure()
        captured: dict = {}

        def fake_post(url, payload, headers, timeout):
            captured.update(url=url, payload=payload, headers=headers, timeout=timeout)
            return _fake_response("hello", "deepseek-chat")

        tools = [
            {
                "type": "function",
                "function": {"name": "calculator", "parameters": {"type": "object", "properties": {}}},
            }
        ]
        with patch.object(llm_router, "_post_json", side_effect=fake_post):
            response = llm_router._call_custom(
                [{"role": "user", "content": "hi"}],
                tools,
                max_tokens=64,
                temperature=0.2,
            )
        self.assertEqual(
            captured["url"], "https://api.example.com/v1/chat/completions"
        )
        self.assertEqual(
            captured["headers"]["Authorization"], f"Bearer {self.FAKE_KEY}"
        )
        self.assertEqual(captured["payload"]["model"], "deepseek-chat")
        self.assertFalse(captured["payload"]["stream"])
        self.assertEqual(captured["payload"]["max_tokens"], 64)
        self.assertEqual(captured["payload"]["temperature"], 0.2)
        self.assertEqual(captured["payload"]["tool_choice"], "auto")
        self.assertEqual(captured["payload"]["tools"][0]["type"], "function")
        self.assertEqual(captured["timeout"], llm_router._CUSTOM_TIMEOUT)
        self.assertEqual(response["choices"][0]["message"]["content"], "hello")
        self.assertEqual(response["model"], "deepseek-chat")

        # Keyless local server: no Authorization header.
        self._configure(url="http://localhost:1234/v1", key=None)
        captured.clear()
        with patch.object(llm_router, "_post_json", side_effect=fake_post):
            llm_router._call_custom([{"role": "user", "content": "hi"}], None)
        self.assertNotIn("Authorization", captured["headers"])
        self.assertNotIn("tools", captured["payload"])
        self.assertEqual(captured["url"], "http://localhost:1234/v1/chat/completions")

    def test_custom_route_first_without_cloud_tiers(self) -> None:
        self._configure()
        with (
            patch.object(
                llm_router,
                "_call_custom",
                return_value=_fake_response("custom hi", "deepseek-chat"),
            ) as custom,
            patch.object(
                llm_router,
                "internet_available",
                side_effect=AssertionError("custom route must not need Google probe"),
            ),
            patch.object(
                llm_router,
                "_route_local_two_model",
                side_effect=AssertionError("local must not run when custom succeeds"),
            ),
        ):
            response, routing = llm_router.route_chat(
                {"messages": [{"role": "user", "content": "hi"}]}
            )
        self.assertTrue(custom.called)
        self.assertEqual(routing["provider"], "custom")
        self.assertEqual(routing["tier"], "custom")
        self.assertEqual(routing["model"], "deepseek-chat")
        self.assertEqual(routing["attempts"][0]["status"], "ok")
        self.assertEqual(response["choices"][0]["message"]["content"], "custom hi")

    def _local_fallback(self, attempts):
        attempts.append(
            {"tier": 1, "provider": "ollama", "model": "qwen3.5:2b", "status": "ok"}
        )
        response = _fake_response("local", "qwen3.5:2b")
        response["router"] = {
            "tier": 1,
            "provider": "ollama",
            "model": "qwen3.5:2b",
            "attempts": attempts,
        }
        return response, response["router"]

    def test_custom_failure_falls_back_to_local_when_cloud_off(self) -> None:
        self._configure()

        def fake_local(messages, tools, *, vision, payload, attempts):
            return self._local_fallback(attempts)

        with (
            patch.object(
                llm_router,
                "_call_custom",
                side_effect=llm_router.RouterUpstreamError("HTTP 503", status=503),
            ),
            patch.object(
                llm_router, "_route_local_two_model", side_effect=fake_local
            ) as local,
        ):
            _response, routing = llm_router.route_chat(
                {"messages": [{"role": "user", "content": "hi"}]}
            )
        self.assertTrue(local.called)
        self.assertEqual(routing["provider"], "ollama")
        self.assertEqual([a["tier"] for a in routing["attempts"]], ["custom", 1])
        self.assertEqual(routing["attempts"][0]["status"], 503)

    def test_custom_failure_falls_back_to_gemini_when_cloud_on(self) -> None:
        self._configure()
        os.environ["JARVIS_CLOUD_TIERS"] = "1"
        os.environ["GEMINI_API_KEY"] = "fake-gemini-key"
        with (
            patch.object(
                llm_router,
                "_call_custom",
                side_effect=llm_router.RouterUpstreamError("HTTP 401", status=401),
            ),
            patch.object(llm_router, "internet_available", return_value=True),
            patch.object(
                llm_router,
                "_call_gemini",
                return_value=_fake_response("gemini", llm_router.GEMINI_MODEL),
            ) as gemini,
            patch.object(
                llm_router,
                "_call_openrouter",
                side_effect=AssertionError("tier2 must not run"),
            ),
        ):
            _response, routing = llm_router.route_chat(
                {"messages": [{"role": "user", "content": "hi"}]}
            )
        self.assertTrue(gemini.called)
        self.assertEqual(routing["tier"], 1)
        self.assertEqual([a["tier"] for a in routing["attempts"]], ["custom", 1])
        self.assertEqual(routing["attempts"][0]["status"], 401)

    def test_custom_cooldown_skips_retry_within_window(self) -> None:
        self._configure()
        calls = {"custom": 0}

        def flaky(*args, **kwargs):
            calls["custom"] += 1
            raise llm_router.RouterUpstreamError("HTTP 503", status=503)

        def fake_local(messages, tools, *, vision, payload, attempts):
            return self._local_fallback(attempts)

        with (
            patch.object(llm_router, "_call_custom", side_effect=flaky),
            patch.object(
                llm_router, "_route_local_two_model", side_effect=fake_local
            ),
        ):
            llm_router.route_chat({"messages": [{"role": "user", "content": "hi"}]})
            _response, routing = llm_router.route_chat(
                {"messages": [{"role": "user", "content": "hi"}]}
            )
        self.assertEqual(calls["custom"], 1)
        self.assertEqual(routing["attempts"][0]["status"], "skipped_cooldown")
        self.assertEqual(routing["provider"], "ollama")

    def test_custom_skipped_when_local_only_or_unconfigured(self) -> None:
        self._configure()
        llm_router.set_local_only(True)
        llm_router._STATE_CACHE = None
        with (
            patch.object(
                llm_router,
                "_call_custom",
                side_effect=AssertionError("local-only must skip custom API"),
            ),
            patch.object(
                llm_router,
                "_route_local_two_model",
                side_effect=lambda m, t, *, vision, payload, attempts: self._local_fallback(attempts),
            ),
        ):
            _response, routing = llm_router.route_chat(
                {"messages": [{"role": "user", "content": "hi"}]}
            )
        self.assertEqual(routing["provider"], "ollama")
        # Unconfigured custom provider falls back to local and records why.
        llm_router.set_local_only(False)
        llm_router._STATE_CACHE = None
        self._configure(url="", model="")
        with (
            patch.object(
                llm_router,
                "_call_custom",
                side_effect=AssertionError("unconfigured custom must not run"),
            ),
            patch.object(
                llm_router,
                "_route_local_two_model",
                side_effect=lambda m, t, *, vision, payload, attempts: self._local_fallback(attempts),
            ),
        ):
            _response, routing = llm_router.route_chat(
                {"messages": [{"role": "user", "content": "hi"}]}
            )
        self.assertEqual(routing["attempts"][0]["tier"], "custom")
        self.assertEqual(routing["attempts"][0]["status"], "skipped_missing_config")

    def test_http_health_and_models_include_custom_config(self) -> None:
        self._configure()
        server = llm_router.make_server(0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/health", timeout=5
            ) as response:
                health_body = response.read().decode("utf-8")
            self.assertNotIn(self.FAKE_KEY, health_body)
            health = json.loads(health_body)
            self.assertTrue(health["custom_api"]["enabled"])
            self.assertTrue(health["custom_api"]["key_present"])
            self.assertEqual(health["custom_api"]["model"], "deepseek-chat")
            self.assertIn("deepseek-chat", health["models"])
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/v1/models", timeout=5
            ) as response:
                models = json.loads(response.read().decode("utf-8"))
            self.assertIn("deepseek-chat", [m["id"] for m in models["data"]])
            with patch.object(
                llm_router,
                "_call_custom",
                return_value=_fake_response("hello", "deepseek-chat"),
            ):
                body = json.dumps(
                    {
                        "model": "jarvis-auto",
                        "messages": [{"role": "user", "content": "hi"}],
                    }
                ).encode("utf-8")
                request = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/chat/completions",
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(request, timeout=10) as response:
                    data = json.loads(response.read().decode("utf-8"))
            self.assertEqual(data["router"]["provider"], "custom")
            self.assertEqual(data["choices"][0]["message"]["content"], "hello")
        finally:
            server.shutdown()
            server.server_close()


class VoiceToggleTests(unittest.TestCase):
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

    def test_go_local_online_persists_and_requires_wake(self) -> None:
        rejected = fast_actions.handle("go local", wake_word_verified=False)
        self.assertEqual(rejected.action, "mode_rejected")
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.response, "")
        self.assertFalse(llm_router.load_state()["local_only"])

        local = fast_actions.handle("go local", wake_word_verified=True)
        self.assertEqual(local.action, "local_mode")
        self.assertTrue(local.ok)
        self.assertEqual(local.response, "Local mode.")
        self.assertTrue(json.loads(Path(self.state).read_text())["local_only"])

        online = fast_actions.handle("cloud mode", wake_word_verified=True)
        self.assertEqual(online.action, "online_mode")
        self.assertEqual(online.response, "Online mode.")
        self.assertFalse(json.loads(Path(self.state).read_text())["local_only"])

    def test_toggle_phrases_route(self) -> None:
        for phrase in ("go local", "local mode", "offline mode"):
            self.assertEqual(fast_actions.match_intent(phrase)[0], "local_mode", phrase)
        for phrase in ("go online", "online mode", "cloud mode"):
            self.assertEqual(fast_actions.match_intent(phrase)[0], "online_mode", phrase)


class HttpSmokeTests(unittest.TestCase):
    def test_health_models_and_chat_over_http(self) -> None:
        llm_router._reset_cooldowns()
        server = llm_router.make_server(0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        fake = "FAKE-SECRET-DO-NOT-PRINT-999"
        try:
            with patch.dict(os.environ, {"GEMINI_API_KEY": fake}):
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as response:
                    health_body = response.read().decode("utf-8")
                self.assertNotIn(fake, health_body)
                self.assertIn('"ok": true', health_body)

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=5) as response:
                    models = json.loads(response.read().decode("utf-8"))
                ids = [m["id"] for m in models["data"]]
                self.assertIn(llm_router.GEMINI_MODEL, ids)
                self.assertIn("qwen3.5:9b", ids)

                with (
                    patch.object(llm_router, "internet_available", return_value=True),
                    patch.dict(os.environ, {"JARVIS_CLOUD_TIERS": "1"}),
                    patch.object(llm_router, "_call_gemini", return_value=_fake_response("hello", llm_router.GEMINI_MODEL)),
                ):
                    body = json.dumps({
                        "model": "jarvis-auto",
                        "messages": [{"role": "user", "content": "hi"}],
                    }).encode("utf-8")
                    request = urllib.request.Request(
                        f"http://127.0.0.1:{port}/v1/chat/completions",
                        data=body, headers={"Content-Type": "application/json"}, method="POST",
                    )
                    with urllib.request.urlopen(request, timeout=10) as response:
                        data = json.loads(response.read().decode("utf-8"))
                self.assertEqual(data["router"]["tier"], 1)
                self.assertEqual(data["choices"][0]["message"]["content"], "hello")
        finally:
            server.shutdown()
            server.server_close()


class OptimizationTests(unittest.TestCase):
    def test_whisper_tuning_params_present(self) -> None:
        import inspect

        from openjarvis.speech.faster_whisper import FasterWhisperBackend

        source = inspect.getsource(FasterWhisperBackend.transcribe)
        self.assertIn('"vad_filter"', source)
        self.assertIn("min_silence_duration_ms", source)
        self.assertIn('"beam_size"', source)
        self.assertIn("condition_on_previous_text", source)

    def test_tts_sentence_chunking(self) -> None:
        wake_dir = Path(os.environ.get("LOCALAPPDATA", "")) / "OpenJarvis" / "wake"
        sys.path.insert(0, str(wake_dir))
        import jarvis_turn

        self.assertEqual(
            jarvis_turn._split_sentences("Local mode. Volume fifty percent! Ready?"),
            ["Local mode.", "Volume fifty percent!", "Ready?"],
        )
        calls: list[str] = []

        class _Log:
            def warning(self, *a, **k): pass

        with patch("openjarvis.cli._voice_chat.speak", lambda text, console, session: calls.append(text)):
            jarvis_turn._speak(object(), "Local mode. Volume fifty percent.", _Log())
        self.assertEqual(calls, ["Local mode.", "Volume fifty percent."])

    def test_context_guard_caches_and_invalidate(self) -> None:
        import context_guard

        first = context_guard.detect_game_mode()
        second = context_guard.detect_game_mode()
        self.assertEqual(first["in_game"], second["in_game"])
        context_guard.invalidate_caches()
        self.assertIsNone(context_guard._gpu_cache)
        metrics = context_guard._nvml_metrics()
        if metrics is not None:
            self.assertTrue(metrics["gpu_name"])
            self.assertGreater(metrics["gpu_vram_total_mb"], 0)

    def test_process_snapshot_cache(self) -> None:
        import process_manager

        process_manager._SNAPSHOT_CACHE.clear()
        calls = {"titles": 0}

        def fake_titles():
            calls["titles"] += 1
            return {}

        # Use a generous TTL so a slow process enumeration on a busy machine
        # cannot expire the cache between the two calls.
        with patch.object(process_manager, "_window_titles_by_pid", fake_titles), \
                patch.object(process_manager, "_SNAPSHOT_TTL_SECONDS", 60.0):
            process_manager._snapshot()
            process_manager._snapshot()
        self.assertEqual(calls["titles"], 1)

    def test_uia_cache(self) -> None:
        import screen_click

        screen_click._UIA_CACHE.clear()
        calls = {"n": 0}
        cand = screen_click.Candidate(x=1, y=2, w=3, h=4, name="Settings")

        def fake_uia(capture, query_hint="", match_query="", **kwargs):
            calls["n"] += 1
            return [cand]

        capture = screen_click.MonitorCapture(index=1, left=0, top=0, width=100, height=100)
        with patch.object(screen_click, "_uia_candidates", fake_uia):
            screen_click.collect_candidates([capture])
            screen_click.collect_candidates([capture])
        self.assertEqual(calls["n"], 1)

    def test_vision_images_capped_1280_in_memory(self) -> None:
        import base64
        import io

        import screen_click
        from PIL import Image

        capture = screen_click.MonitorCapture(
            index=1, left=0, top=0, width=3000, height=2000,
            image=Image.new("RGB", (3000, 2000), (10, 10, 10)),
        )
        cand = screen_click.Candidate(cid=1, monitor_index=1, x=100, y=100, w=50, h=30, name="OK")
        seen: dict = {}

        def fake_query(images, prompt, model):
            seen["n"] = len(images)
            img = Image.open(io.BytesIO(base64.b64decode(images[0])))
            seen["size"] = img.size
            return "1"

        with patch.object(screen_click, "_vision_query", fake_query):
            found, _model = screen_click.resolve_vision("OK button", [capture], [cand], {}, model="qwen2.5vl:7b")
        self.assertIs(found, cand)
        self.assertLessEqual(max(seen["size"]), 1280)

    def test_provision_env_file_writes_found_keys_only(self) -> None:
        fake = "FAKE-PROVISION-SECRET-4242"
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / ".openjarvis" / ".env"
            with patch.dict(os.environ, {"GEMINI_API_KEY": fake}):
                os.environ.pop("OPENROUTER_API_KEY", None)
                with patch.object(llm_router, "_registry_env_value", return_value=""), patch.object(
                    llm_router, "_dotenv_candidates", return_value=[]
                ):
                    result = llm_router.provision_env_file(target)
            self.assertEqual(result["written"], ["GEMINI_API_KEY"])
            self.assertTrue(target.is_file())
            self.assertEqual((target.parent / ".gitignore").read_text().strip(), ".env")
            self.assertNotIn(fake, json.dumps(result))

    def test_optimizer_vram_env_desired(self) -> None:
        import optimizer

        self.assertEqual(optimizer.DESIRED_ENV["OLLAMA_FLASH_ATTENTION"], "1")
        self.assertEqual(optimizer.DESIRED_ENV["OLLAMA_KV_CACHE_TYPE"], "q8_0")
        self.assertEqual(optimizer.DESIRED_ENV["OLLAMA_MAX_LOADED_MODELS"], "1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
