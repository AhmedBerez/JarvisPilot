"""Assistant identity and personality presets for Jarvis Pilot.

The settings app stores the chosen values in per-user environment variables
(``JARVIS_ASSISTANT_NAME``, ``JARVIS_PERSONALITY`` and
``JARVIS_CUSTOM_INSTRUCTIONS``).  The voice agent's system prompt reads them
through :func:`env_persona_block`, so a change applies on the next listener
restart with no edits to upstream prompt files.

Standard library only and free of side effects, so this module can be imported
by the settings app, the wake worker, and the OpenJarvis agent overlay.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Mapping

DEFAULT_NAME = "Jarvis"
DEFAULT_PERSONALITY = "professional"
MAX_NAME_LENGTH = 32
MAX_INSTRUCTIONS_LENGTH = 1000

ENV_ASSISTANT_NAME = "JARVIS_ASSISTANT_NAME"
ENV_PERSONALITY = "JARVIS_PERSONALITY"
ENV_CUSTOM_INSTRUCTIONS = "JARVIS_CUSTOM_INSTRUCTIONS"


@dataclass(frozen=True)
class Personality:
    id: str
    label: str
    description: str
    prompt: str


PERSONALITIES: tuple[Personality, ...] = (
    Personality(
        "professional",
        "Professional",
        "Calm, capable and efficient with a subtle dry wit.",
        "Be calm, capable and efficient, with a subtle dry wit. Be respectful "
        "and never sycophantic. Get to the point.",
    ),
    Personality(
        "friendly",
        "Friendly",
        "Warm, upbeat and encouraging, like a supportive friend.",
        "Be warm, upbeat and encouraging. Speak like a supportive friend while "
        "staying clear and genuinely helpful.",
    ),
    Personality(
        "concise",
        "Concise",
        "Brief and direct: answer first, minimal filler.",
        "Be brief and direct. Answer first, use short sentences and avoid "
        "filler, repetition and unnecessary detail.",
    ),
    Personality(
        "witty",
        "Witty",
        "Playful and sharp with light humour and clever asides.",
        "Be playful and sharp, with light humour and clever asides that never "
        "come at the user's expense. Stay useful first.",
    ),
    Personality(
        "mentor",
        "Mentor",
        "Patient and thoughtful; explains the why in clear steps.",
        "Be patient and thoughtful. Explain the reasoning behind your advice, "
        "break hard ideas into clear steps and encourage good decisions.",
    ),
    Personality(
        "custom",
        "Custom only",
        "Use only the custom instructions you write below.",
        "Follow the custom personality instructions below as the primary style "
        "guide, while remaining helpful and safe.",
    ),
)

PERSONALITY_IDS: tuple[str, ...] = tuple(item.id for item in PERSONALITIES)
PERSONALITY_BY_ID: dict[str, Personality] = {item.id: item for item in PERSONALITIES}


def personality(personality_id: str) -> Personality:
    """Return the preset for ``personality_id`` (falls back to the default)."""
    return PERSONALITY_BY_ID.get(str(personality_id or "").strip(), PERSONALITY_BY_ID[DEFAULT_PERSONALITY])


def clean_name(value: str | None) -> str:
    """Collapse whitespace around a display name, keeping internal spaces."""
    return re.sub(r"\s+", " ", str(value or "")).strip()


def clean_instructions(value: str | None) -> str:
    """Normalise line endings and surrounding whitespace in custom instructions."""
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    return text.strip()


def name_error(value: str | None) -> str | None:
    """Return a human-readable problem with an assistant name, or None."""
    name = clean_name(value)
    if not name:
        return "Assistant name cannot be empty."
    if len(name) > MAX_NAME_LENGTH:
        return f"Assistant name must be {MAX_NAME_LENGTH} characters or fewer."
    if not name[0].isalnum():
        return "Assistant name must start with a letter or number."
    allowed_punctuation = set(" ._-'’!")
    if any(not (ch.isalnum() or ch in allowed_punctuation) for ch in name):
        return "Assistant name can only use letters, numbers, spaces and . _ - ' !"
    return None


def instructions_error(value: str | None) -> str | None:
    """Return a human-readable problem with custom instructions, or None."""
    text = clean_instructions(value)
    if len(text) > MAX_INSTRUCTIONS_LENGTH:
        return (
            f"Custom instructions must be {MAX_INSTRUCTIONS_LENGTH} characters or fewer "
            f"(currently {len(text)})."
        )
    if any(ord(ch) < 32 and ch not in "\n\t" for ch in text):
        return "Custom instructions contain unsupported control characters."
    return None


def persona_block(
    name: str | None = None,
    personality_id: str | None = None,
    custom_instructions: str | None = None,
) -> str:
    """Compose the marked prompt block appended to the agent's system prompt."""
    display_name = clean_name(name) or DEFAULT_NAME
    preset = personality(personality_id or DEFAULT_PERSONALITY)
    custom = clean_instructions(custom_instructions)
    lines = [
        "## Assistant identity and personality",
        f"Your name is {display_name}. When speaking, refer to yourself as "
        f"{display_name} when it is natural, and always answer to that name.",
        f"Personality style: {preset.prompt}",
    ]
    if custom:
        lines.append("Custom instructions from the user (follow these while staying safe):")
        lines.append(custom)
    return "\n".join(lines)


def env_persona_block(environ: Mapping[str, str] | None = None) -> str:
    """Build the persona block from environment overrides, or ``""`` if none.

    When no identity settings are present the upstream prompt is left untouched,
    preserving the stock Jarvis behaviour and the user's existing custom prompt.
    """
    env = os.environ if environ is None else environ
    raw_name = str(env.get(ENV_ASSISTANT_NAME, "") or "").strip()
    raw_personality = str(env.get(ENV_PERSONALITY, "") or "").strip()
    raw_custom = clean_instructions(env.get(ENV_CUSTOM_INSTRUCTIONS, ""))
    if not (raw_name or raw_personality or raw_custom):
        return ""
    name = clean_name(raw_name) or DEFAULT_NAME
    if name_error(name):
        name = DEFAULT_NAME
    personality_id = raw_personality if raw_personality in PERSONALITY_BY_ID else DEFAULT_PERSONALITY
    if instructions_error(raw_custom):
        raw_custom = raw_custom[:MAX_INSTRUCTIONS_LENGTH]
    return persona_block(name, personality_id, raw_custom)


__all__ = [
    "DEFAULT_NAME",
    "DEFAULT_PERSONALITY",
    "ENV_ASSISTANT_NAME",
    "ENV_PERSONALITY",
    "ENV_CUSTOM_INSTRUCTIONS",
    "MAX_INSTRUCTIONS_LENGTH",
    "MAX_NAME_LENGTH",
    "PERSONALITIES",
    "PERSONALITY_BY_ID",
    "PERSONALITY_IDS",
    "Personality",
    "clean_instructions",
    "clean_name",
    "env_persona_block",
    "instructions_error",
    "name_error",
    "persona_block",
    "personality",
]
