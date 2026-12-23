"""Three-tier permission engine for Jarvis Phase 2.

Tier 1 (auto-approved)
    Fast media/volume/call macros, silent app opens (outside Game Mode),
    read-only status checks, creating new files/presentations/code inside
    the workspace folder, and running Tier-1 saved automations.

Tier 2 (verbal confirmation)
    Closing/ending tasks by app name, restarting services, modifying
    existing files outside new drafts, creating/pushing GitHub repos, and
    running saved automations that contain Tier-2 steps.  The exact
    resolved targets/counts are read back before acting.

Tier 3 (strict approval)
    Deleting files, force-killing system-adjacent processes, force-pushing
    Git, editing system configs, and clicking destructive UI buttons
    (Delete, Format, Send, Purchase).  Tier 3 always asks twice.

The engine is pure classification plus a confirm-callback helper, so it can
gate the fast router, the task automator, and the LLM tool-confirmation path
without importing OpenJarvis.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Callable


class Tier(IntEnum):
    AUTO = 1
    CONFIRM = 2
    STRICT = 3


# Processes that may never be force-killed.  ``process_manager`` owns the
# absolute blocklist used at execution time; this broader set only decides
# that touching system-adjacent processes is Tier 3.
SYSTEM_ADJACENT_PROCESSES = frozenset(
    {
        "system",
        "csrss.exe",
        "wininit.exe",
        "winlogon.exe",
        "lsass.exe",
        "svchost.exe",
        "dwm.exe",
        "services.exe",
        "smss.exe",
        "audiodg.exe",
        "fontdrvhost.exe",
    }
)

DESTRUCTIVE_BUTTONS = frozenset({"delete", "format", "send", "purchase"})

_TIER1_INTENTS = frozenset(
    {
        "media",
        "volume_set",
        "volume_step",
        "mute",
        "app_mute",
        "app_volume_set",
        "app_volume_step",
        "call_answer",
        "call_hangup",
        "status_check",
        "list_processes",
        "file_create_workspace",
        "custom_task_save",
        "list_custom_tasks",
        "goodnight",
        "cancel_shutdown",
    }
)

_TIER2_INTENTS = frozenset(
    {
        "close_app",
        "service_restart",
        "file_modify",
        "git_push",
        "git_commit",
        "gh_repo_create",
        "delete_custom_task",
        "schedule_custom_task",
    }
)

_TIER3_INTENTS = frozenset(
    {
        "file_delete",
        "git_force_push",
        "system_config_edit",
        "destructive_ui",
        "force_kill_system",
    }
)


@dataclass
class PermissionDecision:
    tier: int
    action: str
    allowed: bool = True
    confirmation_required: bool = False
    deferred: bool = False
    reason: str = ""
    prompt: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def tier_enum(self) -> Tier:
        return Tier(self.tier)


def _decision(
    tier: int,
    action: str,
    reason: str,
    *,
    allowed: bool = True,
    deferred: bool = False,
    prompt: str | None = None,
    details: dict[str, Any] | None = None,
) -> PermissionDecision:
    return PermissionDecision(
        tier=int(tier),
        action=action,
        allowed=allowed,
        confirmation_required=allowed and int(tier) >= 2,
        deferred=deferred,
        reason=reason,
        prompt=prompt,
        details=details or {},
    )


def _norm_process(name: str) -> str:
    value = str(name or "").strip().lower().replace("\\", "/")
    value = value.rsplit("/", 1)[-1]
    return value


def is_system_adjacent_process(name: str) -> bool:
    return _norm_process(name) in SYSTEM_ADJACENT_PROCESSES


def classify_file_action(
    path: str,
    *,
    operation: str = "write",
    exists: bool = False,
    in_workspace: bool = False,
) -> PermissionDecision:
    """Tier a file operation from its target, existence, and location."""
    text = str(path or "").lower().replace("/", "\\")
    action = f"file_{operation}"
    if operation == "delete":
        return _decision(3, action, "deleting files is Tier 3")
    if (
        "\\windows\\" in text
        or "system32" in text
        or text.startswith("hklm")
        or "\\program files\\windows" in text
    ):
        return _decision(3, action, "editing a system config/path is Tier 3")
    if operation in {"create", "write"} and not exists and in_workspace:
        return _decision(1, action, "new file inside the workspace")
    if exists:
        return _decision(2, action, "modifying an existing file")
    return _decision(2, action, "creating a file outside the workspace drafts")


_DELETE_COMMAND_RE = re.compile(
    r"(?:^|[\s;&|(\"'`])(?:"
    r"(?:cmd(?:\.exe)?\s+/[ck]\s+\"?\s*)?(?:del|erase)\s+(?:/[a-z]\s+)*[^\s&|;]+"
    r"|(?:powershell|pwsh)(?:\.exe)?\b[^;&|]*?\s(?:-command|-c)\s+\"?\s*remove-item\b"
    r"|rmdir\b|rd\s+/s\b|remove-item\b"
    r"|rm\s+(?:-[a-z]*[rf][a-z]*\s+|--recursive\b|--force\b)"
    r")",
    re.IGNORECASE,
)


def _contains_delete_command(text: str) -> bool:
    low = str(text or "").lower()
    return bool(_DELETE_COMMAND_RE.search(low))


def classify_shell_command(command: str) -> PermissionDecision:
    """Tier one shell command string.  Unknown commands default to Tier 2."""
    low = str(command or "").lower()
    if re.search(r"\bgit\s+push\b.*(--force\b|--force-with-lease\b|\s-f\b|\s\+[^\s]+:)", low):
        return _decision(3, "git_force_push", "force-pushing Git is Tier 3")
    if re.search(r"\bformat\s+[a-z]:", low) or re.search(r"\bformat-volume\b", low):
        return _decision(3, "shell_format", "formatting a volume is Tier 3")
    if _contains_delete_command(low):
        return _decision(3, "file_delete", "shell deletion is Tier 3")
    if re.search(r"\b(stop|kill|terminate)-process\b", low) and any(
        name in low for name in SYSTEM_ADJACENT_PROCESSES
    ):
        return _decision(3, "force_kill_system", "system-adjacent process is Tier 3")
    if "hklm" in low or "set-itemproperty" in low and "hkey" in low:
        return _decision(3, "system_config_edit", "registry/system edit is Tier 3")
    if re.search(r"\bgh\s+repo\s+create\b", low):
        return _decision(2, "gh_repo_create", "creating a GitHub repo")
    if re.search(r"\bgit\s+(push|commit)\b", low):
        return _decision(2, "git_push", "pushing/committing Git changes")
    if re.search(r"\brestart-(service|computer)\b|\brestart\s+.+\bservice\b", low):
        return _decision(2, "service_restart", "restarting a service")
    if re.search(r"\b(stop|start)-service\b|\bset-content\b|\bout-file\b|>>?\s*\S+\.(toml|json|ini|cfg|conf|xml|yaml|yml)\b", low):
        return _decision(2, "shell_modify", "shell command modifies state/files")
    if re.match(
        r"\s*(dir|ls|echo|pwd|hostname|whoami|ipconfig|tasklist|git\s+(status|log|diff|show)|get-(process|service|date|childitem|location|computerinfo)|systeminfo|ver)\b",
        low,
    ):
        return _decision(1, "shell_readonly", "read-only shell command")
    return _decision(2, "shell_command", "arbitrary shell command")


def classify_text(text: str, *, details: dict[str, Any] | None = None) -> PermissionDecision:
    """Tier free-form command/prompt text (voice text or executor prompts)."""
    details = dict(details or {})
    low = str(text or "").lower()

    button = str(details.get("button", "")).strip().lower()
    if button in DESTRUCTIVE_BUTTONS:
        return _decision(3, "destructive_ui", f"clicking {button.title()} is Tier 3", details=details)
    if re.search(r"\bclick\b.*\b(delete|format|send|purchase)\b", low):
        return _decision(3, "destructive_ui", "clicking a destructive button is Tier 3", details=details)

    if re.search(r"\bgit\s+push\b.*(--force\b|--force-with-lease\b|\s-f\b)", low):
        return _decision(3, "git_force_push", "force-pushing Git is Tier 3", details=details)
    if re.search(r"\b(delete|remove|erase)\b.{0,40}\b(file|folder|directory|files|folders)\b", low) or _contains_delete_command(low):
        return _decision(3, "file_delete", "deleting files is Tier 3", details=details)
    if re.search(r"\bformat\s+[a-z]:", low) or "format-volume" in low:
        return _decision(3, "shell_format", "formatting a volume is Tier 3", details=details)
    if re.search(r"\b(kill|terminate|force[- ]?kill)\b", low) and any(
        name in low for name in SYSTEM_ADJACENT_PROCESSES
    ):
        return _decision(3, "force_kill_system", "system-adjacent process is Tier 3", details=details)
    if "\\windows\\" in low or "system32" in low or "hklm" in low:
        if re.search(r"\b(edit|modify|change|write|set|delete)\b", low):
            return _decision(3, "system_config_edit", "editing a system config/path is Tier 3", details=details)

    if "shell_exec" in low:
        shell = classify_shell_command(low)
        shell.details.update(details)
        return shell
    if re.search(r"\bgh\s+repo\s+create\b", low):
        return _decision(2, "gh_repo_create", "creating a GitHub repo", details=details)
    if re.search(r"\bgit\s+(push|commit)\b", low):
        return _decision(2, "git_push", "pushing/committing Git changes", details=details)
    if re.search(r"\brestart\b.{0,40}\bservice\b", low):
        return _decision(2, "service_restart", "restarting a service", details=details)
    if re.search(r"\b(close|quit|kill|terminate|end)\b.{0,30}\b(app|task|window|discord|spotify|steam|opera|whatsapp|chrome|edge|firefox|vs code|code)\b", low) or "close_app" in low:
        return _decision(2, "close_app", "closing an app/task needs confirmation", details=details)
    if re.search(r"\b(write|edit|modify|update|save|change)\b", low) and re.search(
        r"(\.toml|\.json|\.md|\.txt|\.py|\.ps1|\.ini|\.cfg|config|file)", low
    ):
        if "workspace" in low and re.search(r"\b(new|create)\b", low):
            return _decision(1, "file_create_workspace", "new workspace draft", details=details)
        return _decision(2, "file_modify", "modifying an existing file", details=details)
    if re.search(
        r"\b(volume|mute|unmute|play|pause|next track|previous|louder|quieter|what is|status|show|list|read|check|open)\b",
        low,
    ):
        return _decision(1, "read_only_or_fast", "fast/read-only command", details=details)
    # Fail closed: unrecognized free-form text may drive an agent or shell
    # action, so it must not be auto-approved as Tier 1.
    return _decision(2, "unknown", "unrecognized command requires confirmation", details=details)


def classify(
    intent: str,
    *,
    details: dict[str, Any] | None = None,
    in_game: bool = False,
) -> PermissionDecision:
    """Tier a structured intent from the fast router / task automator."""
    details = dict(details or {})
    action = str(intent or "unknown")

    if action == "screen_click":
        target_text = str(details.get("target", "")).lower()
        destructive = bool(details.get("destructive")) or any(
            re.search(rf"\b{word}\b", target_text) for word in DESTRUCTIVE_BUTTONS
        )
        if destructive:
            return _decision(
                3, action, "clicking a destructive button is Tier 3", details=details
            )
        return _decision(1, action, "non-destructive UI click", details=details)
    if action == "create_document":
        in_workspace = bool(details.get("in_workspace", True))
        return _decision(
            1 if in_workspace else 2,
            action,
            "new workspace document" if in_workspace else "document outside workspace",
            details=details,
        )
    if action == "open_app":
        if in_game and not details.get("force"):
            return _decision(
                1,
                action,
                "app opens are deferred while a game is active",
                allowed=False,
                deferred=True,
                details=details,
            )
        return _decision(1, action, "silent app open outside Game Mode", details=details)
    if action in _TIER1_INTENTS:
        return _decision(1, action, "Tier 1 auto-approved action", details=details)
    if action == "run_custom_task":
        tier = int(details.get("tier", 2))
        return _decision(
            tier,
            action,
            details.get("reason", f"saved automation is Tier {tier}"),
            details=details,
        )
    if action == "run_command":
        decision = classify_shell_command(str(details.get("command", "")))
        decision.details.update(details)
        return decision
    if action in {"kill_app", "force_kill"}:
        target = str(details.get("process", "") or details.get("app", ""))
        if is_system_adjacent_process(target):
            return _decision(
                3, "force_kill_system", "system-adjacent process is Tier 3", details=details
            )
        return _decision(2, action, "force-killing needs confirmation", details=details)
    if action == "file_create":
        return classify_file_action(
            str(details.get("path", "")),
            operation=str(details.get("operation", "create")),
            exists=bool(details.get("exists", False)),
            in_workspace=bool(details.get("in_workspace", False)),
        )
    if action in _TIER3_INTENTS:
        reasons = {
            "file_delete": "deleting files is Tier 3",
            "git_force_push": "force-pushing Git is Tier 3",
            "system_config_edit": "editing system configs is Tier 3",
            "destructive_ui": "destructive UI button is Tier 3",
            "force_kill_system": "system-adjacent process is Tier 3",
        }
        return _decision(3, action, reasons.get(action, "Tier 3 strict approval"), details=details)
    if action in _TIER2_INTENTS:
        reasons = {
            "close_app": "closing an app/task needs confirmation",
            "service_restart": "restarting a service needs confirmation",
            "file_modify": "modifying an existing file needs confirmation",
            "git_push": "pushing Git changes needs confirmation",
            "git_commit": "committing Git changes needs confirmation",
            "gh_repo_create": "creating a GitHub repo needs confirmation",
            "delete_custom_task": "deleting a saved task needs confirmation",
            "schedule_custom_task": "scheduling an automation needs confirmation",
        }
        return _decision(2, action, reasons.get(action, "Tier 2 confirmation"), details=details)
    return _decision(2, action, "unknown action defaults to confirmation", details=details)


def step_tier(step: dict[str, Any]) -> int:
    """Highest permission tier implied by one saved-task step."""
    kind = str(step.get("type", ""))
    if kind in {"open_app", "media_key", "set_volume", "set_app_volume", "wait", "create_document"}:
        return 1
    if kind == "screen_click":
        target = str(step.get("target", "")).lower()
        if any(re.search(rf"\b{word}\b", target) for word in DESTRUCTIVE_BUTTONS):
            return 3
        return 2
    if kind == "git_action":
        return 2
    if kind == "close_app":
        return 2
    if kind == "run_command":
        return int(classify_shell_command(str(step.get("command", ""))).tier)
    if kind == "jarvis_prompt":
        return 2 if step.get("inferred") else 1
    return 2


def confirmation_prompt(decision: PermissionDecision, readback: str | None = None) -> str:
    """Build the exact speakable read-back question for a tiered action."""
    if decision.prompt and not readback:
        return decision.prompt
    body = (readback or decision.prompt or decision.action).strip()
    if decision.tier >= 3:
        return (
            f"Tier 3 strict approval. {body} "
            "This is hard to undo. Say confirm to proceed."
        )
    if decision.tier == 2:
        return f"Tier 2 confirmation. {body} Say yes to continue."
    return body


def authorize(
    decision: PermissionDecision,
    *,
    confirm: Callable[[str], bool] | None = None,
    readback: str | None = None,
    dry_run: bool = False,
    confirmed: bool = False,
) -> bool:
    """Gate execution on a decision.

    Tier 1 passes immediately.  Tier 2 needs one spoken yes.  Tier 3 needs
    the prompt plus a second explicit confirmation.  Without a confirm
    callback (or in dry-run) gated actions never pass.
    """
    if not decision.allowed or decision.deferred:
        return False
    if decision.tier < 2:
        return True
    if dry_run:
        return False
    if confirmed and decision.tier < 3:
        return True
    if confirm is None:
        return False
    # Tier 3 always runs the two-step confirmation.  A pre-set ``confirmed``
    # flag may only satisfy Tier 2; it must never bypass strict approval.
    if not confirm(confirmation_prompt(decision, readback)):
        return False
    if decision.tier >= 3:
        return bool(
            confirm("Are you absolutely sure? Say confirm again to proceed.")
        )
    return True


def would_ask(decision: PermissionDecision, readback: str | None = None) -> str:
    """Text describing the confirmation that *would* be asked (dry-run)."""
    return confirmation_prompt(decision, readback)


__all__ = [
    "DESTRUCTIVE_BUTTONS",
    "SYSTEM_ADJACENT_PROCESSES",
    "PermissionDecision",
    "Tier",
    "authorize",
    "classify",
    "classify_file_action",
    "classify_shell_command",
    "classify_text",
    "confirmation_prompt",
    "is_system_adjacent_process",
    "step_tier",
    "would_ask",
]
