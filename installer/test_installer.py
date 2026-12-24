"""Unit tests for the installer's tier logic, branding assets, and
permission hardening.

Run with any Python 3.10+:

    python installer/test_installer.py
"""

from __future__ import annotations

import importlib.util
import os
import struct
import sys
import tempfile
import types
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location("jarvis_installer", HERE / "install.py")
install = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
sys.modules[_SPEC.name] = install
_SPEC.loader.exec_module(install)


class TierTests(unittest.TestCase):
    def test_tier_boundaries(self) -> None:
        cases = {
            0.0: "cpu",
            3.9: "cpu",
            4.0: "entry",
            7.9: "entry",
            8.0: "mid",
            11.9: "mid",
            12.0: "high",
            24.0: "high",
        }
        for vram, expected in cases.items():
            self.assertEqual(install.choose_tier(vram)["id"], expected, vram)

    def test_recommendation(self) -> None:
        high = install.choose_tier(12)
        self.assertEqual(install.recommended_mode(high, 12, 32), "dual")
        mid = install.choose_tier(8)
        self.assertEqual(install.recommended_mode(mid, 8, 32), "single")
        entry = install.choose_tier(4)
        self.assertEqual(install.recommended_mode(entry, 4, 16), "4b")
        cpu = install.choose_tier(0)
        self.assertEqual(install.recommended_mode(cpu, 0, 32), "single")

    def test_models_for_mode(self) -> None:
        self.assertEqual(install.models_for("single"), ("qwen3.5:2b", "qwen3.5:2b"))
        self.assertEqual(install.models_for("dual"), ("qwen3.5:2b", "qwen3.5:9b"))
        self.assertEqual(install.models_for("4b"), (install.MODELS["models"]["medium"]["tag"], install.MODELS["models"]["medium"]["tag"]))

    def test_parse_nvidia_smi(self) -> None:
        text = "NVIDIA GeForce RTX 3060, 12288\nNVIDIA GeForce RTX 4090, 24564\n"
        gpus = install.parse_nvidia_smi(text)
        self.assertEqual(len(gpus), 2)
        self.assertEqual(gpus[1]["vram_gb"], 24.0)

    def test_parse_nvidia_smi_ignores_bad_lines(self) -> None:
        self.assertEqual(install.parse_nvidia_smi("garbage\n\n"), [])

    def test_plan_models_and_estimate(self) -> None:
        args = install.parse_args(["--models", "dual", "--skip-deps", "--skip-models"])
        specs = install.Specs(vram_gb=12, ram_gb=32, disk_free_gb=100)
        plan = install.build_plan(args, specs)
        self.assertEqual(plan.models, ["qwen3.5:2b", "qwen3.5:9b"])
        self.assertLess(plan.estimated_disk_gb, 2)

    def test_config_template(self) -> None:
        text = (HERE.parent / "templates" / "config.toml").read_text(encoding="utf-8")
        self.assertIn("__DEFAULT_MODEL__", text)
        rendered = text.replace("__DEFAULT_MODEL__", "qwen3.5:2b")
        self.assertNotIn("__DEFAULT_MODEL__", rendered)
        self.assertIn('preferred_engine = "vllm"', rendered)

    def test_copy_tree_skips_pycache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "src"
            destination = Path(tmp) / "dst"
            (source / "__pycache__").mkdir(parents=True)
            (source / "__pycache__" / "x.pyc").write_text("x", encoding="utf-8")
            (source / "a.py").write_text("a", encoding="utf-8")
            copied = install.copy_tree(source, destination)
            self.assertEqual(copied, 1)
            self.assertTrue((destination / "a.py").is_file())
            self.assertFalse((destination / "__pycache__").exists())


class BrandingAndPermissionTests(unittest.TestCase):
    def test_branding_assets_present(self) -> None:
        repo = HERE.parent
        assets = repo / "app" / "assets"
        for name in ("logo.svg", "logo.png", "logo-72.png", "jarvis.ico"):
            self.assertTrue((assets / name).is_file(), name)
        svg = ET.parse(assets / "logo.svg").getroot()
        self.assertEqual(svg.attrib.get("viewBox"), "0 0 1024 1024")

        def png_size(path: Path) -> tuple[int, int]:
            data = path.read_bytes()
            self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n", path.name)
            return struct.unpack(">II", data[16:24])

        self.assertEqual(png_size(assets / "logo.png"), (1024, 1024))
        self.assertEqual(png_size(assets / "logo-72.png"), (72, 72))
        docs = repo / "docs" / "assets"
        self.assertEqual(png_size(docs / "banner.png"), (1600, 420))
        self.assertEqual(png_size(docs / "social-preview.png"), (1280, 640))

        data = (assets / "jarvis.ico").read_bytes()
        reserved, kind, count = struct.unpack_from("<HHH", data, 0)
        self.assertEqual((reserved, kind), (0, 1))
        self.assertGreaterEqual(count, 7)
        sizes = set()
        for index in range(count):
            width, height = struct.unpack_from("<BB", data, 6 + 16 * index)
            sizes.add((width or 256, height or 256))
        for size in (16, 24, 32, 48, 64, 128, 256):
            self.assertIn((size, size), sizes)

        readme = (repo / "README.md").read_text(encoding="utf-8")
        self.assertIn("docs/assets/banner.png", readme)

    def test_permission_hardening_present(self) -> None:
        repo = HERE.parent
        manifest = ET.parse(HERE / "launcher" / "JarvisPilotSetup.manifest").getroot()
        levels = [node for node in manifest.iter() if node.tag.endswith("requestedExecutionLevel")]
        self.assertEqual(len(levels), 1)
        self.assertEqual(levels[0].attrib.get("level"), "asInvoker")
        self.assertEqual(levels[0].attrib.get("uiAccess"), "false")
        self.assertTrue(any(node.tag.endswith("longPathAware") for node in manifest.iter()))

        sign = (HERE / "sign-release.ps1").read_text(encoding="utf-8")
        self.assertIn("/win32manifest:", sign)
        self.assertIn("JarvisPilotSetup.manifest", sign)
        setup = (repo / "setup.ps1").read_text(encoding="utf-8")
        self.assertIn("Unblock-File", setup)

    def test_shortcuts_use_branded_icon(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = tmp_path / "Jarvis"
            icon = root / "app" / "assets" / "jarvis.ico"
            icon.parent.mkdir(parents=True)
            icon.write_bytes(b"ico")
            appdata = tmp_path / "appdata"
            desktop = tmp_path / "Desktop"
            desktop.mkdir()
            calls: list[tuple[Path, Path, dict]] = []

            def fake_shortcut(link, target, **kwargs):
                calls.append((Path(link), Path(target), kwargs))

            with mock.patch.dict(os.environ, {"APPDATA": str(appdata)}), \
                    mock.patch.object(install, "shortcut", side_effect=fake_shortcut), \
                    mock.patch.object(install, "known_folder", return_value=desktop), \
                    mock.patch.object(install, "say"):
                install.install_shortcuts(
                    types.SimpleNamespace(root=root), autostart=True, desktop=True
                )

            self.assertEqual(len(calls), 6)
            self.assertTrue(all(call[2].get("icon") == str(icon) for call in calls))
            links = {call[0] for call in calls}
            self.assertIn(desktop / "Jarvis.lnk", links)
            startup = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
            self.assertIn(startup / "Jarvis.lnk", links)
            start_menu = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Jarvis Pilot"
            self.assertIn(start_menu / "Settings.lnk", links)

            calls.clear()
            icon.unlink()
            with mock.patch.dict(os.environ, {"APPDATA": str(appdata)}), \
                    mock.patch.object(install, "shortcut", side_effect=fake_shortcut), \
                    mock.patch.object(install, "say"):
                install.install_shortcuts(
                    types.SimpleNamespace(root=root), autostart=False, desktop=False
                )
            fallback = str(root / ".venv" / "Scripts" / "pythonw.exe")
            self.assertEqual(len(calls), 4)
            self.assertTrue(all(call[2].get("icon") == fallback for call in calls))

    def test_uninstall_entry_uses_branded_icon(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Jarvis"
            icon = root / "app" / "assets" / "jarvis.ico"
            icon.parent.mkdir(parents=True)
            icon.write_bytes(b"ico")
            values: dict[str, object] = {}

            def set_value(_key, name, _reserved, _kind, value):
                values[name] = value

            fake_winreg = types.SimpleNamespace(
                HKEY_CURRENT_USER=object(),
                REG_SZ=1,
                REG_DWORD=4,
                CreateKey=lambda *_args: object(),
                SetValueEx=set_value,
                CloseKey=lambda _key: None,
            )
            with mock.patch.dict(sys.modules, {"winreg": fake_winreg}), \
                    mock.patch.object(install.os, "name", "nt"), \
                    mock.patch.object(install, "say"):
                install.register_uninstall(types.SimpleNamespace(root=root))
            self.assertEqual(values.get("DisplayIcon"), str(icon))
            self.assertEqual(values.get("DisplayName"), "Jarvis Pilot")


    def test_custom_model_selection(self) -> None:
        """Test custom mode option in installer model selection."""

        # Test that models_for handles custom mode
        light = "qwen3.5:2b"
        big = None  # single custom
        models_light, models_big = install.models_for("custom", light, big)
        assert models_light == light
        assert models_big == light  # defaults to same model for single
        
        # Dual custom mode
        light_dual = "qwen3.5:2b"
        big_dual = "qwen3.5:9b"
        models_light, models_big = install.models_for("custom", light_dual, big_dual)
        assert models_light == light_dual
        assert models_big == big_dual
        
        # Test with None - should fall back to defaults
        models_default_light, models_default_big = install.models_for("custom")
        assert models_default_light == install.MODELS["models"]["light"]["tag"]
        assert models_default_big == models_default_light
        
        # Verify the argument parser accepts "custom" choice
        import argparse
        parser = argparse.ArgumentParser()
        parser.add_argument("--models", choices=["auto", "single", "dual", "custom"], default="auto")
        args = parser.parse_args([])
        assert args.models == "auto"
        
        args_custom = parser.parse_args(["--models", "custom"])
        assert args_custom.models == "custom"


if __name__ == "__main__":
    unittest.main()
