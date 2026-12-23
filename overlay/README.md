# OpenJarvis overlay

The installer downloads OpenJarvis at a pinned commit and copies these files
over the checkout before installing it. The repository therefore contains
only the changed files, not a vendored copy of upstream.

- Upstream: <https://github.com/open-jarvis/OpenJarvis>
- Commit: `a626c1b359cbcd989328f96556e0b53f86bd7ae2`
- Version label used at build time: `1.0.5`
- License: Apache-2.0 (see `../LICENSE` and `../NOTICE`)

| File | Change |
| --- | --- |
| `agents/native_react.py` | Cap each tool observation at 4000 characters so long output cannot overflow the 8k context window. |
| `speech/faster_whisper.py` | Enable VAD by default, use `min_silence_duration_ms=300`, greedy decoding (`beam_size=1`), and disable previous-text conditioning for short voice commands. |
| `tools/__init__.py` | Register `open_in_opera`, `open_app`, `create_document`, `screen_click`, and `custom_task`. |
| `tools/browser.py` | Connect to an existing Chromium browser over CDP (`JARVIS_BROWSER_CDP_URL`) and recover when a page was closed. |
| `tools/create_document.py` | New tool: generate `.pptx`, `.docx`, `.xlsx`, or code in the background. |
| `tools/custom_task.py` | New tool: saved tasks through `task_automator.py`. |
| `tools/open_app.py` | New tool: fuzzy app launch with protected-process rules. |
| `tools/open_in_opera.py` | New tool: open a URL in Opera/Opera GX. |
| `tools/screen_click.py` | New tool: bridge to the workspace `screen_click.py`, with the same Game Mode and destructive-click gates. |

Every file starts with a comment naming the modification and the upstream
project. When updating the pinned commit, rebase these files and keep the
headers.

## Why a bridge instead of a copy?

The workspace modules (`screen_click.py`, `task_automator.py`, and friends)
live in the installed app folder and are loaded by the tool wrappers from
`JARVIS_WORKSPACE`. That keeps the OpenJarvis package small and lets the
voice and chat paths share exactly one implementation.
