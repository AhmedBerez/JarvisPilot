"""Tests for the Jarvis Pilot Settings app and core persistence.

Run with the OpenJarvis venv Python:
  python test_settings.py
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

WORKSPACE = Path(__file__).resolve().parent
import sys
sys.path.insert(0, str(WORKSPACE))
sys.path.insert(0, str(WORKSPACE.parent))

import settings_core as core
import persona as persona_mod
import ide_integration
import spotify_integration
import discord_integration
import access_control
import wake.wake_common as wake_common


class SettingsModelTests(unittest.TestCase):
    def test_defaults(self) -> None:
        s = core.Settings()
        self.assertEqual(s.wake_model, core.DEFAULT_WAKE_MODEL)
        self.assertEqual(s.wake_phrase, core.DEFAULT_WAKE_PHRASE)
        self.assertEqual(s.assistant_name, core.DEFAULT_ASSISTANT_NAME)
        self.assertEqual(s.personality, core.DEFAULT_PERSONALITY)
        self.assertTrue(all(getattr(s, f"access_{k}") for k in (
            "shell", "files", "apps", "screen", "web", "power", "integrations"
        )))

    def test_wake_model_custom_requires_path(self) -> None:
        s = core.Settings(wake_model=core.CUSTOM_WAKE_MODEL, wake_model_path="")
        errors = core.validate_settings(s)
        self.assertTrue(any("Custom wake-word model file" in e for e in errors))
        s = core.Settings(wake_model=core.CUSTOM_WAKE_MODEL, wake_model_path="C:/models/wake.onnx")
        errors = core.validate_settings(s)
        self.assertFalse(any("Custom wake-word model file" in e for e in errors))

    def test_wake_phrase_validation(self) -> None:
        s = core.Settings(wake_model=core.CUSTOM_WAKE_MODEL, wake_model_path="C:/m.onnx", wake_phrase="")
        errors = core.validate_settings(s)
        self.assertTrue(any("Wake phrase" in e for e in errors))
        s = core.Settings(wake_model=core.CUSTOM_WAKE_MODEL, wake_model_path="C:/m.onnx", wake_phrase="Computer")
        errors = core.validate_settings(s)
        self.assertFalse(any("Wake phrase" in e for e in errors))

    def test_personality_custom_requires_instructions(self) -> None:
        s = core.Settings(personality="custom", custom_instructions="")
        errors = core.validate_settings(s)
        self.assertTrue(any("Custom only" in e for e in errors))
        s = core.Settings(personality="custom", custom_instructions="Be brief.")
        errors = core.validate_settings(s)
        self.assertFalse(any("Custom only" in e for e in errors))

    def test_custom_api_defaults_and_fields(self) -> None:
        s = core.Settings()
        self.assertFalse(s.custom_api_enabled)
        self.assertEqual(s.custom_api_base_url, "")
        self.assertEqual(s.custom_api_model, "")
        for key, expected in (
            ("custom_api_enabled", False),
            ("custom_api_base_url", ""),
            ("custom_api_model", ""),
        ):
            self.assertIn(key, core.INTEGRATION_FIELDS)
            self.assertEqual(core.INTEGRATION_DEFAULTS[key], expected)

    def test_custom_api_url_validation(self) -> None:
        for good in (
            "https://api.openai.com/v1",
            "https://openrouter.ai/api/v1",
            "https://api.example.com/v1/chat/completions",
            "http://localhost:1234/v1",
            "http://127.0.0.1:11434/v1",
            "http://[::1]:8080/v1",
        ):
            self.assertIsNone(core.custom_api_url_error(good), good)
        for bad in (
            "",
            "api.example.com/v1",
            "http://api.example.com/v1",
            "ftp://api.example.com/v1",
            "https://user:pass@api.example.com/v1",
            "https://api.example.com/v1?x=1",
            "https://api.example.com/v1#frag",
            "https://api.example.com/v1 extra",
            "https://" + "a" * 400 + ".com/v1",
        ):
            self.assertIsNotNone(core.custom_api_url_error(bad), bad)

    def test_custom_api_model_validation(self) -> None:
        for good in (
            "gpt-4o-mini",
            "deepseek-chat",
            "meta-llama/Llama-3.3-70B-Instruct",
            "qwen2.5:7b",
            "model@2026",
        ):
            self.assertIsNone(core.custom_api_model_error(good), good)
        for bad in ("", "   ", "bad model", "-leading", "model\nother", "m" * 121):
            self.assertIsNotNone(core.custom_api_model_error(bad), repr(bad))

    def test_custom_api_enable_requires_url_and_model(self) -> None:
        errors = core.validate_settings(core.Settings(custom_api_enabled=True))
        self.assertIn(
            "Enter the custom API base URL before enabling your custom API and model.",
            errors,
        )
        self.assertIn(
            "Enter the custom API model name before enabling your custom API and model.",
            errors,
        )
        valid = core.Settings(
            custom_api_enabled=True,
            custom_api_base_url="https://api.example.com/v1",
            custom_api_model="deepseek-chat",
        )
        self.assertEqual(core.validate_settings(valid), [])
        bad_url = core.Settings(
            custom_api_enabled=False,
            custom_api_base_url="http://api.example.com/v1",
        )
        self.assertTrue(
            any(
                "must use https://" in error
                for error in core.validate_settings(bad_url)
            )
        )

    def test_custom_api_key_validation(self) -> None:
        self.assertIsNone(core.custom_api_key_validation_error(""))
        self.assertIsNone(core.custom_api_key_validation_error("  sk-abc  "))
        self.assertIsNotNone(core.custom_api_key_validation_error("line1\nline2"))
        self.assertIsNotNone(core.custom_api_key_validation_error("k" * 1025))

    def test_access_switches_env_defaults(self) -> None:
        env = core.MemoryEnvStore()
        # No env vars -> all True
        s = core.load_settings(core.resolve_paths(None, None, appdata=Path(tempfile.mkdtemp())), env)
        self.assertTrue(all(getattr(s, f"access_{k}") for k in (
            "shell", "files", "apps", "screen", "web", "power", "integrations"
        )))
        # Explicit "0" -> False
        for name in (core.ENV_ACCESS_SHELL, core.ENV_ACCESS_FILES, core.ENV_ACCESS_APPS,
                     core.ENV_ACCESS_SCREEN, core.ENV_ACCESS_WEB, core.ENV_ACCESS_POWER,
                     core.ENV_ACCESS_INTEGRATIONS):
            env.set(name, "0")
        s = core.load_settings(core.resolve_paths(None, None, appdata=Path(tempfile.mkdtemp())), env)
        self.assertFalse(all(getattr(s, f"access_{k}") for k in (
            "shell", "files", "apps", "screen", "web", "power", "integrations"
        )))


class PersonaTests(unittest.TestCase):
    def test_presets(self) -> None:
        for pid in persona_mod.PERSONALITY_IDS:
            p = persona_mod.personality(pid)
            self.assertEqual(p.id, pid)
            self.assertTrue(p.prompt)

    def test_env_persona_block_empty(self) -> None:
        block = persona_mod.env_persona_block({})
        self.assertEqual(block, "")

    def test_env_persona_block_name(self) -> None:
        env = {persona_mod.ENV_ASSISTANT_NAME: "Friday"}
        block = persona_mod.env_persona_block(env)
        self.assertIn("Your name is Friday", block)
        self.assertIn("Friday", block)

    def test_env_persona_block_personality(self) -> None:
        env = {persona_mod.ENV_PERSONALITY: "friendly"}
        block = persona_mod.env_persona_block(env)
        # The prompt text contains the friendly personality description
        self.assertIn("warm, upbeat and encouraging", block.lower())

    def test_env_persona_block_custom_instructions(self) -> None:
        env = {persona_mod.ENV_CUSTOM_INSTRUCTIONS: "Call me Captain."}
        block = persona_mod.env_persona_block(env)
        self.assertIn("Captain", block)

    def test_name_validation(self) -> None:
        self.assertIsNone(persona_mod.name_error("Jarvis"))
        self.assertIsNone(persona_mod.name_error("A"))
        self.assertIsNotNone(persona_mod.name_error(""))
        self.assertIsNotNone(persona_mod.name_error("@bad"))
        self.assertIsNotNone(persona_mod.name_error("A" * 33))

    def test_instructions_validation(self) -> None:
        self.assertIsNone(persona_mod.instructions_error("Be brief."))
        self.assertIsNotNone(persona_mod.instructions_error("A" * 1001))


class AccessControlTests(unittest.TestCase):
    def test_intent_mapping(self) -> None:
        # Each capability maps to some tool names
        for cap in ("shell", "files", "apps", "screen", "web", "power", "integrations"):
            # filter_tool_names takes environ with JARVIS_ACCESS_* vars
            allowed = access_control.filter_tool_names(
                {"shell_exec" if cap == "shell" else "test_tool"},
                {access_control.CAPABILITY_ENV[cap]: "1"}
            )
            # If access is enabled, tool should pass through (returns list)
            self.assertEqual(allowed, ["shell_exec" if cap == "shell" else "test_tool"])

    def test_blocked_returns_empty(self) -> None:
        # shell_exec maps to shell capability; disabled -> filtered out
        allowed = access_control.filter_tool_names(
            {"shell_exec"}, {access_control.CAPABILITY_ENV["shell"]: "0"}
        )
        self.assertEqual(allowed, [])

    def test_intent_allowed(self) -> None:
        # intent_allowed returns (bool, reason); environ uses JARVIS_ACCESS_* var names
        ok, _ = access_control.intent_allowed("open_app", {access_control.CAPABILITY_ENV["apps"]: "1"})
        self.assertTrue(ok)
        ok, _ = access_control.intent_allowed("open_app", {access_control.CAPABILITY_ENV["apps"]: "0"})
        self.assertFalse(ok)
        ok, _ = access_control.intent_allowed("spotify_play", {access_control.CAPABILITY_ENV["integrations"]: "1"})
        self.assertTrue(ok)
        ok, _ = access_control.intent_allowed("spotify_play", {access_control.CAPABILITY_ENV["integrations"]: "0"})
        self.assertFalse(ok)
        # Unknown intent -> allowed by default
        ok, _ = access_control.intent_allowed("unknown_intent", {})
        self.assertTrue(ok)


class SpotifyIntegrationTests(unittest.TestCase):
    def test_pkce_pair(self) -> None:
        verifier, challenge = spotify_integration.create_pkce_pair()
        # PKCE verifier is 32 bytes -> 43 chars base64url, but secrets.token_urlsafe(32) gives 43 chars
        # Actually token_urlsafe(32) gives 43 chars for 32 bytes, but create_pkce_pair uses token_urlsafe(32) for both
        self.assertGreaterEqual(len(verifier), 43)
        self.assertGreaterEqual(len(challenge), 43)

    def test_auth_url_contains_pkce(self) -> None:
        url = spotify_integration.build_authorize_url("cid", "http://127.0.0.1:8888/cb", state="st", code_challenge="ch")
        self.assertIn("code_challenge=ch", url)
        self.assertIn("code_challenge_method=S256", url)
        self.assertIn("state=st", url)

    def test_redirect_uri_validation(self) -> None:
        self.assertTrue(core._valid_http_loopback_uri("http://127.0.0.1:8888/callback"))
        self.assertTrue(core._valid_http_loopback_uri("http://localhost:1234/cb"))
        self.assertFalse(core._valid_http_loopback_uri("https://127.0.0.1:8888/cb"))
        self.assertFalse(core._valid_http_loopback_uri("http://example.com/cb"))

    def test_field_errors(self) -> None:
        errors = core.spotify_field_errors("", "http://127.0.0.1:8888/callback")
        self.assertTrue(any("Client ID" in e for e in errors))
        errors = core.spotify_field_errors("abc", "http://127.0.0.1:8888/callback")
        self.assertTrue(any("32-character" in e for e in errors))
        errors = core.spotify_field_errors("0" * 32, "http://127.0.0.1:8888/callback")
        self.assertFalse(errors)


class IDEIntegrationTests(unittest.TestCase):
    def test_normalize_ide_name(self) -> None:
        self.assertEqual(ide_integration.normalize_ide_name("vs code"), "vscode")
        self.assertEqual(ide_integration.normalize_ide_name("visual studio code"), "vscode")
        self.assertEqual(ide_integration.normalize_ide_name("intellij idea"), "intellij")
        self.assertEqual(ide_integration.normalize_ide_name("unknown"), "")

    def test_detect_installed_returns_dict(self) -> None:
        installed = ide_integration.detect_installed()
        self.assertIsInstance(installed, dict)
        for k in installed:
            self.assertIn(k, ide_integration.IDE_LABEL_BY_ID)

    def test_detect_installed_finds_program_files_ides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pf = base / "Program Files"
            local = base / "Local"
            idea = pf / "JetBrains" / "IntelliJ IDEA 2026.1" / "bin" / "idea64.exe"
            idea.parent.mkdir(parents=True)
            idea.write_text("", encoding="utf-8")
            npp = pf / "Notepad++" / "notepad++.exe"
            npp.parent.mkdir(parents=True)
            npp.write_text("", encoding="utf-8")
            local.mkdir()
            env = {
                "ProgramFiles": str(pf),
                "ProgramFiles(x86)": str(base / "Program Files (x86)"),
                "LOCALAPPDATA": str(local),
                "PATH": str(base / "empty-bin"),
            }
            installed = ide_integration.detect_installed(env)
            self.assertIn("intellij", installed)
            self.assertEqual(Path(installed["intellij"]), idea)
            self.assertIn("notepadpp", installed)
            self.assertEqual(Path(installed["notepadpp"]), npp)

    def test_describe_installed(self) -> None:
        text = ide_integration.describe_installed({"vscode": "C:/Code.exe"})
        self.assertIn("Visual Studio Code", text)
        self.assertEqual(ide_integration.describe_installed({}), "No supported IDEs detected in the usual install folders.")

    def test_find_project_matching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "MyProject").mkdir()
            (base / "Other").mkdir()
            found = ide_integration.find_project("myproject", base)
            self.assertIsNotNone(found)
            self.assertEqual(found.name, "MyProject")


class DiscordRpcSettingsTests(unittest.TestCase):
    def test_extended_defaults(self) -> None:
        s = core.Settings()
        self.assertFalse(s.discord_rpc_enabled)
        self.assertEqual(s.discord_client_id, "")
        self.assertFalse(s.discord_bot_enabled)
        self.assertEqual(s.discord_default_guild, "")
        for key, expected in (
            ("discord_enabled", True),
            ("discord_rpc_enabled", False),
            ("discord_client_id", ""),
            ("discord_bot_enabled", False),
            ("discord_default_guild", ""),
        ):
            self.assertIn(key, core.INTEGRATION_FIELDS)
            self.assertEqual(core.INTEGRATION_DEFAULTS[key], expected)

    def test_client_id_validation(self) -> None:
        for bad in (
            "12345",
            "12345678901234",
            "1" * 26,
            "12345678901234a",
            "1234 5678 9012 3456",
        ):
            errors = core.validate_settings(core.Settings(discord_client_id=bad))
            self.assertTrue(
                any(
                    "Discord Client ID should be the numeric Application ID" in e
                    for e in errors
                ),
                bad,
            )
        for good in ("123456789012345678", "1" * 15, "9" * 25):
            errors = core.validate_settings(core.Settings(discord_client_id=good))
            self.assertFalse(any("Discord Client ID" in e for e in errors), good)

    def test_rpc_requires_client_id(self) -> None:
        errors = core.validate_settings(core.Settings(discord_rpc_enabled=True))
        self.assertIn(
            "Enter a Discord Client ID before enabling full Discord RPC control.",
            errors,
        )
        errors = core.validate_settings(
            core.Settings(
                discord_rpc_enabled=True, discord_client_id="123456789012345678"
            )
        )
        self.assertNotIn(
            "Enter a Discord Client ID before enabling full Discord RPC control.",
            errors,
        )
        # Hotkey-only mode (the default) does not need a Client ID.
        errors = core.validate_settings(core.Settings(discord_rpc_enabled=False))
        self.assertFalse(any("Discord Client ID" in e for e in errors))

    def test_default_guild_validation(self) -> None:
        errors = core.validate_settings(
            core.Settings(discord_default_guild="A" * 100)
        )
        self.assertFalse(any("Default Discord server" in e for e in errors))
        for bad in ("A" * 101, "Alpha\nBeta", "Alpha\tBeta"):
            errors = core.validate_settings(core.Settings(discord_default_guild=bad))
            self.assertTrue(
                any(
                    "Default Discord server must be 100 characters or fewer." in e
                    for e in errors
                ),
                repr(bad),
            )


class PersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "install"
        self.config = Path(self.tmp.name) / "config"
        self.config.mkdir(parents=True)
        self.paths = core.resolve_paths(self.root, self.config, appdata=Path(self.tmp.name) / "appdata")
        self.env = core.MemoryEnvStore()
        self.shortcuts = core.MemoryShortcutOps()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_save_and_load_roundtrip(self) -> None:
        desired = core.Settings(
            wake_threshold=0.4,
            mic_gain=2.5,
            light_model="qwen3.5:2b",
            big_model="qwen3.5:14b",
            voice_id="af_heart",
            voice_speed=1.1,
            cloud_tiers=True,
            local_only=True,
            worker_idle_minutes=10,
            wake_model="alexa",
            assistant_name="Friday",
            personality="friendly",
            custom_instructions="Be brief.",
            access_web=False,
            access_power=False,
            spotify_enabled=True,
            spotify_client_id="0" * 32,
            discord_enabled=False,
            discord_mute_hotkey="ctrl+alt+m",
            discord_deafen_hotkey="alt+shift+d",
            default_ide="vscode",
        )
        result = core.save_settings(core.Settings(), desired, self.paths, env=self.env, shortcuts=self.shortcuts)
        self.assertTrue(result.env_changes)
        self.assertTrue(result.integrations_changed)
        reloaded = core.load_settings(self.paths, self.env)
        self.assertEqual(reloaded.wake_threshold, 0.4)
        self.assertEqual(reloaded.big_model, "qwen3.5:14b")
        self.assertEqual(reloaded.voice_id, "af_heart")
        self.assertEqual(reloaded.voice_speed, 1.1)
        self.assertTrue(reloaded.cloud_tiers)
        self.assertTrue(reloaded.local_only)
        self.assertEqual(reloaded.worker_idle_minutes, 10)
        self.assertEqual(reloaded.wake_model, "alexa")
        self.assertEqual(reloaded.wake_phrase, "Alexa")
        self.assertEqual(reloaded.assistant_name, "Friday")
        self.assertEqual(reloaded.personality, "friendly")
        self.assertEqual(reloaded.custom_instructions, "Be brief.")
        self.assertFalse(reloaded.access_web)
        self.assertFalse(reloaded.access_power)
        self.assertTrue(reloaded.spotify_enabled)
        self.assertEqual(reloaded.spotify_client_id, "0" * 32)
        self.assertFalse(reloaded.discord_enabled)
        self.assertEqual(reloaded.discord_mute_hotkey, "ctrl+alt+m")
        self.assertEqual(reloaded.discord_deafen_hotkey, "alt+shift+d")
        self.assertEqual(result.env_changes[core.ENV_DISCORD_MUTE_HOTKEY], "ctrl+alt+m")
        self.assertEqual(result.env_changes[core.ENV_DISCORD_DEAFEN_HOTKEY], "alt+shift+d")
        self.assertEqual(reloaded.default_ide, "vscode")

    def test_discord_hotkey_default_removes_override(self) -> None:
        self.env.set(core.ENV_DISCORD_MUTE_HOTKEY, "ctrl+alt+m")
        current = core.load_settings(self.paths, self.env)
        self.assertEqual(current.discord_mute_hotkey, "ctrl+alt+m")
        result = core.save_settings(
            current, core.Settings(), self.paths, env=self.env, shortcuts=self.shortcuts
        )
        self.assertIn(core.ENV_DISCORD_MUTE_HOTKEY, result.env_changes)
        self.assertIsNone(result.env_changes[core.ENV_DISCORD_MUTE_HOTKEY])
        self.assertEqual(
            core.load_settings(self.paths, self.env).discord_mute_hotkey,
            core.DEFAULT_DISCORD_MUTE_HOTKEY,
        )

    def test_integrations_json_backup(self) -> None:
        # Write initial integrations
        initial = {k: v for k, v in core.INTEGRATION_DEFAULTS.items()}
        core.write_integrations(self.paths, initial)
        # Modify and save again
        result = core.save_settings(
            core.load_settings(self.paths, self.env),
            core.Settings(spotify_enabled=True, spotify_client_id="0" * 32, default_ide="vscode"),
            self.paths, env=self.env, shortcuts=self.shortcuts
        )
        self.assertIsNotNone(result.integrations_backup)
        self.assertTrue(result.integrations_backup.exists())

    def test_spotify_tokens_persist(self) -> None:
        tokens = {"access_token": "at", "refresh_token": "rt", "expires_at": 9999999999}
        core.write_spotify_tokens(self.paths, tokens)
        loaded = core.read_spotify_tokens(self.paths)
        self.assertEqual(loaded["access_token"], "at")
        self.assertEqual(loaded["refresh_token"], "rt")
        core.clear_spotify_tokens(self.paths)
        self.assertIsNone(core.read_spotify_tokens(self.paths))

    def test_router_state_preserves_force_big(self) -> None:
        core.write_router_state(self.paths.router_state_file, local_only=False, force_big=True)
        core.write_router_state(self.paths.router_state_file, local_only=True, force_big=True)
        state = core.read_router_state(self.paths.router_state_file)
        self.assertTrue(state["local_only"])
        self.assertTrue(state["force_big"])

    def test_env_removes_override_on_default(self) -> None:
        desired = core.Settings(wake_threshold=core.DEFAULT_WAKE_THRESHOLD)
        result = core.save_settings(core.Settings(wake_threshold=0.5), desired, self.paths, env=self.env, shortcuts=self.shortcuts)
        self.assertIn(core.ENV_WAKE_THRESHOLD, result.env_changes)
        self.assertIsNone(result.env_changes[core.ENV_WAKE_THRESHOLD])

    def test_discord_extended_roundtrip(self) -> None:
        desired = core.Settings(
            discord_rpc_enabled=True,
            discord_client_id="123456789012345678",
            discord_bot_enabled=True,
            discord_default_guild="Alpha",
        )
        result = core.save_settings(
            core.Settings(), desired, self.paths, env=self.env, shortcuts=self.shortcuts
        )
        self.assertTrue(result.integrations_changed)
        self.assertFalse(result.env_changes)
        raw = json.loads(self.paths.integrations_file.read_text(encoding="utf-8"))
        self.assertEqual(raw["discord_client_id"], "123456789012345678")
        self.assertIs(raw["discord_rpc_enabled"], True)
        self.assertIs(raw["discord_bot_enabled"], True)
        self.assertEqual(raw["discord_default_guild"], "Alpha")
        self.assertFalse(any("token" in key for key in raw))
        reloaded = core.load_settings(self.paths, self.env)
        self.assertTrue(reloaded.discord_rpc_enabled)
        self.assertEqual(reloaded.discord_client_id, "123456789012345678")
        self.assertTrue(reloaded.discord_bot_enabled)
        self.assertEqual(reloaded.discord_default_guild, "Alpha")

    def test_integrations_legacy_payload_defaults(self) -> None:
        self.paths.integrations_file.write_text(
            json.dumps({"discord_enabled": False}), encoding="utf-8"
        )
        data = core.read_integrations(self.paths)
        self.assertFalse(data["discord_enabled"])
        self.assertFalse(data["discord_rpc_enabled"])
        self.assertEqual(data["discord_client_id"], "")
        self.assertFalse(data["discord_bot_enabled"])
        self.assertEqual(data["discord_default_guild"], "")
        self.assertEqual(set(data), set(core.INTEGRATION_FIELDS))

    def test_integrations_flag_coercion(self) -> None:
        self.paths.integrations_file.write_text(
            json.dumps(
                {
                    "discord_rpc_enabled": "1",
                    "discord_bot_enabled": "yes",
                    "discord_client_id": 123456789012345678,
                    "discord_default_guild": "  Alpha  ",
                }
            ),
            encoding="utf-8",
        )
        data = core.read_integrations(self.paths)
        self.assertTrue(data["discord_rpc_enabled"])
        self.assertTrue(data["discord_bot_enabled"])
        self.assertEqual(data["discord_client_id"], "123456789012345678")
        self.assertEqual(data["discord_default_guild"], "Alpha")

    def test_discord_tokens_persist(self) -> None:
        tokens = {
            "access_token": "at",
            "refresh_token": "rt",
            "expires_at": 9999999999,
            "token_type": "Bearer",
        }
        self.assertFalse(core.discord_connected(self.paths))
        self.assertIsNone(core.read_discord_tokens(self.paths))
        core.write_discord_tokens(self.paths, tokens)
        self.assertEqual(core.read_discord_tokens(self.paths), tokens)
        self.assertTrue(core.discord_connected(self.paths))
        self.assertTrue(self.paths.discord_token_file.is_file())
        core.clear_discord_tokens(self.paths)
        self.assertIsNone(core.read_discord_tokens(self.paths))
        self.assertFalse(core.discord_connected(self.paths))
        core.clear_discord_tokens(self.paths)  # Idempotent.

    def test_discord_connected_accepts_either_token(self) -> None:
        core.write_discord_tokens(self.paths, {"access_token": "only-access"})
        self.assertTrue(core.discord_connected(self.paths))
        core.write_discord_tokens(self.paths, {"refresh_token": "only-refresh"})
        self.assertTrue(core.discord_connected(self.paths))
        core.write_discord_tokens(
            self.paths, {"access_token": "  ", "refresh_token": ""}
        )
        self.assertFalse(core.discord_connected(self.paths))

    def test_store_discord_connection_and_disconnect(self) -> None:
        payload = {
            "access_token": "ACCESS-TOKEN-VALUE",
            "refresh_token": "REFRESH-TOKEN-VALUE",
            "expires_at": 123,
        }
        core.write_integrations(
            self.paths, {"discord_enabled": True, "discord_rpc_enabled": False}
        )
        backup = core.store_discord_connection(
            self.paths,
            client_id=" 123456789012345678 ",
            token_payload=payload,
            timestamp="20260101-120000",
        )
        self.assertIsNotNone(backup)
        self.assertTrue(backup.exists())
        self.assertEqual(backup.name, "integrations.json.bak-20260101-120000")
        data = core.read_integrations(self.paths)
        self.assertTrue(data["discord_rpc_enabled"])
        self.assertEqual(data["discord_client_id"], "123456789012345678")
        self.assertEqual(core.read_discord_tokens(self.paths), payload)
        self.assertTrue(core.discord_connected(self.paths))
        serialized = json.dumps(data)
        self.assertNotIn("ACCESS-TOKEN-VALUE", serialized)
        self.assertNotIn("REFRESH-TOKEN-VALUE", serialized)

        second = core.store_discord_connection(
            self.paths,
            client_id="223456789012345678",
            token_payload={"access_token": "at2"},
            timestamp="20260101-120000",
        )
        # Reusing the timestamp still gets a unique backup name.
        self.assertIsNotNone(second)
        self.assertNotEqual(second, backup)
        self.assertEqual(second.name, "integrations.json.bak-20260101-120000-1")
        core.disconnect_discord(self.paths)
        self.assertFalse(core.discord_connected(self.paths))
        self.assertIsNone(core.read_discord_tokens(self.paths))
        # Only tokens are cleared; the non-secret settings stay.
        self.assertEqual(
            core.read_integrations(self.paths)["discord_client_id"],
            "223456789012345678",
        )

    def test_discord_bot_token_helpers(self) -> None:
        token = "A" * 40
        self.assertFalse(core.discord_bot_token_present(self.paths))
        with self.assertRaises(ValueError) as ctx:
            core.write_discord_bot_token(self.paths, "   ")
        self.assertEqual(str(ctx.exception), "Enter a Discord bot token first.")
        self.assertFalse(self.paths.discord_bot_token_file.exists())
        core.write_discord_bot_token(self.paths, f"  {token}  ")
        stored = json.loads(
            self.paths.discord_bot_token_file.read_text(encoding="utf-8")
        )
        self.assertEqual(stored, {"token": token})
        self.assertTrue(core.discord_bot_token_present(self.paths))
        core.clear_discord_bot_token(self.paths)
        self.assertFalse(self.paths.discord_bot_token_file.exists())
        self.assertFalse(core.discord_bot_token_present(self.paths))
        core.clear_discord_bot_token(self.paths)  # Idempotent.
        # A malformed token on disk does not count as stored.
        self.paths.discord_bot_token_file.write_text(
            json.dumps({"token": "short"}), encoding="utf-8"
        )
        self.assertFalse(core.discord_bot_token_present(self.paths))

    def test_bot_token_validation_error(self) -> None:
        token = "B" * 30
        self.assertEqual(
            core.bot_token_validation_error("", self.paths, required=True),
            "Enter a Discord bot token before enabling Discord bot actions.",
        )
        self.assertIsNone(
            core.bot_token_validation_error("", self.paths, required=False)
        )
        self.assertIsNone(
            core.bot_token_validation_error(None, self.paths, required=False)
        )
        core.write_discord_bot_token(self.paths, token)
        self.assertIsNone(
            core.bot_token_validation_error("", self.paths, required=True)
        )
        self.assertIsNone(
            core.bot_token_validation_error(token, self.paths, required=True)
        )
        self.assertEqual(
            core.bot_token_validation_error("short", self.paths, required=True),
            "That doesn't look like a Discord bot token (it is too short).",
        )
        self.assertEqual(
            core.bot_token_validation_error(
                "bad token with spaces", self.paths, required=True
            ),
            "Discord bot tokens cannot contain spaces or line breaks.",
        )
        self.assertEqual(
            core.bot_token_validation_error("C" * 201, self.paths, required=True),
            "That Discord bot token is too long.",
        )


    def test_custom_api_roundtrip(self) -> None:
        desired = core.Settings(
            custom_api_enabled=True,
            custom_api_base_url="https://api.example.com/v1",
            custom_api_model="deepseek-chat",
        )
        result = core.save_settings(
            core.Settings(), desired, self.paths, env=self.env, shortcuts=self.shortcuts
        )
        self.assertTrue(result.integrations_changed)
        self.assertFalse(result.env_changes)
        raw = json.loads(self.paths.integrations_file.read_text(encoding="utf-8"))
        self.assertIs(raw["custom_api_enabled"], True)
        self.assertEqual(raw["custom_api_base_url"], "https://api.example.com/v1")
        self.assertEqual(raw["custom_api_model"], "deepseek-chat")
        self.assertNotIn("api_key", raw)
        reloaded = core.load_settings(self.paths, self.env)
        self.assertTrue(reloaded.custom_api_enabled)
        self.assertEqual(reloaded.custom_api_base_url, "https://api.example.com/v1")
        self.assertEqual(reloaded.custom_api_model, "deepseek-chat")

    def test_custom_api_key_helpers(self) -> None:
        key = "tk-test-custom-0123456789"
        self.assertEqual(core.read_custom_api_key(self.paths), "")
        self.assertFalse(core.custom_api_key_present(self.paths, self.env))
        with self.assertRaises(ValueError):
            core.write_custom_api_key(self.paths, "   ")
        with self.assertRaises(ValueError):
            core.write_custom_api_key(self.paths, "line1\nline2")
        self.assertFalse(self.paths.custom_api_key_file.exists())
        core.write_custom_api_key(self.paths, f"  {key}  ")
        stored = json.loads(
            self.paths.custom_api_key_file.read_text(encoding="utf-8")
        )
        self.assertEqual(stored, {"api_key": key})
        self.assertEqual(core.read_custom_api_key(self.paths), key)
        self.assertTrue(core.custom_api_key_present(self.paths, self.env))
        presence = core.key_presence(self.paths, self.env)
        self.assertTrue(presence["custom"])
        for value in presence.values():
            self.assertIsInstance(value, bool)
        self.assertEqual(presence, {"gemini": False, "openrouter": False, "custom": True})
        core.clear_custom_api_key(self.paths)
        self.assertFalse(self.paths.custom_api_key_file.exists())
        self.assertFalse(core.custom_api_key_present(self.paths, self.env))
        self.assertFalse(core.key_presence(self.paths, self.env)["custom"])
        core.clear_custom_api_key(self.paths)  # Idempotent.

    def test_custom_api_key_env_and_dotenv_presence(self) -> None:
        env = core.MemoryEnvStore()
        env.set(core.ENV_CUSTOM_API_KEY, "tk-env-key")
        self.assertTrue(core.custom_api_key_present(self.paths, env))
        self.assertTrue(core.key_presence(self.paths, env)["custom"])
        env.delete(core.ENV_CUSTOM_API_KEY)
        self.assertFalse(core.custom_api_key_present(self.paths, env))
        env_file = self.config / "custom.env"
        env_file.write_text(
            "JARVIS_CUSTOM_API_KEY=tk-dotenv-key\n", encoding="utf-8"
        )
        self.assertTrue(
            core.custom_api_key_present(
                self.paths, env, extra_dotenv=(env_file,)
            )
        )
        self.assertTrue(
            core.key_presence(self.paths, env, extra_dotenv=(env_file,))["custom"]
        )
        flags = core.parse_dotenv_presence(env_file.read_text(encoding="utf-8"))
        self.assertTrue(flags["JARVIS_CUSTOM_API_KEY"])
        self.assertFalse(
            core.parse_dotenv_presence("JARVIS_CUSTOM_API_KEY=\n")[
                "JARVIS_CUSTOM_API_KEY"
            ]
        )


class WakeSelectionTests(unittest.TestCase):
    def test_preset_selection(self) -> None:
        sel = wake_common.wake_selection({"JARVIS_WAKE_MODEL": "alexa"})
        self.assertEqual(sel["model"], "alexa")
        self.assertEqual(sel["phrase"], "Alexa")
        self.assertEqual(sel["mode"], "preset")

    def test_custom_selection(self) -> None:
        sel = wake_common.wake_selection({
            "JARVIS_WAKE_MODEL": "custom",
            "JARVIS_WAKE_MODEL_PATH": "C:/models/wake.onnx",
            "JARVIS_WAKE_PHRASE": "Computer"
        })
        self.assertEqual(sel["mode"], "custom")
        self.assertEqual(sel["model"], "custom")
        self.assertEqual(sel["phrase"], "Computer")

    def test_custom_falls_back_without_path(self) -> None:
        sel = wake_common.wake_selection({
            "JARVIS_WAKE_MODEL": "custom",
            "JARVIS_WAKE_PHRASE": "Computer"
        })
        self.assertEqual(sel["model"], core.DEFAULT_WAKE_MODEL)
        self.assertEqual(sel["phrase"], core.DEFAULT_WAKE_PHRASE)


class DiscordIntegrationTests(unittest.TestCase):
    def test_dry_run(self) -> None:
        result = discord_integration.send_control("mute", dry_run=True)
        self.assertTrue(result["ok"])
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["action"], "mute")

    def test_hotkey_defaults(self) -> None:
        mute = discord_integration.hotkey_for_action("mute")
        deafen = discord_integration.hotkey_for_action("deafen")
        self.assertEqual(mute, "ctrl+shift+m")
        self.assertEqual(deafen, "ctrl+shift+d")

    def test_config_reads_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "integrations.json"
            config.write_text(json.dumps({"discord_enabled": False}))
            loaded = discord_integration.load_discord_config(tmp)
            self.assertFalse(loaded["enabled"])

    def test_hotkey_normalization_and_validation(self) -> None:
        self.assertEqual(core.normalize_hotkey("Ctrl + Shift + M"), "ctrl+shift+m")
        self.assertEqual(core.normalize_hotkey("control+alt+m"), "ctrl+alt+m")
        self.assertEqual(core.normalize_hotkey("shift+win+d"), "shift+win+d")
        self.assertEqual(core.normalize_hotkey("m"), "")
        self.assertEqual(core.normalize_hotkey("ctrl+shift"), "")
        self.assertEqual(core.normalize_hotkey("ctrl+shift+f1"), "")
        self.assertIsNone(core.hotkey_error("Mute hotkey", "Ctrl+Shift+M"))
        self.assertIsNotNone(core.hotkey_error("Mute hotkey", "banana"))
        errors = core.validate_settings(core.Settings(discord_mute_hotkey="nope"))
        self.assertTrue(any("Discord mute hotkey" in e for e in errors))

    def test_hotkey_env_override_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = core.resolve_paths(
                Path(tmp) / "install", Path(tmp) / "config", appdata=Path(tmp) / "appdata"
            )
            env = core.MemoryEnvStore({core.ENV_DISCORD_MUTE_HOTKEY: "Ctrl+Alt+M"})
            settings = core.load_settings(paths, env)
            self.assertEqual(settings.discord_mute_hotkey, "ctrl+alt+m")
            self.assertEqual(settings.discord_deafen_hotkey, core.DEFAULT_DISCORD_DEAFEN_HOTKEY)


class SettingsAppSmokeTests(unittest.TestCase):
    def test_load_form_collect_roundtrip(self) -> None:
        import settings_app as sa
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "install"
            config = Path(tmp) / "config"
            config.mkdir(parents=True)
            paths = core.resolve_paths(root, config, appdata=Path(tmp) / "appdata")
            env = core.MemoryEnvStore()
            shortcuts = core.MemoryShortcutOps()
            app = sa.SettingsApp(paths, env=env, shortcuts=shortcuts)
            try:
                app.update_idletasks()
                app.update()
                for key, _label in sa.NAV_ITEMS:
                    app.show_page(key)
                    app.update_idletasks()
                    app.update()
                # Change something
                friendly = next(p.label for p in core.persona_mod.PERSONALITIES if p.id == "friendly")
                app.var_personality.set(friendly)
                app.var_assistant_name.set("Friday")
                app.var_wake_model.set(core.wake_label("alexa"))
                app.var_discord_mute_hotkey.set("Ctrl + Alt + M")
                app.update_idletasks()
                self.assertTrue(app._dirty)
                self.assertTrue(app._save())
                self.assertFalse(app._dirty)
                reloaded = core.load_settings(paths, env)
                self.assertEqual(reloaded.assistant_name, "Friday")
                self.assertEqual(reloaded.personality, "friendly")
                self.assertEqual(reloaded.wake_model, "alexa")
                self.assertEqual(reloaded.wake_phrase, "Alexa")
                self.assertEqual(reloaded.discord_mute_hotkey, "ctrl+alt+m")
            finally:
                try:
                    app.destroy()
                except Exception:
                    pass

    def test_discord_extended_form_save_and_clear(self) -> None:
        import settings_app as sa
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "install"
            config = Path(tmp) / "config"
            config.mkdir(parents=True)
            paths = core.resolve_paths(root, config, appdata=Path(tmp) / "appdata")
            env = core.MemoryEnvStore()
            shortcuts = core.MemoryShortcutOps()
            app = sa.SettingsApp(paths, env=env, shortcuts=shortcuts)
            try:
                app.update_idletasks()
                app.update()
                app.var_discord_rpc_enabled.set(True)
                app.var_discord_client_id.set("123456789012345678")
                app.var_discord_bot_enabled.set(True)
                app.var_discord_default_guild.set("Alpha")
                fake_token = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
                app.var_discord_bot_token.set(fake_token)
                app.update_idletasks()
                self.assertTrue(app._dirty)
                with patch.object(sa.messagebox, "showerror") as showerror:
                    self.assertTrue(app._save())
                showerror.assert_not_called()
                self.assertEqual(app.var_discord_bot_token.get(), "")
                stored = json.loads(
                    paths.discord_bot_token_file.read_text(encoding="utf-8")
                )
                self.assertEqual(stored["token"], fake_token)
                self.assertTrue(core.discord_bot_token_present(paths))
                self.assertNotIn(
                    fake_token, paths.integrations_file.read_text(encoding="utf-8")
                )
                reloaded = core.load_settings(paths, env)
                self.assertTrue(reloaded.discord_rpc_enabled)
                self.assertEqual(reloaded.discord_client_id, "123456789012345678")
                self.assertTrue(reloaded.discord_bot_enabled)
                self.assertEqual(reloaded.discord_default_guild, "Alpha")
                self.assertEqual(app.current, reloaded)
                self.assertFalse(app._dirty)

                # Clearing the token turns bot actions off everywhere.
                app._on_discord_clear_bot_token()
                self.assertFalse(paths.discord_bot_token_file.exists())
                self.assertFalse(app.var_discord_bot_enabled.get())
                self.assertFalse(app.current.discord_bot_enabled)
                self.assertIs(
                    core.read_integrations(paths)["discord_bot_enabled"], False
                )
                self.assertFalse(core.load_settings(paths, env).discord_bot_enabled)
            finally:
                try:
                    app.destroy()
                except Exception:
                    pass

    def test_discord_form_validation_errors(self) -> None:
        import settings_app as sa
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "install"
            config = Path(tmp) / "config"
            config.mkdir(parents=True)
            paths = core.resolve_paths(root, config, appdata=Path(tmp) / "appdata")
            env = core.MemoryEnvStore()
            shortcuts = core.MemoryShortcutOps()
            app = sa.SettingsApp(paths, env=env, shortcuts=shortcuts)
            try:
                app.update_idletasks()
                app.update()
                # Full RPC control needs a numeric Client ID.
                app.var_discord_rpc_enabled.set(True)
                app.update_idletasks()
                with patch.object(sa.messagebox, "showerror") as showerror:
                    self.assertFalse(app._save())
                showerror.assert_called_once()
                message = showerror.call_args.args[1]
                self.assertIn(
                    "Enter a Discord Client ID before enabling full Discord RPC control.",
                    message,
                )
                self.assertFalse(paths.integrations_file.exists())
                self.assertTrue(app._dirty)

                # Bot actions need a stored or typed bot token.
                app.var_discord_rpc_enabled.set(False)
                app.var_discord_bot_enabled.set(True)
                app.update_idletasks()
                with patch.object(sa.messagebox, "showerror") as showerror:
                    self.assertFalse(app._save())
                message = showerror.call_args.args[1]
                self.assertIn(
                    "Enter a Discord bot token before enabling Discord bot actions.",
                    message,
                )
                self.assertFalse(paths.integrations_file.exists())
                self.assertTrue(app._dirty)
            finally:
                try:
                    app.destroy()
                except Exception:
                    pass


    def test_custom_api_form_save_and_clear(self) -> None:
        import settings_app as sa
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "install"
            config = Path(tmp) / "config"
            config.mkdir(parents=True)
            paths = core.resolve_paths(root, config, appdata=Path(tmp) / "appdata")
            env = core.MemoryEnvStore()
            shortcuts = core.MemoryShortcutOps()
            app = sa.SettingsApp(paths, env=env, shortcuts=shortcuts)
            try:
                app.update_idletasks()
                app.update()
                fake_key = "tk-form-test-0123456789"
                app.var_custom_api_enabled.set(True)
                app.var_custom_api_base_url.set("https://api.example.com/v1")
                app.var_custom_api_model.set("deepseek-chat")
                app.var_custom_api_key.set(fake_key)
                app.update_idletasks()
                self.assertTrue(app._dirty)
                with patch.object(sa.messagebox, "showerror") as showerror:
                    self.assertTrue(app._save())
                showerror.assert_not_called()
                self.assertEqual(app.var_custom_api_key.get(), "")
                self.assertFalse(app._dirty)
                self.assertEqual(core.read_custom_api_key(paths), fake_key)
                raw_integrations = paths.integrations_file.read_text(encoding="utf-8")
                self.assertNotIn(fake_key, raw_integrations)
                self.assertNotIn("api_key", raw_integrations)
                reloaded = core.load_settings(paths, env)
                self.assertTrue(reloaded.custom_api_enabled)
                self.assertEqual(
                    reloaded.custom_api_base_url, "https://api.example.com/v1"
                )
                self.assertEqual(reloaded.custom_api_model, "deepseek-chat")
                self.assertFalse(reloaded.cloud_tiers)
                self.assertEqual(app.current, reloaded)
                self.assertTrue(app._custom_api_key_saved)
                self.assertIn(
                    "saved privately",
                    app._custom_key_label.cget("text").lower(),
                )

                # Saving only a new API key keeps the form clean too.
                app.var_custom_api_key.set("tk-replacement-key-987654321")
                app.update_idletasks()
                self.assertTrue(app._dirty)
                self.assertTrue(app._save())
                self.assertEqual(
                    core.read_custom_api_key(paths), "tk-replacement-key-987654321"
                )
                self.assertFalse(app._dirty)

                app._on_custom_clear_api_key()
                self.assertFalse(paths.custom_api_key_file.exists())
                self.assertFalse(app._custom_api_key_saved)
                self.assertFalse(core.custom_api_key_present(paths, env))
                self.assertFalse(app._dirty)

                # Missing base URL blocks enabling the custom API.
                app.var_custom_api_base_url.set("")
                app.update_idletasks()
                with patch.object(sa.messagebox, "showerror") as showerror:
                    self.assertFalse(app._save())
                self.assertIn(
                    "Enter the custom API base URL before enabling your custom API and model.",
                    showerror.call_args.args[1],
                )
                self.assertTrue(app._dirty)
            finally:
                try:
                    app.destroy()
                except Exception:
                    pass


if __name__ == "__main__":
    unittest.main(verbosity=2)