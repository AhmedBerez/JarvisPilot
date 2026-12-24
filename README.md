# Jarvis Pilot

<p align="center">
  <img src="docs/assets/banner.png" alt="Jarvis Pilot - local-first voice assistant for Windows" width="820">
</p>

<p align="center">
  <a href="LICENSE"><img alt="License: Apache 2.0" src="https://img.shields.io/badge/License-Apache_2.0-blue.svg"></a>
  <img alt="Platform: Windows 10/11 x64" src="https://img.shields.io/badge/Platform-Windows%2010%2F11%20x64-0078D4.svg">
  <img alt="Local-first" src="https://img.shields.io/badge/Local--first-Ollama-3CB371.svg">
  <img alt="Tests: 323 app + 12 installer" src="https://img.shields.io/badge/tests-323%20app%20%2B%2012%20installer-brightgreen.svg">
</p>

**Jarvis Pilot** is an open-source, local-first, always-on voice assistant for
Windows 10/11 x64. Say *"Hey Jarvis"*, then talk: open apps, control media and
volume, click buttons on screen, create documents, run saved tasks, and shut the
PC down - all on your own machine.

**No account. No telemetry. No API keys required.** Optional bring-your-own
OpenAI-compatible API/model and cloud fallback are off by default.

---

## Contents

- [Features](#features)
- [Requirements](#requirements)
- [Install](#install)
- [First commands](#first-commands)
- [Bring your own API and model](#bring-your-own-api-and-model)
- [Optional cloud fallback](#optional-cloud-fallback)
- [How it works](#how-it-works)
- [Configuration](#configuration)
- [Privacy and security](#privacy-and-security)
- [Troubleshooting](#troubleshooting)
- [Development](#development)
- [Contributing](#contributing)
- [License](#license)
- [Credits](#credits)

## Features

- **"Hey Jarvis" wake word** - openWakeWord, running on-device.
  **Customizable:** choose from built-in presets (Hey Jarvis, Alexa, Hey
  Mycroft, Hey Rhasspy) or point to your own openWakeWord model file for a
  custom phrase.
- **100% local language models** - [Ollama](https://ollama.com) with a
  two-model router:
  - `qwen3.5:2b` for everyday chat, tools, and screen vision (fast, ~2 GB VRAM)
  - `qwen3.5:9b` for hard reasoning and long tasks (~6 GB VRAM), loaded only
    when needed
- **Bring your own API and model (optional)** - connect any OpenAI-compatible
  chat completions API from Settings, with a write-only API key stored in a
  private local file. Works with OpenAI, Groq, DeepSeek, OpenRouter,
  Together AI, LM Studio, vLLM, and other compatible providers.
- **Optional cloud fallback (off by default)** - add your own Gemini and/or
  OpenRouter keys and opt in to the dormant cloud chain if local models are
  not enough.
- **Fast PC controls** - media keys, volume, mute, answer/hang up, and
  wake-gated good night on a sub-30 ms regex path (no LLM, no VRAM).
- **Screen clicking** - finds buttons by name across two monitors using UI
  Automation, OCR, and a local vision model; verifies the target window and
  never clicks a covering window.
- **Permission tiers** - auto-approved, verbal confirmation, and strict
  double confirmation for destructive actions.
- **Game Mode** - detects games, blocks heavy model loads, unloads VRAM, and
  keeps media/volume controls working.
- **Tasks and documents** - save voice macros, schedule them, and generate
  `.pptx` / `.docx` / `.xlsx` files in the background.
- **App-style installer** - detects your GPU, recommends a model setup,
  installs everything, creates Start Menu / desktop / startup shortcuts, and
  registers an uninstaller in Windows *Installed apps*.
- **Native Windows Settings app** - one Tkinter desktop app (no browser panel)
  to configure everything: wake word, assistant name and personality,
  microphone sensitivity, voice (male/female filter), access switches,
  models, custom API/model, cloud tiers, startup, and integrations.
- **Assistant identity** - choose a name (default "Jarvis") and a personality
  preset (Professional, Friendly, Concise, Witty, Mentor, or Custom
  instructions) that shapes how it speaks.
- **Access switches** - seven capability toggles (Shell, Files, Apps, Screen,
  Web, Power, Integrations) that hide tools from the AI and block matching
  voice commands.
- **Integrations** - Spotify (search/play/pause/next/prev/volume/now-playing
  via Web API, OAuth PKCE, Client ID only), Discord (mute/deafen via local
  hotkeys out of the box, plus optional full control with your own Discord
  Developer app: state-aware RPC for voice channels, exact mute/deafen, volume,
  push-to-talk, camera, screenshare and soundboard, plus bot actions for
  messages, invites and channels), Coding IDEs (open projects in VS Code,
  Cursor, IntelliJ, PyCharm, Android Studio, Notepad++, or a custom IDE).

## Requirements

| | |
| --- | --- |
| OS | Windows 10 or 11, x64 |
| RAM | 8 GB minimum, 16 GB recommended |
| GPU | Optional NVIDIA GPU. CPU-only works, just slower. |
| Disk | ~10 GB (single model) or ~17 GB (dual model), including Python packages |
| Audio | A microphone and speakers/headphones |

No admin rights are required for the default install: Python, uv, Ollama, and
Jarvis all install per-user.

## Install

### From GitHub

1. Clone the repository or download the source ZIP:

   ```powershell
   git clone https://github.com/AhmedBerez/JarvisPilot.git
   cd JarvisPilot
   ```

2. Double-click **`Install Jarvis.cmd`** (or run `.\Install Jarvis.cmd`).
3. The installer:
   - installs **uv** and **Ollama** if missing,
   - installs Python 3.13 and the pinned OpenJarvis base + Jarvis Pilot
     patches,
   - detects your GPU and asks about the model setup (12 GB+ VRAM only),
   - downloads the selected models and speech assets,
   - runs self-tests and creates shortcuts.
4. Say **"Hey Jarvis"**.

The repository is source-only: no compiled binaries or vendored upstream
trees are committed. `dist/` and private key material are git-ignored.

### Windows permissions and SmartScreen

The installer runs per-user and does not need administrator rights. The
compiled `JarvisPilotSetup.exe` launcher embeds an `asInvoker` manifest so
Windows does not auto-elevate it, the `.cmd`/launcher entry points use
`-ExecutionPolicy Bypass`, and `setup.ps1` clears the Mark-of-the-Web flag
from the repository scripts after launch so child scripts are not blocked.
Source downloads are still unsigned, so SmartScreen may show **Windows
protected your PC**: click **More info -> Run anyway**. A local self-signed
build also warns as an unknown publisher on other PCs; removing SmartScreen
warnings requires a CA-issued code-signing certificate and reputation (see
[docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md)).

### Check first (no changes)

```powershell
.\Install Jarvis.cmd -Check
```

or:

```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Check
```

### Installer options

| Option | Meaning |
| --- | --- |
| `-Check` | Print detected hardware and the recommendation, then exit |
| `-Models single` / `-Models dual` | Force a model setup |
| `-Yes` | Accept recommendations without prompting |
| `-NoAutostart` | Do not start Jarvis with Windows |
| `-NoShortcuts` | Do not create shortcuts |
| `-SkipModels` | Do not download Ollama models |
| `-SkipTests` | Skip the post-install self-tests |
| `-FullTests` | Run all 323 app tests instead of the fast subset (80 tests) |
| `-Root D:\Jarvis` | Install somewhere other than `%LOCALAPPDATA%\Jarvis` |

### Signed releases (optional)

`Install Jarvis.cmd` is a plain batch launcher and cannot carry an
Authenticode signature. To build and sign a release copy, use a trusted
code-signing certificate in `Cert:\CurrentUser\My`:

```powershell
# Trusted certificate already installed (SHA-1 thumbprint)
.\installer\sign-release.ps1 -Thumbprint 0123456789ABCDEF0123456789ABCDEF01234567

# Or import a PFX (the password is prompted as a SecureString)
.\installer\sign-release.ps1 -PfxPath .\certs\release.pfx -PfxPassword $secure

# Local development only: non-exportable self-signed certificate
.\installer\sign-release.ps1 -CreateSelfSigned
```

The script stages a clean copy in `dist\JarvisPilot`, compiles the native
`JarvisPilotSetup.exe` launcher from `installer\launcher\JarvisPilotSetup.cs`,
then SHA-256 Authenticode-signs the launcher and every `.ps1` with a DigiCert
timestamp (`-TimestampServer` overrides it). It verifies every signature and
signer thumbprint before reporting success. Source files are never modified;
`dist\`, `*.pfx`, and other private key files are git-ignored.

Use `dist\JarvisPilot\JarvisPilotSetup.exe` for a signed launch. A
self-signed certificate proves local integrity only: Windows reports
`UnknownError` on other PCs because its root is not trusted, and SmartScreen
still shows an unknown publisher. Building SmartScreen reputation requires a
real CA-issued code-signing certificate (or cloud signing service).

### Model selection

The installer reads the GPU's VRAM (via `nvidia-smi`) and picks a sensible
default:

| Detected GPU | Default | Choice |
| --- | --- | --- |
| No NVIDIA GPU, or under 4 GB VRAM | Single `qwen3.5:2b` (CPU) | - |
| 4-7 GB VRAM | **Single qwen3.5:4b** | -Models single/dual/custom |
| 8-11 GB VRAM | Single `qwen3.5:2b` | Dual available with `-Models dual` or single |
| 12 GB+ VRAM | **Asks** | Dual `2b + 9b` (recommended) or single `2b` |

If system RAM is below 12 GB, the installer recommends single even on a large
GPU. The 2B model handles vision either way; the 9B model is text-only and is
used only for hard tasks.

## First commands

Say **"Hey Jarvis"**, then within five seconds:

```text
next track / pause / previous song
volume 40 / volume up 10 / mute
lower discord volume by 20
open Discord
close WhatsApp
press the Deafen button on Discord
create a presentation about the Moon
save a task called Movie Night that opens Discord then sets volume to 40
movie night
list my tasks
use big model          # next hard tasks use qwen3.5:9b
fast mode              # back to qwen3.5:2b
go local               # skip every remote provider, including your custom API
online mode            # re-enable configured remote providers
good night             # speaks first, then schedules shutdown
cancel                 # abort a pending good night

# Spotify (enable in Settings > Integrations, then Connect)
play Boiling Point on Spotify
pause Spotify
next song on Spotify
what's playing on Spotify
volume 60 on Spotify

# Discord voice (enable and set hotkeys in Settings > Integrations)
mute Discord
unmute Discord
deafen on Discord
undeafen on Discord

# Discord full control (optional; connect your own Discord Developer app)
join the Lounge voice channel in My Server on Discord
leave the Discord voice call
set Discord call volume to 75%
set Discord microphone volume to 60%
push to talk in Discord / release push to talk
toggle my camera in Discord
toggle screenshare in Discord
play airhorn on the Discord soundboard
discord status

# Discord bot actions (optional; enable the bot and invite it to a server)
send a message to general on Discord saying Hello everyone
read the last 10 messages from general on Discord
list Discord servers
list Discord channels in My Server
create a Discord invite for general
delete my last message in general on Discord
create a text channel called events in My Server

# Coding projects (enable in Settings > Integrations)
open project MyProject
open project MyProject in IntelliJ
open workspace in VS Code
```

A bare *"good night"* without a wake session is ignored. Destructive actions
require confirmation; deleting files and destructive buttons require two.

## Bring your own API and model

Jarvis Pilot works fully locally with Ollama by default. If you prefer your own
OpenAI-compatible endpoint, open **Settings -> Models -> Custom API & model**
and fill in:

| Field | What to enter |
| --- | --- |
| **Use my custom API & model** | Turns this provider on. Off by default. |
| **API base URL** | Your provider's base URL, for example `https://api.openai.com/v1`, `https://api.groq.com/openai/v1`, `https://api.deepseek.com/v1`, `https://openrouter.ai/api/v1`, or `http://localhost:1234/v1` for a local server. A full `/chat/completions` URL also works. |
| **Model name** | The exact model ID your provider expects, for example `gpt-4o-mini`, `deepseek-chat`, `llama-3.3-70b-versatile`, or `qwen2.5:7b`. |
| **API key (optional)** | Stored privately on save. Leave blank to keep an already-saved key. Not required for local servers without authentication. |

Click **Save**. The Models page summary shows a **Custom API key: saved
privately** status; the key itself is never shown again. Use **Clear key** to
delete the stored key file.

### How routing works

- When **Use my custom API & model** is on, Jarvis tries your API **first** for
  chat and tool requests, even if the built-in cloud tiers are off.
- If your API fails (timeout, connection error, HTTP error, invalid response),
  Jarvis falls back to the local Ollama models; with **Enable cloud tiers** also
  switched on, Gemini and then OpenRouter are tried before local.
- Failures put the custom provider in a 60-second cooldown before it is retried.
- **Local-only mode** (`go local` or the local-only setting) wins over
  everything remote: your custom API and built-in cloud tiers are both skipped
  until you switch back online.
- The custom request uses a 20-second timeout and standard OpenAI
  `/chat/completions` JSON (`model`, `messages`, optional `tools`,
  `max_tokens`, `temperature`, `stream: false`). If an API key is present it is
  sent as `Authorization: Bearer <key>`.

### Validation and storage

- Base URLs must use `https://`. Plain `http://` is accepted only for
  `localhost`, `127.0.0.1`, and `[::1]`. Usernames, passwords, query strings,
  and fragments in the URL are rejected.
- Model names are 1-120 characters: letters, digits, and `. _ : / @ + -`,
  starting with a letter or digit.
- The API key is single-line, up to 1024 characters.
- Non-secret settings live in `%USERPROFILE%\.openjarvis\integrations.json`.
  The API key is written atomically to
  `%USERPROFILE%\.openjarvis\custom_api_key.json` with owner-only permissions.
  It is never written to `integrations.json`, logs, diagnostics, or spoken
  replies.
- When this provider is enabled, chat text, tool definitions/results, and any
  attached image data for vision requests are sent to the endpoint you
  configured. Your provider's terms and privacy policy apply.

### Environment overrides

Settings writes the non-secret custom fields to `integrations.json`. For
advanced or scripted setups, these variables override the saved values:

| Variable | Meaning |
| --- | --- |
| `JARVIS_CUSTOM_API_ENABLED` | `1`/`true`/`yes` or `0`/`false`/`no` |
| `JARVIS_CUSTOM_API_BASE_URL` | Override the base URL |
| `JARVIS_CUSTOM_API_MODEL` | Override the model name |
| `JARVIS_CUSTOM_API_KEY` | Override the API key (also read from `.env`) |

`GET http://127.0.0.1:11435/health` and `/v1/models` report whether the custom
provider is enabled/configured and list its model when active; no secret values
are ever returned.

## Optional cloud fallback

Built-in cloud tiers stay **off by default**. If you opt in with
`JARVIS_CLOUD_TIERS=1` (the **Enable cloud tiers** toggle in Settings) and
provide your own keys, Jarvis can also try:

1. **Your custom API**, when switched on (tried first).
2. **Gemini** (`gemini-3.8-flash`) with `GEMINI_API_KEY`.
3. **OpenRouter** (`google/gemma-4-31b-it:free`) with `OPENROUTER_API_KEY`.
4. **Local Ollama** models.

Gemini and OpenRouter keys are read from Windows user environment variables or
`%USERPROFILE%\.openjarvis\.env` (or `$JARVIS_ENV_FILE`). They are never
logged, returned over HTTP, or spoken. With cloud tiers disabled, Jarvis makes
no internet chat probes and routes locally.

## How it works

```text
microphone
   |
   v
openWakeWord ("hey_jarvis")  ->  listener (idle, ~0 VRAM)
   |
   v
worker: Whisper STT -> fast_actions (regex, <30 ms) -> reply / TTS
   |                                   |
   |                                   +-> media, volume, calls, good night
   v
llm_router (127.0.0.1:11435)
   |            \
   |             +-> qwen3.5:9b  (hard tasks, unloaded after 60 s)
   +-> qwen3.5:2b (chat, tools, vision)
   |             ^
   |             |
   |   optional: custom API -> Gemini -> OpenRouter (when enabled)
   v
   tools: apps, screen_click, documents, tasks, git, browser
```

- The **listener** stays idle with only the wake model loaded.
- The **worker** starts on the wake word, records until silence, transcribes
  locally, and exits after five idle minutes.
- The **router** is an OpenAI-compatible endpoint pointed at by OpenJarvis;
  it keeps one local model loaded at a time, unloads models in Game Mode, and
  supports optional custom/cloud providers ahead of the local fallback.
- **Screen clicking** captures monitors DPI-aware, scopes to the named app's
  window, and falls back from UI Automation to icons, crop vision, and OCR.
- The **installer** pins the upstream OpenJarvis commit and applies the
  patches in `overlay/` at install time, so the repository contains no
  compiled binaries or vendored upstream trees.

## Configuration

- Config: `%USERPROFILE%\.openjarvis\config.toml`
- Integrations (no secrets): `%USERPROFILE%\.openjarvis\integrations.json`
- Custom API key (private): `%USERPROFILE%\.openjarvis\custom_api_key.json`
- Spotify tokens (private): `%USERPROFILE%\.openjarvis\spotify_token.json`
- Discord OAuth tokens (private): `%USERPROFILE%\.openjarvis\discord_token.json`
- Discord bot token (private): `%USERPROFILE%\.openjarvis\discord_bot_token.json`
- Discord RPC bridge state (private): `%USERPROFILE%\.openjarvis\discord_rpc_state.json`
- Discord: enabled flag and hotkeys via Settings or the user environment
  variables below; optional full RPC and bot flags are stored in
  `integrations.json` (never tokens)
- State: `%USERPROFILE%\.openjarvis\router_state.json`,
  `screen_apps.json`, `custom_tasks.json`, `scheduler.db`
- Logs: `%LOCALAPPDATA%\Jarvis\wake\jarvis-wake.log`,
  `jarvis-worker.log`, and `%USERPROFILE%\.openjarvis\discord_rpc_service.log`

Useful environment variables:

| Variable | Default | Meaning |
| --- | --- | --- |
| `JARVIS_WORKSPACE` | `%LOCALAPPDATA%\Jarvis\app` | App modules used by the worker |
| `JARVIS_LIGHT_MODEL` | `qwen3.5:2b` | Everyday model |
| `JARVIS_BIG_MODEL` | `qwen3.5:9b` (dual) | Hard-task model |
| `JARVIS_VISION_MODEL` | `qwen3.5:2b` | Screen vision model |
| `JARVIS_INPUT_DEVICE` | system default | Mic index or name |
| `JARVIS_WAKE_THRESHOLD` | `0.35` | Wake sensitivity (0.10-0.90) |
| `JARVIS_MIC_GAIN` | `2.0` | Software pre-amp (1.0-4.0) |
| `JARVIS_CLOUD_TIERS` | unset | `1` enables the dormant Gemini/OpenRouter cloud chain |
| `JARVIS_CUSTOM_API_ENABLED` | unset | `1` overrides the custom API enable flag |
| `JARVIS_CUSTOM_API_BASE_URL` | unset | Overrides the custom API base URL |
| `JARVIS_CUSTOM_API_MODEL` | unset | Overrides the custom API model |
| `JARVIS_CUSTOM_API_KEY` | unset | Custom API key override (never logged) |
| `JARVIS_GOODNIGHT_DRYRUN` | unset | `1` previews shutdown |
| `JARVIS_WORKER_IDLE_SECONDS` | `300` | Worker idle timeout (seconds) |
| `JARVIS_WAKE_MODEL` | `hey_jarvis` | `hey_jarvis`, `alexa`, `hey_mycroft`, `hey_rhasspy`, `custom` |
| `JARVIS_WAKE_PHRASE` | (preset) | Spoken phrase when using custom wake model |
| `JARVIS_WAKE_MODEL_PATH` | unset | Path to custom openWakeWord `.onnx`/`.tflite` |
| `JARVIS_ASSISTANT_NAME` | `Jarvis` | Display name used in replies and prompts |
| `JARVIS_PERSONALITY` | `professional` | `professional`, `friendly`, `concise`, `witty`, `mentor`, `custom` |
| `JARVIS_CUSTOM_INSTRUCTIONS` | unset | Free-form style guide (max 1000 chars) |
| `JARVIS_ACCESS_SHELL` | unset | `0` disables shell/code tools |
| `JARVIS_ACCESS_FILES` | unset | `0` disables file/document tools |
| `JARVIS_ACCESS_APPS` | unset | `0` disables app open/close |
| `JARVIS_ACCESS_SCREEN` | unset | `0` disables screen/browser tools |
| `JARVIS_ACCESS_WEB` | unset | `0` disables web search |
| `JARVIS_ACCESS_POWER` | unset | `0` disables good-night shutdown |
| `JARVIS_ACCESS_INTEGRATIONS` | unset | `0` disables Spotify/Discord/IDE commands |
| `JARVIS_DISCORD_MUTE_HOTKEY` | `ctrl+shift+m` | Override Discord mute toggle (or set in Settings) |
| `JARVIS_DISCORD_DEAFEN_HOTKEY` | `ctrl+shift+d` | Override Discord deafen toggle (or set in Settings) |
| `JARVIS_DISCORD_RPC_PORT` | `11436` | Loopback port for the local Discord RPC bridge |
| `JARVIS_BROWSER_CDP_URL` | unset | Drive an existing browser over CDP |

Cloud tiers (Gemini -> OpenRouter) are **off by default** and require
`JARVIS_CLOUD_TIERS=1` plus your own keys in environment variables or `.env`.
Your custom API/model is separate: switching it on in Settings is enough, no
cloud-tier switch is required. Local mode never probes the internet for chat,
and Jarvis never logs keys.

## Privacy and security

- Voice audio, transcripts, and screen captures stay on the machine while you
  use only the local models.
- No analytics or telemetry, and no account is required.
- **Optional remote providers are explicit.** Nothing is sent to your custom
  API unless you switch it on and configure it. Nothing is sent to
  Gemini/OpenRouter unless cloud tiers are enabled with your keys. Local-only
  mode skips all remote providers.
- The installer downloads only Python packages, Ollama models, and speech
  assets. It verifies the pinned upstream OpenJarvis archive's SHA-256 before
  extracting it, downloads the uv installer to a temp file before running it,
  and checks the Ollama installer's size and Authenticode signature before
  launch.
- Discord hotkey control works locally with no account or token. Full Discord
  RPC and bot actions are optional and off by default; they run only after you
  enter your own Discord Developer app credentials in Settings.
- Jarvis Pilot never asks for your Discord account password or user token and
  does not support self-bots. Full control uses Discord's official local RPC
  socket and a bot token you create in the Discord Developer Portal.
- Spotify, Discord, and custom API secrets are stored in separate private
  files with owner-only permissions, never in `integrations.json`, logs, or
  spoken replies. Token and state files are written atomically (temp file +
  `fsync` + replace).
- `.env` files, keys/certificates, logs, screen captures, and local state are
  git-ignored. Signed release builds (`dist/`) and PFX bundles are git-ignored
  too.
- Screen captures are kept under `%LOCALAPPDATA%\JarvisPilot\screen_captures`
  and pruned automatically. Document generation never overwrites existing
  files without confirmation; model-created code/text defaults to a
  `generated/` subfolder.

To report a security vulnerability, please follow [SECURITY.md](SECURITY.md)
instead of opening a public issue with sensitive details.

## Troubleshooting

See [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) for:

- no wake word / wrong microphone,
- Ollama not starting or models missing,
- slow responses and GPU detection,
- SmartScreen / PowerShell execution policy,
- custom API/model errors, cloud fallback, and API keys,
- Discord RPC/bot setup and errors,
- log locations and clean reinstall.

Quick checks:

```powershell
ollama list
ollama ps
Get-Content "$env:LOCALAPPDATA\Jarvis\wake\jarvis-wake.log" -Tail 30
```

### Custom API quick checks

- **"Custom API key: set" but requests still fail:** confirm the model name
  matches your provider's exact ID and that the base URL ends in `/v1` (or use
  the full `/chat/completions` URL).
- **Authentication errors (401/403):** clear and re-enter the key in
  **Settings -> Models**, then use **Save & Restart Jarvis**. After a failure,
  the custom provider is skipped for 60 seconds before retrying.
- **Local server over `http://`:** only `http://localhost`, `http://127.0.0.1`,
  and `http://[::1]` are accepted. Remote endpoints must use `https://`.
- **Endpoint details:** check `http://127.0.0.1:11435/health`; it shows
  `custom_api.enabled`, `configured`, `key_present`, `key_source`, and `model`
  without exposing the key.

## Development

```text
installer/   spec detection, tier choice, install, signing + uninstall logic
app/         voice modules, branding assets/, and the seven test suites (323 tests)
wake/        listener, worker, and shared wake helpers
overlay/     Apache-2.0 patches applied to the pinned OpenJarvis base
templates/   config and launcher templates
benchmarks/  startup, fast-router, wake-frame and live-idle benchmark script
docs/        troubleshooting, architecture notes, banner + social preview
```

Branding assets live in `app/assets/` (`logo.svg` vector master, `logo.png`,
`logo-72.png`, multi-resolution `jarvis.ico`) and `docs/assets/` (README
banner and 1280x640 GitHub social preview). The icon is used by the Settings
app, Start Menu/Desktop/Startup shortcuts, the Windows Installed apps entry,
and the compiled setup launcher.

Run the tests with the installed virtualenv:

```powershell
$py = "$env:LOCALAPPDATA\Jarvis\.venv\Scripts\python.exe"
Push-Location .\app
& $py -X utf8 -B -m unittest test_phase1 test_phase2 test_phase3 test_phase4 test_phase5 test_settings test_discord_rpc
Pop-Location
& $py -X utf8 -B .\installer\test_installer.py
```

If Jarvis is running while you run the tests, also set
`$env:JARVIS_DISCORD_RPC_PORT = '11439'` (or another free port) for the test
process so offline-bridge tests do not hit the live bridge on 11436.

`settings_app.py --smoke-test` also builds all nine Settings pages, saves, and
reloads them without leaving real changes behind.

The seven app suites currently contain 323 tests; the installer suite has 12.
Custom API/model routing, validation, private key storage, failover, and
cooldowns are covered in `app/test_phase4.py` and `app/test_settings.py`.

### Benchmarks

Run the standalone benchmark script from the repository checkout with the
install virtualenv (or any Python 3.10+ environment with the optional speech
and `psutil` packages):

```powershell
$py = "$env:LOCALAPPDATA\Jarvis\.venv\Scripts\python.exe"
& $py .\benchmarks\bench.py
& $py .\benchmarks\bench.py --with-wake --with-live --idle-seconds 10
& $py .\benchmarks\bench.py --json --output benchmark-report.json
```

It reports cold module imports and router startup, warmed fast-router latency
(mean/p50/p95/p99), optional synthetic 80 ms openWakeWord frame timing, and
optional live idle CPU/RSS of running Jarvis processes via `psutil`. The wake
and live sections are opt-in and skip cleanly when dependencies or processes
are absent; the script never plays audio, touches a microphone, executes
routed commands, or changes Jarvis settings. Reference results on Windows 11,
Python 3.13.5, 12 logical CPUs (yours will vary; ranges span two runs under
light and moderate desktop load):

| Measurement | Reference result |
| --- | --- |
| Cold router startup (`fast_actions` + `task_automator` + first route) | 170-230 ms ready; 265-365 ms subprocess wall |
| Fast router, 3000 warmed mixed calls | 26-44 us mean, ~19-20 us p50, 63-76 us p95 (22k-39k routes/s) |
| Synthetic wake frame (120 x 80 ms, `hey_jarvis`) | 2.6-3.7 ms mean; 40-65 us preprocessing; 21-30x realtime |
| Live idle (10 s, `psutil 7.2.2`, wake + router + Discord bridge processes) | 4.5-6.9% CPU, ~131-132 MB RSS |

The wake frame is dominated by openWakeWord's ONNX inference; the NumPy gain
step is about 1-2% of the frame, and the worker is not resident while idle.

The installer's tier logic, branding assets, icon wiring, launcher manifest and
script-unblock hook are covered by `installer/test_installer.py`.

To update the upstream base, change the commit in `installer/models.json` and
refresh the files in `overlay/`; every patched file carries an Apache-2.0
modification header.

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for the
development setup, test commands, pull-request checklist, and AI-assisted
contribution guidance. In short:

- keep changes local-first and privacy-preserving (no secrets in logs, tests,
  or commits);
- add or update tests for new routing, installer, or click behavior;
- update the overlay's Apache-2.0 modification header and `NOTICE` if you
  change files under `overlay/`.

By contributing, you agree that your contributions are licensed under the
Apache License 2.0 (see [LICENSE](LICENSE)). No separate CLA is required.

## License

Jarvis Pilot is free and open-source software released under the
**[Apache License 2.0](LICENSE)**.

You are free to:

- **Use** Jarvis Pilot for any purpose, including commercial use.
- **Modify** the source and create derivative works.
- **Distribute** copies and modified versions, including in packaged or
  commercial products.

Under the standard Apache-2.0 conditions, you must:

- include a copy of the Apache License 2.0 with any redistribution;
- keep existing copyright, patent, trademark, and attribution notices;
- mark modified files clearly (for example, the modification headers already
  used in `overlay/`); and
- include the relevant attribution notices from [NOTICE](NOTICE), which also
  lists the modified OpenJarvis files.

The full license terms are in [LICENSE](LICENSE). The software is provided
**"AS IS"**, without warranties or conditions of any kind, and the license
includes a patent grant from contributors. This section is a plain-language
summary, not legal advice; the license text controls.

### Attribution and third-party components

- **OpenJarvis** ([github.com/open-jarvis/OpenJarvis](https://github.com/open-jarvis/OpenJarvis))
  is licensed under Apache-2.0. Jarvis Pilot installs a pinned upstream commit
  at setup time rather than vendoring it; files under `overlay/` are modified
  or added versions of OpenJarvis code and keep Apache-2.0 headers. See
  [NOTICE](NOTICE) for the current overlay file list.
- **Optional cloud and custom API providers** (Gemini, OpenRouter, OpenAI,
  Groq, DeepSeek, or any other OpenAI-compatible endpoint you configure) are
  third-party services governed by their own terms and privacy policies. They
  are not bundled with Jarvis Pilot and do not require an account for local
  use.
- **Runtime dependencies** - Ollama, faster-whisper, Kokoro, openWakeWord,
  RapidOCR, and other packages listed in `installer/models.json` - are
  installed from their upstream projects under their own licenses. See the
  upstream projects for details.

## Credits

- Built on [OpenJarvis](https://github.com/open-jarvis/OpenJarvis)
  (Apache-2.0), installed at setup time from a pinned commit.
- Discord control uses Discord's local RPC socket and REST API v10 with your
  own Discord Developer application; no Discord affiliation is implied.
- Local inference via [Ollama](https://ollama.com) and the
  `qwen3.5` model family.
- Speech: [faster-whisper](https://github.com/SYSTRAN/faster-whisper),
  [Kokoro](https://github.com/hexgrad/kokoro),
  [openWakeWord](https://github.com/dscripka/openWakeWord).
- Screen text: [RapidOCR](https://github.com/RapidAI/RapidOCR).

See [LICENSE](LICENSE) and [NOTICE](NOTICE) for the full license and
attribution information.
