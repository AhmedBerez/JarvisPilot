"""Persistent user-defined tasks/automations for Jarvis Phase 2.

Tasks live in ``~/.openjarvis/custom_tasks.json`` as ordered, typed steps
(``open_app``, ``close_app``, ``set_volume``, ``set_app_volume``,
``media_key``, ``run_command``, ``wait``, ``jarvis_prompt``).  Each save
auto-assigns the highest permission tier among its steps and a Game Mode
policy (``allow_silent`` for pure fast actions, ``defer`` when the task
needs the LLM, a shell, or closes apps).  Saved trigger phrases are matched
by the fast-path router and require an active wake-word session.

Schedules requested in voice/chat are also registered in OpenJarvis's own
scheduler (``~/.openjarvis/scheduler.db``) as a ``native_react`` job whose
prompt runs the task through the ``custom_task`` tool; if registration is
unavailable the schedule is still kept in ``custom_tasks.json``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import permissions

_CREATE_NO_WINDOW = 0x08000000
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_MGMT_PREFIX_RE = re.compile(
    r"^\s*(?:hey\s+)?jarvis[\s,.:;!-]+", re.IGNORECASE
)
_MGMT_LIST_RE = re.compile(
    r"(?:please\s+)?(?:list|show|what\s+are|what's)\s+(?:me\s+|my\s+)?"
    r"(?:all\s+)?(?:saved\s+)?(?:tasks|macros|automations)\b"
)
_MGMT_LIST_SHORT_RE = re.compile(r"(?:please\s+)?(?:list|show)\s+(?:my\s+)?tasks\b")
_MGMT_DELETE_RE = re.compile(
    r"(?:please\s+)?(?:delete|remove)\s+(?:task|macro|automation)\s+(?:called\s+)?(.+)$"
)
_MGMT_SCHEDULE_RE = re.compile(
    r"(?:please\s+)?(force\s+)?(?:schedule|set\s+up|arrange)\s+"
    r"(?:task|macro|automation)\s+(.+)$"
)
_MGMT_SCHEDULE_REST_RE = re.compile(r"(.+?)\s+((?:every|daily|tomorrow|today|in)\s+.+)$")
_MGMT_RUN_RE = re.compile(
    r"(?:please\s+)?(force\s+)?run\s+(?:my\s+|the\s+)?(?:task|macro|automation)\s+"
    r"(?:called\s+)?(.+)$"
)
_MGMT_HINT_RE = re.compile(
    r"\b(?:task|tasks|macro|macros|automation|automations)\b", re.IGNORECASE
)
_SAVE_COMMAND_RES = (
    re.compile(
        r"^\s*(?:please\s+)?(?:save|create|make|record)\s+(?:a\s+)?"
        r"(?:task|macro|automation)\s+(?:called|named)\s+(.+?)\s+"
        r"(?:that|to|which|so\s+it)\s+(.+)$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^\s*(?:please\s+)?(?:save|create|make|record)\s+(?:a\s+)?"
        r"(?:task|macro|automation)\s+(.+?)\s*[:\-]\s*(.+)$",
        re.IGNORECASE,
    ),
)

_CONFIG_ROOT_CACHE: tuple[tuple[str, str, str, str, str, str, str], Path] | None = None
_CUSTOM_TASKS_PATH_CACHE: tuple[tuple[tuple[str, str, str, str, str, str, str], str], Path, str] | None = None


def _home_env_key() -> tuple[str, str, str, str, str, str, str]:
    env = os.environ.get
    home = env("OPENJARVIS_HOME", "").strip()
    xdg = env("XDG_DATA_HOME", "").strip()
    cwd = ""
    if (home and not os.path.isabs(home)) or (
        not home and xdg and not os.path.isabs(xdg)
    ):
        try:
            cwd = os.getcwd()
        except OSError:
            cwd = ""
    return (
        home,
        xdg,
        env("USERPROFILE", ""),
        env("HOMEDRIVE", ""),
        env("HOMEPATH", ""),
        env("HOME", ""),
        cwd,
    )


def config_root() -> Path:
    global _CONFIG_ROOT_CACHE
    key = _home_env_key()
    if _CONFIG_ROOT_CACHE is not None and _CONFIG_ROOT_CACHE[0] == key:
        return _CONFIG_ROOT_CACHE[1]
    home = key[0]
    if home:
        root = Path(home).expanduser().resolve()
    elif key[1]:
        root = (Path(key[1]).expanduser() / "openjarvis").resolve()
    else:
        root = (Path.home() / ".openjarvis").resolve()
    _CONFIG_ROOT_CACHE = (key, root)
    return root


def _custom_tasks_target(path: str | Path | None = None) -> tuple[Path, str]:
    global _CUSTOM_TASKS_PATH_CACHE
    if path:
        target = Path(path).expanduser()
        return target, str(target)
    override = os.environ.get("JARVIS_CUSTOM_TASKS_PATH", "").strip()
    key = (_home_env_key(), override)
    if _CUSTOM_TASKS_PATH_CACHE is not None and _CUSTOM_TASKS_PATH_CACHE[0] == key:
        return _CUSTOM_TASKS_PATH_CACHE[1], _CUSTOM_TASKS_PATH_CACHE[2]
    target = Path(override).expanduser() if override else config_root() / "custom_tasks.json"
    target_str = str(target)
    _CUSTOM_TASKS_PATH_CACHE = (key, target, target_str)
    return target, target_str


def custom_tasks_path(path: str | Path | None = None) -> Path:
    return _custom_tasks_target(path)[0]


def scheduler_db_path(path: str | Path | None = None) -> Path:
    if path:
        return Path(path).expanduser()
    override = os.environ.get("JARVIS_SCHEDULER_DB", "").strip()
    if override:
        return Path(override).expanduser()
    return config_root() / "scheduler.db"


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def slugify(name: str) -> str:
    slug = _SLUG_RE.sub("-", str(name or "").lower()).strip("-")
    return slug or "task"


def normalize_phrase(text: str) -> str:
    return _SLUG_RE.sub(" ", str(text or "").lower()).strip()


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


def load_store(path: str | Path | None = None) -> dict[str, Any]:
    target = custom_tasks_path(path)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(payload, dict) and isinstance(payload.get("tasks"), dict):
            return {"version": int(payload.get("version", 1)), "tasks": payload["tasks"]}
    except Exception:
        pass
    return {"version": 1, "tasks": {}}


def _save_store(store: dict[str, Any], path: str | Path | None = None) -> Path:
    global _TASK_CACHE
    target = custom_tasks_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(store, indent=2, ensure_ascii=False)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(payload)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(temp_name, target)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    _TASK_CACHE = None
    return target


_TASK_CACHE: tuple[str, int, int, dict[str, Any], dict[str, dict[str, Any]]] | None = None


def _task_aliases(tasks: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Map every normalized trigger/name/slug to its task (first wins)."""
    aliases: dict[str, dict[str, Any]] = {}
    for task in tasks.values():
        name = str(task.get("name", ""))
        for phrase in (name, *list(task.get("trigger_phrases") or []), slugify(name).replace("-", " ")):
            wanted = normalize_phrase(phrase)
            if wanted and wanted not in aliases:
                aliases[wanted] = task
    return aliases


def _cached_tasks_index(path: str | Path | None = None) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Tasks + trigger index, re-read only when the store file changes."""
    global _TASK_CACHE
    target, target_str = _custom_tasks_target(path)
    try:
        info = os.stat(target_str)
        key = (target_str, info.st_mtime_ns, info.st_size)
    except OSError:
        return {}, {}
    if _TASK_CACHE is not None and _TASK_CACHE[:3] == key:
        return _TASK_CACHE[3], _TASK_CACHE[4]
    tasks = load_store(target).get("tasks", {})
    aliases = _task_aliases(tasks)
    _TASK_CACHE = (*key, tasks, aliases)
    return tasks, aliases


def list_tasks(path: str | Path | None = None) -> list[dict[str, Any]]:
    return sorted(load_store(path).get("tasks", {}).values(), key=lambda t: str(t.get("name", "")))


def get_task(name_or_trigger: str, path: str | Path | None = None) -> dict[str, Any] | None:
    tasks = load_store(path).get("tasks", {})
    slug = slugify(name_or_trigger)
    if slug in tasks:
        return tasks[slug]
    wanted = normalize_phrase(name_or_trigger)
    for task in tasks.values():
        if normalize_phrase(str(task.get("name", ""))) == wanted:
            return task
    return find_by_trigger(name_or_trigger, path=path)


def find_by_trigger(text: str, path: str | Path | None = None) -> dict[str, Any] | None:
    """Exact trigger-phrase match (used by the fast router on every turn)."""
    wanted = normalize_phrase(text)
    if not wanted:
        return None
    _tasks, aliases = _cached_tasks_index(path)
    return aliases.get(wanted)


# ---------------------------------------------------------------------------
# Step + schedule parsing
# ---------------------------------------------------------------------------

_STEP_SPLIT_RE = re.compile(
    r"\s*;\s*"
    r"|\s+\bthen\b\s*"
    r"|\s+and\s+then\s+"
    r"|\s*,\s*(?=(?:please\s+)?(?:open|launch|start|run|close|quit|kill|set|play|pause|resume|next|previous|prev|wait|sleep|ask|tell|mute|unmute|volume|increase|lower|raise|decrease|boost|turn|make|create|build|generate|click|tap|push)\b)",
    re.IGNORECASE,
)
_PLEASE_STEP_RE = re.compile(r"^please\s+", re.IGNORECASE)
_THAT_PREFIX_RE = re.compile(r"^that\s+")
_THIRD_PERSON_RE = re.compile(r"^([a-z]+)\b")
_THE_PREFIX_STEP_RE = re.compile(r"^the\s+")
_THIRD_PERSON_VERBS = {
    "opens": "open",
    "sets": "set",
    "closes": "close",
    "lowers": "lower",
    "raises": "raise",
    "increases": "increase",
    "decreases": "decrease",
    "plays": "play",
    "pauses": "pause",
    "runs": "run",
    "waits": "wait",
    "launches": "launch",
    "starts": "start",
    "quits": "quit",
    "kills": "kill",
    "mutes": "mute",
    "unmutes": "unmute",
    "clicks": "click",
    "taps": "tap",
    "creates": "create",
    "makes": "make",
    "generates": "generate",
    "builds": "build",
    "pushes": "push",
}
_STEP_WAIT_RE = re.compile(
    r"(?:wait|sleep)(?:\s+for)?\s+(\d+)\s*(minutes?|mins?|seconds?|secs?)?"
)
_STEP_JARVIS_RES = (
    re.compile(r"(?:ask\s+)?jarvis\s+(?:to\s+)?(.+)$"),
    re.compile(r"tell\s+jarvis\s+(?:to\s+)?(.+)$"),
    re.compile(r"jarvis\s+prompt\s*:?\s*(.+)$"),
)
_STEP_MEDIA_PLAY_RE = re.compile(r"(play|pause|resume|toggle)")
_STEP_MEDIA_NEXT_RE = re.compile(r"(next|skip)\b")
_STEP_MEDIA_PREV_RE = re.compile(r"(previous|prev|last)\b")
_STEP_VOLUME_SET_RE = re.compile(r"set\s+(?:the\s+)?(?:master\s+)?volume\s+to\s+(\d{1,3})")
_STEP_VOLUME_ONLY_RE = re.compile(r"volume\s+(\d{1,3})$")
_STEP_VOLUME_STEP_RE = re.compile(
    r"(?:turn\s+(?:the\s+)?volume\s+|volume\s+)?(up|down)(?:\s+by\s+(\d{1,3}))?$"
)
_STEP_LOUDER_RE = re.compile(
    r"(make\s+it\s+)?(louder|quieter)(?:\s+by\s+(\d{1,3}))?$"
)
_STEP_VOLUME_VERB_RE = re.compile(
    r"(increase|raise|lower|decrease)\s+(?:the\s+)?volume(?:\s+by\s+(\d{1,3}))?$"
)
_STEP_MASTER_MUTE_RE = re.compile(
    r"(mute|unmute)(?:\s+(?:the\s+)?(?:master\s+)?volume)?$"
)
_STEP_APP_VOLUME_SET_RE = re.compile(r"set\s+(.+?)\s+volume\s+to\s+(\d{1,3})")
_STEP_APP_VOLUME_RE = re.compile(
    r"(lower|raise|increase|decrease|boost)\s+(.+?)\s+volume(?:\s+(by|to)\s+(\d{1,3}))?$"
)
_STEP_APP_MUTE_RE = re.compile(r"(mute|unmute)\s+(.+)$")
_STEP_REPO_CREATE_RE = re.compile(
    r"(?:create|make)\s+(?:a\s+)?(?:github\s+)?repo(?:sitory)?\s+"
    r"(?:called\s+|named\s+)?(.+)$"
)
_STEP_GIT_PUSH_RE = re.compile(r"(?:push|git\s+push)(?:\s+to\s+github)?$")
_STEP_CREATE_DOCUMENT_RE = re.compile(
    r"(?:create|make|generate|build)\s+(?:a\s+|an\s+|the\s+)?"
    r"(presentation|slides?|deck|pptx|document|docx|word\s+doc|spreadsheet|excel\s+sheet|xlsx|code\s+file|text\s+file|python\s+file)\b(.*)$"
)
_STEP_CLICK_RE = re.compile(r"(force\s+)?(?:click|tap|press|hit|push)\s+(?:on\s+)?(.+)$")
_STEP_CLOSE_RE = re.compile(r"(force\s+)?(close|clothes|quit|exit|kill)\s+(.+)$")
_STEP_OPEN_RE = re.compile(r"(open|launch|start)\s+(.+)$")
_STEP_RUN_RE = re.compile(r"(?:run|execute)\s+(?:command\s+)?(.+)$")


def _third_person_repl(match: re.Match) -> str:
    verb = match.group(1)
    return _THIRD_PERSON_VERBS.get(verb, verb)


def _looks_like_known_app(remainder: str) -> bool:
    try:
        import process_manager

        return process_manager._catalog_match(remainder.strip()) is not None
    except Exception:
        return False


def parse_step(segment: str) -> dict[str, Any]:
    text = str(segment or "").strip().strip(".!? ")
    text = _PLEASE_STEP_RE.sub("", text)
    low = text.lower()
    low = _THAT_PREFIX_RE.sub("", low)
    # Save sentences use third-person verbs ("that opens Discord, sets
    # volume to 40"); normalize the leading verb to its imperative form.
    low = _THIRD_PERSON_RE.sub(_third_person_repl, low)

    match = _STEP_WAIT_RE.match(low)
    if match:
        amount = int(match.group(1))
        if (match.group(2) or "seconds").startswith(("min", "minute")):
            amount *= 60
        return {"type": "wait", "seconds": amount}

    match = None
    for pattern in _STEP_JARVIS_RES:
        match = pattern.match(low)
        if match:
            break
    if match:
        return {"type": "jarvis_prompt", "prompt": match.group(1).strip()}

    if _STEP_MEDIA_PLAY_RE.match(low):
        return {"type": "media_key", "key": "play_pause"}
    if _STEP_MEDIA_NEXT_RE.match(low):
        return {"type": "media_key", "key": "next"}
    if _STEP_MEDIA_PREV_RE.match(low):
        return {"type": "media_key", "key": "previous"}

    match = _STEP_VOLUME_SET_RE.match(low) or _STEP_VOLUME_ONLY_RE.match(low)
    if match:
        return {"type": "set_volume", "percent": int(match.group(1))}
    match = _STEP_VOLUME_STEP_RE.match(low) or _STEP_LOUDER_RE.match(low)
    if match and ("up" in match.groups() or "down" in match.groups() or "louder" in low or "quieter" in low):
        groups = [g for g in match.groups() if g]
        amount = 10
        for group in groups:
            if str(group).isdigit():
                amount = int(group)
        direction = "up" if ("up" in groups or "louder" in groups) else "down"
        return {"type": "set_volume", "direction": direction, "delta": amount}
    match = _STEP_VOLUME_VERB_RE.match(low)
    if match:
        return {
            "type": "set_volume",
            "direction": "down" if match.group(1) in {"lower", "decrease"} else "up",
            "delta": int(match.group(2)) if match.group(2) else 10,
        }
    match = _STEP_MASTER_MUTE_RE.match(low)
    if match:
        return {"type": "set_volume", "muted": match.group(1) == "mute"}

    match = _STEP_APP_VOLUME_SET_RE.match(low)
    if match and match.group(1).strip() not in {"the", "master"}:
        return {"type": "set_app_volume", "app": match.group(1).strip(), "percent": int(match.group(2))}
    match = _STEP_APP_VOLUME_RE.match(low)
    if match:
        verb, app, prep, amount = match.groups()
        step: dict[str, Any] = {
            "type": "set_app_volume",
            "app": app.strip(),
            "direction": "down" if verb in {"lower", "decrease"} else "up",
        }
        if amount:
            if prep == "to":
                step["percent"] = int(amount)
            else:
                step["delta"] = int(amount)
        else:
            step["delta"] = 15 if verb == "boost" else 10
        return step
    match = _STEP_APP_MUTE_RE.match(low)
    if match and match.group(2).strip() not in {"volume", "the volume", "master", "the master"}:
        return {
            "type": "set_app_volume",
            "app": match.group(2).strip(),
            "muted": match.group(1) == "mute",
        }

    match = _STEP_REPO_CREATE_RE.match(low)
    if match:
        return {"type": "git_action", "action": "create_repo", "name": match.group(1).strip()}
    if _STEP_GIT_PUSH_RE.match(low):
        return {"type": "git_action", "action": "push"}
    if _STEP_CREATE_DOCUMENT_RE.match(low):
        return {"type": "create_document", "brief": low}
    match = _STEP_CLICK_RE.match(low)
    if match:
        target = _THE_PREFIX_STEP_RE.sub("", match.group(2).strip())
        return {"type": "screen_click", "target": target, "force": bool(match.group(1))}

    match = _STEP_CLOSE_RE.match(low)
    if match:
        return {"type": "close_app", "app": match.group(3).strip(), "force": bool(match.group(1))}

    match = _STEP_OPEN_RE.match(low)
    if match:
        return {"type": "open_app", "app": match.group(2).strip()}

    match = _STEP_RUN_RE.match(low)
    if match:
        remainder = match.group(1).strip()
        if _looks_like_known_app(remainder):
            return {"type": "open_app", "app": remainder}
        return {"type": "run_command", "command": remainder}

    return {"type": "jarvis_prompt", "prompt": text, "inferred": True}


def parse_steps(text: str) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    for segment in _STEP_SPLIT_RE.split(str(text or "")):
        if segment and segment.strip(" .!?"):
            steps.append(parse_step(segment))
    return steps


def _parse_clock(hour_s: str, minute_s: str | None, ampm: str | None) -> tuple[int, int]:
    hour = int(hour_s)
    minute = int(minute_s or 0)
    if ampm:
        if ampm.lower() == "pm" and hour < 12:
            hour += 12
        elif ampm.lower() == "am" and hour == 12:
            hour = 0
    return hour % 24, minute % 60


_WEEKDAYS = {
    "monday": 1,
    "tuesday": 2,
    "wednesday": 3,
    "thursday": 4,
    "friday": 5,
    "saturday": 6,
    "sunday": 7,
}
_SCHEDULE_CLOCK = r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ampm>am|pm)?"
_SCHEDULE_EVERY_RE = re.compile(
    r"\bevery\s+(?P<n>\d+)\s+(?P<u>seconds?|minutes?|hours?)\b", re.I
)
_SCHEDULE_WEEKLY_RE = re.compile(
    r"\bevery\s+(?P<day>weekday|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\s+at\s+"
    + _SCHEDULE_CLOCK,
    re.I,
)
_SCHEDULE_DAILY_RE = re.compile(
    r"\b(?:daily|every\s+day)\s+at\s+" + _SCHEDULE_CLOCK, re.I
)
_SCHEDULE_TOMORROW_RE = re.compile(r"\btomorrow\s+at\s+" + _SCHEDULE_CLOCK, re.I)
_SCHEDULE_TODAY_RE = re.compile(r"\btoday\s+at\s+" + _SCHEDULE_CLOCK, re.I)
_SCHEDULE_IN_RE = re.compile(
    r"\bin\s+(?P<n>\d+)\s+(?P<u>minutes?|hours?)\b", re.I
)
_SCHEDULE_TRAILING_THEN_RE = re.compile(r"\s+\bthen\s*$", re.I)
_TRIGGER_SEARCH_RE = re.compile(
    r"(?:trigger(?:ed)?\s+by|trigger\s+phrases?|when\s+i\s+say)\s+\"?([^\";.]+)\"?",
    re.IGNORECASE,
)
_TRIGGER_SPLIT_RE = re.compile(r"\s+(?:or|,)\s+")


def extract_schedule(text: str) -> tuple[str, dict[str, Any] | None]:
    """Pull a schedule clause out of free text; returns (clean_text, spec)."""
    original = str(text or "")

    def at(clause: re.Match) -> tuple[int, int]:
        return _parse_clock(clause.group("h"), clause.group("m"), clause.group("ampm"))

    def every_interval(m: re.Match) -> dict[str, Any]:
        amount = int(m.group(1))
        unit = m.group(2)
        seconds = amount * (3600 if unit.startswith("hour") else 60 if unit.startswith("min") else 1)
        return {"type": "interval", "value": str(seconds)}

    def daily(m: re.Match) -> dict[str, Any]:
        hour, minute = at(m)
        dow = "*"
        word = (m.groupdict().get("day") or "").lower()
        if word == "weekday":
            dow = "1-5"
        elif word in _WEEKDAYS:
            dow = str(_WEEKDAYS[word] % 7)
        return {"type": "cron", "value": f"{minute} {hour} * * {dow}"}

    def once_at(days_ahead: int):
        def build(m: re.Match) -> dict[str, Any]:
            hour, minute = at(m)
            when = datetime.now().replace(hour=hour, minute=minute, second=0, microsecond=0)
            when += timedelta(days=days_ahead)
            if days_ahead == 0 and when <= datetime.now():
                when += timedelta(days=1)
            return {"type": "once", "value": when.isoformat(timespec="seconds")}

        return build

    def in_delta(m: re.Match) -> dict[str, Any]:
        amount = int(m.group(1))
        delta = timedelta(hours=amount) if m.group(2).startswith("hour") else timedelta(minutes=amount)
        return {"type": "once", "value": (datetime.now() + delta).isoformat(timespec="seconds")}

    patterns: list[tuple[re.Pattern, Callable[[re.Match], dict[str, Any]]]] = [
        (_SCHEDULE_EVERY_RE, every_interval),
        (_SCHEDULE_WEEKLY_RE, daily),
        (_SCHEDULE_DAILY_RE, daily),
        (_SCHEDULE_TOMORROW_RE, once_at(1)),
        (_SCHEDULE_TODAY_RE, once_at(0)),
        (_SCHEDULE_IN_RE, in_delta),
    ]
    for pattern, builder in patterns:
        match = pattern.search(original)
        if match:
            spec = builder(match)
            cleaned = (original[: match.start()] + " " + original[match.end():]).strip(" ,;")
            cleaned = _SCHEDULE_TRAILING_THEN_RE.sub("", cleaned).strip(" ,;")
            return cleaned, spec
    return original, None


def parse_schedule(text: str) -> dict[str, Any] | None:
    return extract_schedule(text)[1]


def extract_triggers(text: str) -> tuple[str, list[str]]:
    triggers: list[str] = []
    cleaned = str(text or "")
    match = _TRIGGER_SEARCH_RE.search(cleaned)
    if match:
        raw = match.group(1).strip()
        for piece in _TRIGGER_SPLIT_RE.split(raw):
            piece = piece.strip(" .!?\"'")
            if piece:
                triggers.append(piece)
        cleaned = (cleaned[: match.start()] + cleaned[match.end():]).strip(" ,;")
    return cleaned, triggers


def parse_save_command(text: str) -> dict[str, Any] | None:
    original = str(text or "").strip()
    for pattern in _SAVE_COMMAND_RES:
        match = pattern.match(original)
        if not match:
            continue
        name = match.group(1).strip().strip("\"'")
        steps_text = match.group(2).strip()
        steps_text, triggers = extract_triggers(steps_text)
        steps_text, schedule = extract_schedule(steps_text)
        steps = parse_steps(steps_text)
        if not name or not steps:
            return None
        if name and normalize_phrase(name) not in [normalize_phrase(t) for t in triggers]:
            triggers = [name, *triggers]
        return {
            "name": name,
            "steps": steps,
            "steps_text": steps_text,
            "trigger_phrases": triggers,
            "schedule": schedule,
        }
    return None


def parse_management_command(text: str) -> dict[str, Any] | None:
    """Parse save/list/run/delete/schedule task commands (router-facing)."""
    raw = _MGMT_PREFIX_RE.sub("", str(text or "").strip())
    if not _MGMT_HINT_RE.search(raw):
        return None
    low = raw.lower()

    saved = parse_save_command(raw)
    if saved:
        return {"kind": "save", **saved}

    if _MGMT_LIST_RE.match(low) or _MGMT_LIST_SHORT_RE.match(low):
        return {"kind": "list"}

    match = _MGMT_DELETE_RE.match(low)
    if match:
        return {"kind": "delete", "name": match.group(1).strip(" .!?")}

    match = _MGMT_SCHEDULE_RE.match(low)
    if match:
        rest = match.group(2).strip()
        name_match = _MGMT_SCHEDULE_REST_RE.match(rest)
        if name_match:
            schedule = parse_schedule(name_match.group(2))
            if schedule:
                return {"kind": "schedule", "name": name_match.group(1).strip(" .!?"), "schedule": schedule}
        return {"kind": "schedule", "name": rest.strip(" .!?"), "schedule": parse_schedule(rest)}

    match = _MGMT_RUN_RE.match(low)
    if match:
        return {"kind": "run", "name": match.group(2).strip(" .!?"), "force": bool(match.group(1))}

    return None


# ---------------------------------------------------------------------------
# Tier / policy assignment + CRUD + scheduling
# ---------------------------------------------------------------------------


def task_tier(steps: list[dict[str, Any]]) -> int:
    return max([permissions.step_tier(step) for step in steps], default=1)


def game_mode_policy(steps: list[dict[str, Any]]) -> str:
    defer_types = {"close_app", "run_command", "jarvis_prompt", "screen_click", "git_action"}
    if any(str(step.get("type")) in defer_types for step in steps):
        return "defer"
    return "allow_silent"


def describe_task(task: dict[str, Any]) -> str:
    steps = task.get("steps") or []
    summary = "; ".join(_step_summary(step) for step in steps[:6])
    return (
        f"{task.get('name')} (tier {task.get('permission_tier')}, "
        f"{task.get('game_mode_policy')}): {summary}"
    )


def _step_summary(step: dict[str, Any]) -> str:
    kind = str(step.get("type", "step"))
    if kind == "open_app":
        return f"open {step.get('app')}"
    if kind == "close_app":
        return f"{'force ' if step.get('force') else ''}close {step.get('app')}"
    if kind == "set_volume":
        if step.get("muted") is not None:
            return "mute" if step.get("muted") else "unmute"
        if step.get("percent") is not None:
            return f"set volume to {step.get('percent')}%"
        return f"volume {step.get('direction')} {step.get('delta', 10)}"
    if kind == "set_app_volume":
        if step.get("muted") is not None:
            return f"{'mute' if step.get('muted') else 'unmute'} {step.get('app')}"
        if step.get("percent") is not None:
            return f"set {step.get('app')} volume to {step.get('percent')}%"
        return f"{step.get('direction')} {step.get('app')} volume by {step.get('delta', 10)}"
    if kind == "media_key":
        return f"media {step.get('key')}"
    if kind == "run_command":
        return f"run {step.get('command')}"
    if kind == "wait":
        return f"wait {step.get('seconds')}s"
    if kind == "jarvis_prompt":
        return f"ask Jarvis: {step.get('prompt')}"
    if kind == "create_document":
        return f"create document: {step.get('brief')}"
    if kind == "screen_click":
        return f"click {step.get('target')}"
    if kind == "git_action":
        if step.get("action") == "create_repo":
            return f"create github repo {step.get('name')}"
        return "push to github"
    return kind


def register_schedule(
    task: dict[str, Any], db_path: str | Path | None = None
) -> tuple[str | None, str | None]:
    """Register the task's schedule in OpenJarvis's scheduler.db."""
    schedule = task.get("schedule")
    if not schedule:
        return None, "task has no schedule"
    try:
        from openjarvis.scheduler.scheduler import TaskScheduler
        from openjarvis.scheduler.store import SchedulerStore

        store = SchedulerStore(scheduler_db_path(db_path))
        try:
            scheduler = TaskScheduler(store)
            prompt = (
                f"Use the custom_task tool to run the saved task named "
                f"{task.get('name')!r}. Do not improvise other actions."
            )
            created = scheduler.create_task(
                prompt=prompt,
                schedule_type=str(schedule.get("type")),
                schedule_value=str(schedule.get("value")),
                agent="native_react",
                tools="custom_task",
                metadata={"custom_task": task.get("slug"), "source": "jarvis_phase2"},
            )
            return created.id, None
        finally:
            store.close()
    except Exception as exc:
        return None, str(exc)


def unregister_schedule(task: dict[str, Any], db_path: str | Path | None = None) -> None:
    scheduler_id = task.get("scheduler_id")
    if not scheduler_id:
        return
    try:
        from openjarvis.scheduler.store import SchedulerStore

        store = SchedulerStore(scheduler_db_path(db_path))
        try:
            store.delete_task(str(scheduler_id))
        finally:
            store.close()
    except Exception:
        pass
    task["scheduler_id"] = None


def save_task(
    name: str,
    *,
    steps: list[dict[str, Any]] | str | None = None,
    steps_text: str | None = None,
    trigger_phrases: list[str] | None = None,
    schedule: dict[str, Any] | str | None = None,
    path: str | Path | None = None,
    register: bool = True,
) -> dict[str, Any]:
    if steps_text is not None and steps is None:
        steps = parse_steps(steps_text)
    elif isinstance(steps, str):
        steps = parse_steps(steps)
    if not steps:
        raise ValueError("no steps parsed")
    if isinstance(schedule, str):
        schedule = parse_schedule(schedule)
        if schedule is None:
            raise ValueError(f"could not parse schedule: {schedule!r}")

    store = load_store(path)
    slug = slugify(name)
    existing = store["tasks"].get(slug, {})
    triggers: list[str] = []
    for trigger in [name, *(trigger_phrases or []), *(existing.get("trigger_phrases") or [])]:
        if str(trigger).strip() and trigger not in triggers:
            triggers.append(str(trigger))

    final_schedule = schedule if schedule is not None else existing.get("schedule")
    task: dict[str, Any] = {
        "name": str(name).strip(),
        "slug": slug,
        "trigger_phrases": triggers,
        "steps": list(steps),
        "permission_tier": task_tier(list(steps)),
        "game_mode_policy": game_mode_policy(list(steps)),
        "schedule": final_schedule,
        "scheduler_id": existing.get("scheduler_id"),
        "scheduler_error": existing.get("scheduler_error"),
        "created_at": existing.get("created_at") or _now_iso(),
        "updated_at": _now_iso(),
    }
    schedule_changed = final_schedule != existing.get("schedule")
    if final_schedule and register and (schedule_changed or not task.get("scheduler_id")):
        scheduler_id, error = register_schedule(task)
        task["scheduler_id"] = scheduler_id
        task["scheduler_error"] = error
    store["tasks"][slug] = task
    _save_store(store, path)
    return task


def schedule_task(
    name_or_task: str | dict[str, Any],
    schedule: dict[str, Any] | str,
    *,
    path: str | Path | None = None,
) -> dict[str, Any]:
    if isinstance(schedule, str):
        parsed = parse_schedule(schedule)
        if parsed is None:
            raise ValueError(f"could not parse schedule: {schedule!r}")
        schedule = parsed
    task = name_or_task if isinstance(name_or_task, dict) else get_task(str(name_or_task), path=path)
    if not task:
        raise KeyError(f"no saved task matched {name_or_task!r}")
    return save_task(
        str(task.get("name")),
        steps=list(task.get("steps") or []),
        trigger_phrases=list(task.get("trigger_phrases") or []),
        schedule=dict(schedule),
        path=path,
    )


def delete_task(name_or_trigger: str, path: str | Path | None = None) -> dict[str, Any] | None:
    store = load_store(path)
    task = get_task(name_or_trigger, path=path)
    if not task:
        return None
    unregister_schedule(task)
    removed = store["tasks"].pop(str(task.get("slug")), None)
    if removed is not None:
        _save_store(store, path)
    return removed


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def _fast_handle(phrases: str, **kwargs: Any) -> dict[str, Any]:
    import fast_actions

    result = fast_actions.handle(phrases, **kwargs)
    return {
        "ok": bool(result.ok),
        "handled": bool(result.handled),
        "action": result.action,
        "detail": result.response or result.action,
        "details": result.details,
    }


def _execute_step(
    step: dict[str, Any],
    *,
    confirm: Callable[[str], bool] | None,
    confirmed: bool,
    in_game: bool,
    prompt_runner: Callable[[str], str] | None,
    sleep_fn: Callable[[float], None],
) -> dict[str, Any]:
    kind = str(step.get("type", ""))
    common: dict[str, Any] = {
        "wake_word_verified": True,
        "in_game": in_game,
        "confirm": confirm,
        "confirmed": confirmed,
    }
    try:
        if kind == "open_app":
            return _fast_handle(f"open {step.get('app')}", **common)
        if kind == "close_app":
            phrase = f"{'force ' if step.get('force') else ''}close {step.get('app')}"
            return _fast_handle(phrase, **common)
        if kind == "set_volume":
            if step.get("muted") is not None:
                return _fast_handle("mute" if step.get("muted") else "unmute", **common)
            if step.get("percent") is not None:
                return _fast_handle(f"set volume to {int(step['percent'])}", **common)
            word = "up" if step.get("direction") == "up" else "down"
            return _fast_handle(f"volume {word} {int(step.get('delta', 10))}", **common)
        if kind == "set_app_volume":
            if step.get("muted") is not None:
                word = "mute" if step.get("muted") else "unmute"
                return _fast_handle(f"{word} {step.get('app')}", **common)
            if step.get("percent") is not None:
                return _fast_handle(f"set {step.get('app')} volume to {int(step['percent'])}", **common)
            verb = "raise" if step.get("direction") == "up" else "lower"
            return _fast_handle(f"{verb} {step.get('app')} volume by {int(step.get('delta', 10))}", **common)
        if kind == "media_key":
            phrase = {
                "play_pause": "play",
                "next": "next track",
                "previous": "previous song",
            }.get(str(step.get("key")), "play")
            return _fast_handle(phrase, **common)
        if kind == "wait":
            seconds = min(float(step.get("seconds", 0) or 0), 120.0)
            sleep_fn(seconds)
            return {"ok": True, "handled": True, "action": "wait", "detail": f"Waited {seconds:g}s."}
        if kind == "run_command":
            command = str(step.get("command", "")).strip()
            if not command:
                return {"ok": False, "handled": True, "action": "run_command", "detail": "Empty command."}
            completed = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
                capture_output=True,
                text=True,
                timeout=120,
                creationflags=_CREATE_NO_WINDOW,
            )
            output = ((completed.stdout or "") + (completed.stderr or "")).strip()
            return {
                "ok": completed.returncode == 0,
                "handled": True,
                "action": "run_command",
                "detail": output[:200] or f"Ran: {command}",
            }
        if kind == "create_document":
            import doc_builder

            outcome = doc_builder.create_from_brief(
                str(step.get("brief") or step.get("title") or ""),
                out_dir=step.get("out_dir"),
            )
            return {
                "ok": bool(outcome.get("ok")),
                "handled": True,
                "action": "create_document",
                "detail": outcome.get("message") or str(outcome.get("path") or ""),
                "path": outcome.get("path"),
            }
        if kind == "screen_click":
            import screen_click

            outcome = screen_click.click_target(
                str(step.get("target", "")),
                confirm=confirm,
                confirmed=confirmed,
                force=bool(step.get("force")),
                in_game=in_game,
                use_vision=step.get("vision") is not False,
            )
            return {
                "ok": bool(outcome.get("ok")),
                "handled": True,
                "action": "screen_click",
                "detail": outcome.get("message", ""),
                "candidate": outcome.get("candidate"),
            }
        if kind == "git_action":
            import git_workflow

            if step.get("action") == "create_repo":
                outcome = git_workflow.create_repo(
                    str(step.get("name", "")), confirm=confirm, confirmed=confirmed
                )
            else:
                repo_path = git_workflow.resolve_repo_path(step.get("path"))
                outcome = (
                    git_workflow.push_changes(repo_path, confirm=confirm, confirmed=confirmed)
                    if repo_path
                    else {"ok": False, "message": "No git repository found to push."}
                )
            return {
                "ok": bool(outcome.get("ok")),
                "handled": True,
                "action": "git_action",
                "detail": outcome.get("message", ""),
            }
        if kind == "jarvis_prompt":
            prompt_text = str(step.get("prompt", "")).strip()
            if prompt_runner is None:
                return {
                    "ok": True,
                    "handled": True,
                    "action": "jarvis_prompt",
                    "detail": f"Deferred prompt: {prompt_text}",
                    "deferred": True,
                }
            answer = prompt_runner(prompt_text)
            return {"ok": True, "handled": True, "action": "jarvis_prompt", "detail": str(answer or "")[:300]}
        return {"ok": False, "handled": True, "action": kind or "unknown", "detail": f"Unknown step type: {kind}"}
    except Exception as exc:
        return {"ok": False, "handled": True, "action": kind, "detail": str(exc)}


def execute_task(
    task_or_name: str | dict[str, Any],
    *,
    path: str | Path | None = None,
    dry_run: bool = False,
    confirm: Callable[[str], bool] | None = None,
    confirmed: bool = False,
    in_game: bool = False,
    force: bool = False,
    prompt_runner: Callable[[str], str] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    task = task_or_name if isinstance(task_or_name, dict) else get_task(str(task_or_name), path=path)
    if not task:
        return {
            "ok": False,
            "dry_run": dry_run,
            "task": None,
            "message": f"No saved task matched {task_or_name!r}.",
            "steps": [],
        }
    name = str(task.get("name") or task_or_name)
    steps = list(task.get("steps") or [])
    # Always recompute from the steps actually about to run: a stale or
    # tampered stored tier/policy must never lower the gate.
    tier = task_tier(steps)
    policy = game_mode_policy(steps)
    result: dict[str, Any] = {
        "ok": False,
        "dry_run": dry_run,
        "task": name,
        "slug": task.get("slug"),
        "tier": tier,
        "game_mode_policy": policy,
        "steps": [],
        "message": "",
    }
    if in_game and policy == "defer" and not force:
        result["deferred"] = True
        result["message"] = "Blocked."
        result["detail"] = "Task deferred in game mode."
        return result

    decision = permissions.classify(
        "run_custom_task",
        details={"tier": tier, "task": name, "steps": len(steps)},
    )
    readback = f"Run saved task {name}? Steps: {'; '.join(_step_summary(s) for s in steps[:6])}."
    prompt = permissions.confirmation_prompt(decision, readback)
    result["prompt"] = prompt
    if tier >= 2:
        if dry_run:
            result["ok"] = True
            result["steps"] = [
                {"index": i, "type": s.get("type"), "ok": True, "detail": f"Would {_step_summary(s)}."}
                for i, s in enumerate(steps)
            ]
            result["message"] = f"Dry run: {prompt} Steps: {'; '.join(_step_summary(s) for s in steps)}."
            return result
        if not permissions.authorize(decision, confirm=confirm, readback=readback, confirmed=confirmed):
            if confirm is None and not confirmed:
                result["needs_confirmation"] = True
                result["message"] = prompt
            else:
                result["message"] = "Cancelled."
            return result
        confirmed = True

    if dry_run:
        result["ok"] = True
        result["steps"] = [
            {"index": i, "type": s.get("type"), "ok": True, "detail": f"Would {_step_summary(s)}."}
            for i, s in enumerate(steps)
        ]
        result["message"] = f"Dry run: task {name}: {'; '.join(_step_summary(s) for s in steps)}."
        return result

    step_results: list[dict[str, Any]] = []
    for index, step in enumerate(steps):
        outcome = _execute_step(
            step,
            confirm=confirm,
            confirmed=confirmed,
            in_game=in_game,
            prompt_runner=prompt_runner,
            sleep_fn=sleep_fn or time.sleep,
        )
        step_results.append({"index": index, "type": step.get("type"), **outcome})
    result["steps"] = step_results
    result["ok"] = all(bool(s.get("ok")) for s in step_results)
    details = "; ".join(str(s.get("detail") or s.get("type")) for s in step_results)
    result["message"] = (f"Task {name} done: {details}" if result["ok"] else f"Task {name} had problems: {details}")[:600]
    return result


def _main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis custom tasks/automations (Phase 2)")
    parser.add_argument("--path", default=None, help="custom_tasks.json path override")
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list")
    p_save = sub.add_parser("save")
    p_save.add_argument("--name", required=True)
    p_save.add_argument("--steps", required=True, help='e.g. "open discord then set volume to 40"')
    p_save.add_argument("--trigger", action="append", default=[])
    p_save.add_argument("--schedule", default=None, help='e.g. "every day at 9 am"')
    p_run = sub.add_parser("run")
    p_run.add_argument("name")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--yes", action="store_true")
    p_del = sub.add_parser("delete")
    p_del.add_argument("name")
    p_del.add_argument("--yes", action="store_true")
    p_del.add_argument("--dry-run", action="store_true")

    args = parser.parse_args()

    def emit(payload: dict[str, Any], text: str) -> int:
        if args.json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(text)
        return 0 if payload.get("ok", True) else 1

    if args.command == "list":
        tasks = list_tasks(args.path)
        text = (
            "No saved tasks."
            if not tasks
            else "Saved tasks: " + "; ".join(describe_task(t) for t in tasks) + "."
        )
        return emit({"ok": True, "tasks": tasks}, text)
    if args.command == "save":
        try:
            task = save_task(
                args.name,
                steps_text=args.steps,
                trigger_phrases=args.trigger or None,
                schedule=args.schedule,
                path=args.path,
            )
        except Exception as exc:
            return emit({"ok": False, "error": str(exc)}, f"Could not save task: {exc}")
        return emit({"ok": True, "task": task}, f"Saved task {task['name']}: {describe_task(task)}")
    if args.command == "run":
        result = execute_task(args.name, path=args.path, dry_run=args.dry_run, confirmed=args.yes)
        return emit(result, result.get("message", ""))
    if args.command == "delete":
        task = get_task(args.name, path=args.path)
        if not task:
            return emit({"ok": False}, f"No saved task matched {args.name!r}.")
        prompt = f"Delete saved task {task.get('name')}? Say yes to delete it."
        if args.dry_run:
            return emit({"ok": True, "dry_run": True, "prompt": prompt}, f"Dry run: {prompt}")
        if not args.yes:
            return emit({"ok": False, "needs_confirmation": True, "prompt": prompt}, prompt)
        removed = delete_task(args.name, path=args.path)
        return emit({"ok": removed is not None}, f"Deleted task {removed.get('name') if removed else args.name}.")
    return 2


if __name__ == "__main__":
    raise SystemExit(_main())
