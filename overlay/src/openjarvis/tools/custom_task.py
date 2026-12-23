# Added for Jarvis Pilot (2026) from OpenJarvis
# https://github.com/open-jarvis/OpenJarvis (Apache-2.0).
# Changes: new custom_task tool for user-defined automation steps.
"""Custom task/automation tool — Phase 2 bridge to task_automator.py.

Delegates to ``~/JarvisWorkspace/task_automator.py`` (loaded by file path so
the tool works from any working directory).  Tier-2+ runs and deletions
require ``confirmed=true``; the model must ask the user first and only then
retry with that flag.
"""

from __future__ import annotations

import importlib.util
import os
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
            spec.loader.exec_module(module)
            _MODULES[module_name] = module
            return module
    raise FileNotFoundError(f"{module_name}.py not found in JarvisWorkspace")


def _result(content: str, success: bool) -> ToolResult:
    return ToolResult(tool_name="custom_task", content=content[:1500], success=success)


def _as_trigger_list(value: Any) -> list[str] | None:
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [part.strip() for part in value.split(",") if part.strip()]
    return None


@ToolRegistry.register("custom_task")
class CustomTaskTool(BaseTool):
    """Save, list, run, schedule, and delete user-defined automations."""

    tool_id = "custom_task"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="custom_task",
            description=(
                "Manage Jarvis saved custom tasks/automations (stored in "
                "~/.openjarvis/custom_tasks.json). Actions: save (name + natural-"
                "language steps like 'open discord then set volume to 40'), list, "
                "run (by name or trigger phrase), delete, schedule (name + schedule "
                "text like 'every day at 9 am' or 'every 30 minutes'). Voice triggers "
                "run instantly through the fast path when the user says Hey Jarvis "
                "first; this tool is for chat and scheduled runs. Never claim a task "
                "was saved/run/scheduled/deleted without a successful result. For "
                "deletions and Tier 2+ runs, ask the user to confirm first, then "
                "retry with confirmed=true."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "One of: save, list, run, delete, schedule.",
                    },
                    "name": {
                        "type": "string",
                        "description": "Task name or trigger phrase (not needed for list).",
                    },
                    "steps": {
                        "type": "string",
                        "description": (
                            "For save: ordered steps in plain words separated by "
                            "'then', e.g. 'open discord then set volume to 40'."
                        ),
                    },
                    "trigger_phrases": {
                        "type": "string",
                        "description": "Optional comma-separated trigger phrases.",
                    },
                    "schedule": {
                        "type": "string",
                        "description": (
                            "For save/schedule: 'every day at 9 am', 'every 30 "
                            "minutes', 'tomorrow at 9 am', etc."
                        ),
                    },
                    "confirmed": {
                        "type": "boolean",
                        "description": (
                            "True only after the user explicitly confirmed a "
                            "Tier 2+ run or a deletion."
                        ),
                    },
                },
                "required": ["action"],
            },
            category="system",
            cost_estimate=0.0,
            latency_estimate=0.5,
            requires_confirmation=False,
            timeout_seconds=180.0,
        )

    def execute(self, **params: Any) -> ToolResult:
        action = str(params.get("action") or "list").strip().lower()
        confirmed = bool(params.get("confirmed", False))
        name = str(params.get("name") or "").strip()
        try:
            automator = _load_workspace_module("task_automator")
        except Exception as exc:
            return _result(f"Custom tasks are unavailable: {exc}", False)

        try:
            if action == "list":
                tasks = automator.list_tasks()
                if not tasks:
                    return _result("No saved tasks.", True)
                lines = "; ".join(automator.describe_task(task) for task in tasks[:12])
                return _result(f"Saved tasks: {lines}", True)

            if action == "save":
                if not name:
                    return _result("A task name is required to save.", False)
                steps_value = params.get("steps")
                task = automator.save_task(
                    name,
                    steps=steps_value if isinstance(steps_value, list) else None,
                    steps_text=steps_value if isinstance(steps_value, str) else None,
                    trigger_phrases=_as_trigger_list(params.get("trigger_phrases")),
                    schedule=params.get("schedule") or None,
                )
                return _result(
                    f"Saved task {task.get('name')} (tier {task.get('permission_tier')}, "
                    f"{task.get('game_mode_policy')}). Triggers: "
                    f"{', '.join(task.get('trigger_phrases') or [])}.",
                    True,
                )

            if action == "run":
                if not name:
                    return _result("Which saved task should I run?", False)
                in_game = False
                try:
                    guard_mod = _load_workspace_module("context_guard")
                    in_game = bool(guard_mod.detect_game_mode().get("in_game"))
                except Exception:
                    in_game = False
                result = automator.execute_task(
                    name, confirmed=confirmed, in_game=in_game, prompt_runner=None
                )
                if result.get("needs_confirmation"):
                    return _result(
                        result.get("message", "")
                        + " Ask the user to confirm, then retry with confirmed=true.",
                        False,
                    )
                deferred = [
                    str(step.get("detail"))
                    for step in result.get("steps", [])
                    if step.get("deferred")
                ]
                content = result.get("message", "")
                if deferred:
                    content += " Deferred Jarvis prompt(s): " + "; ".join(deferred)
                return _result(content, bool(result.get("ok")))

            if action == "delete":
                if not name:
                    return _result("Which saved task should I delete?", False)
                task = automator.get_task(name)
                if not task:
                    return _result(f"No saved task matched '{name}'.", False)
                if not confirmed:
                    return _result(
                        f"Tier 2 confirmation required: delete saved task "
                        f"{task.get('name')} with {len(task.get('steps') or [])} step(s)? "
                        "Ask the user, then retry with confirmed=true.",
                        False,
                    )
                removed = automator.delete_task(str(task.get("name")))
                return _result(
                    f"Deleted task {task.get('name')}.", removed is not None
                )

            if action == "schedule":
                if not name:
                    return _result("Which saved task should I schedule?", False)
                schedule_text = str(params.get("schedule") or "").strip()
                if not schedule_text:
                    return _result("A schedule is required, e.g. 'every day at 9 am'.", False)
                scheduled = automator.schedule_task(name, schedule_text)
                spec = scheduled.get("schedule") or {}
                note = ""
                if scheduled.get("scheduler_error"):
                    note = f" (scheduler registration failed: {scheduled.get('scheduler_error')})"
                return _result(
                    f"Scheduled {scheduled.get('name')} ({spec.get('type')} {spec.get('value')}).{note}",
                    True,
                )

            return _result(f"Unknown custom_task action: {action}", False)
        except KeyError as exc:
            return _result(str(exc), False)
        except Exception as exc:
            return _result(f"Custom task action failed: {exc}", False)


__all__ = ["CustomTaskTool"]
