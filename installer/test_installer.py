"""Unit tests for the installer's spec detection and tier logic.

Run with any Python 3.10+:

    python installer/test_installer.py
"""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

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
        self.assertEqual(install.recommended_mode(high, 12, 8), "single")
        self.assertEqual(install.recommended_mode(install.choose_tier(8), 8, 32), "single")
        self.assertEqual(install.recommended_mode(install.choose_tier(0), 0, 32), "single")

    def test_models_for_mode(self) -> None:
        self.assertEqual(install.models_for("single"), ("qwen3.5:2b", "qwen3.5:2b"))
        self.assertEqual(install.models_for("dual"), ("qwen3.5:2b", "qwen3.5:9b"))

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


if __name__ == "__main__":
    unittest.main()
