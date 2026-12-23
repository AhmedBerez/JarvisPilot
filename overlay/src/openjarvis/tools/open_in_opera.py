# Added for Jarvis Pilot (2026) from OpenJarvis
# https://github.com/open-jarvis/OpenJarvis (Apache-2.0).
# Changes: new open_in_opera tool.
"""Open a URL in the user's Opera GX browser (Windows)."""

from __future__ import annotations

import os
import shutil
import subprocess
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.tools._stubs import BaseTool, ToolSpec


def _opera_gx_candidates() -> list[Path]:
    candidates: list[Path] = []
    local_appdata = os.environ.get("LOCALAPPDATA", "")
    program_files = os.environ.get("PROGRAMFILES", "")
    program_files_x86 = os.environ.get("PROGRAMFILES(X86)", "")
    for base, relative in (
        (local_appdata, r"Programs\Opera GX\opera.exe"),
        (program_files, r"Opera GX\opera.exe"),
        (program_files_x86, r"Opera GX\opera.exe"),
    ):
        if base:
            candidates.append(Path(base) / relative)
    which = shutil.which("opera")
    if which:
        candidates.append(Path(which))
    return candidates


def _find_opera_gx() -> Path | None:
    for candidate in _opera_gx_candidates():
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _normalize_url(value: str) -> str | None:
    url = value.strip()
    if not url:
        return None
    if "://" not in url:
        url = f"https://{url}"
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return url


@ToolRegistry.register("open_in_opera")
class OpenInOperaTool(BaseTool):
    """Open a website in the user's Opera GX browser window."""

    tool_id = "open_in_opera"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="open_in_opera",
            description=(
                "Open a website URL in the user's own Opera GX browser window. "
                "Use this whenever the user asks to open, launch, or show a "
                "website in their browser. Accepts a full URL or a domain "
                "such as youtube.com."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": (
                            "Website URL or domain to open, e.g. "
                            "'https://youtube.com' or 'example.com'."
                        ),
                    },
                },
                "required": ["url"],
            },
            category="browser",
            cost_estimate=0.0,
            latency_estimate=0.1,
            requires_confirmation=False,
            timeout_seconds=15.0,
        )

    def execute(self, **params: Any) -> ToolResult:
        url = _normalize_url(str(params.get("url", "")))
        if url is None:
            return ToolResult(
                tool_name="open_in_opera",
                content="Invalid URL. Provide an http(s) URL or domain name.",
                success=False,
            )

        opera = _find_opera_gx()
        if opera is not None:
            try:
                subprocess.Popen(
                    [str(opera), url],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                )
                return ToolResult(
                    tool_name="open_in_opera",
                    content=f"Opened {url} in Opera GX.",
                    success=True,
                )
            except OSError as exc:
                return ToolResult(
                    tool_name="open_in_opera",
                    content=f"Found Opera GX but could not launch it: {exc}",
                    success=False,
                )

        # Opera GX not found: fall back to the Windows default browser.
        try:
            opened = webbrowser.open(url)
        except Exception as exc:  # pragma: no cover - platform dependent
            return ToolResult(
                tool_name="open_in_opera",
                content=f"Could not open a browser: {exc}",
                success=False,
            )
        if not opened:
            return ToolResult(
                tool_name="open_in_opera",
                content="Opera GX was not found and the default browser refused to open.",
                success=False,
            )
        return ToolResult(
            tool_name="open_in_opera",
            content=(
                f"Opera GX was not found; opened {url} in the default browser instead."
            ),
            success=True,
        )


__all__ = ["OpenInOperaTool"]
