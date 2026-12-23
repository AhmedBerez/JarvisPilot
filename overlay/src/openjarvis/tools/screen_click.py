# Added for Jarvis Pilot (2026) from OpenJarvis
# https://github.com/open-jarvis/OpenJarvis (Apache-2.0).
# Changes: new screen_click tool bridging to the workspace screen_click module.
"""Screen click tool — Phase 3 bridge to screen_click.py.

Lets the model click on-screen UI targets in chat/scheduled contexts with
the same safeguards as the voice path: blocked in Game Mode unless forced,
destructive buttons need confirmed=true after a verbal confirmation.
Never claim a click happened without a successful result.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from typing import Any

from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.tools._stubs import BaseTool, ToolSpec

_MODULES: dict[str, Any] = {}


def _load_workspace_module(module_name: str) -> Any:
    if module_name in _MODULES:
        return _MODULES[module_name]
    workspace = os.environ.get("JARVIS_WORKSPACE", "").strip()
    candidates = []
    if workspace:
        candidates.append(Path(workspace).expanduser() / f"{module_name}.py")
    candidates.append(Path.home() / "JarvisWorkspace" / f"{module_name}.py")
    for candidate in candidates:
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location(f"jarvis_workspace_{module_name}", candidate)
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module  # dataclasses look up their module here
            spec.loader.exec_module(module)
            _MODULES[module_name] = module
            return module
    raise FileNotFoundError(f"{module_name}.py not found in JarvisWorkspace")


def _result(content: str, success: bool) -> ToolResult:
    return ToolResult(tool_name="screen_click", content=content[:1200], success=success)


@ToolRegistry.register("screen_click")
class ScreenClickTool(BaseTool):
    """Click an on-screen UI target by visible name (dual-monitor aware)."""

    tool_id = "screen_click"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="screen_click",
            description=(
                "Click an on-screen UI element by its visible name, e.g. 'Deafen "
                "button on Discord', 'Settings button', 'Play button on YouTube'. "
                "Resolution uses UI Automation, OCR, and a local vision model, "
                "works across both monitors, is blocked while a game is active "
                "unless force=true, and destructive targets (Delete/Format/Send/"
                "Purchase) require confirmed=true after the user verbally "
                "confirms. Never claim a click happened without a successful "
                "result; if the target app may be covered, open/focus it first."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "description": "Visible target, optionally with app: 'Deafen button on Discord'.",
                    },
                    "force": {
                        "type": "boolean",
                        "description": "Override the in-game block (only when the user explicitly insists).",
                    },
                    "confirmed": {
                        "type": "boolean",
                        "description": "True only after the user confirmed a destructive (Tier 3) click.",
                    },
                },
                "required": ["target"],
            },
            category="system",
            cost_estimate=0.0,
            latency_estimate=2.0,
            requires_confirmation=False,
            timeout_seconds=600.0,
        )

    def execute(self, **params: Any) -> ToolResult:
        target = str(params.get("target") or "").strip()
        if not target:
            return _result("Which on-screen target should I click? Give the visible label and app, e.g. 'Deafen button on Discord'.", False)
        try:
            module = _load_workspace_module("screen_click")
        except Exception as exc:
            return _result(f"Screen clicking is unavailable: {exc}", False)
        try:
            outcome = module.click_target(
                target,
                dry_run=False,
                confirm=None,
                confirmed=bool(params.get("confirmed", False)),
                force=bool(params.get("force", False)),
                use_vision=True,
            )
        except Exception as exc:
            return _result(f"Screen click failed: {exc}", False)
        if outcome.get("needs_confirmation"):
            return _result(
                outcome.get("message", "")
                + " Ask the user to confirm, then retry with confirmed=true.",
                False,
            )
        return _result(outcome.get("message", ""), bool(outcome.get("ok")))


__all__ = ["ScreenClickTool"]
