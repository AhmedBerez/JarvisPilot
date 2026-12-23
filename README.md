# Jarvis Pilot

<p align="center">
  <img src="docs/assets/banner.png" alt="Jarvis Pilot — local-first voice assistant for Windows" width="820">
</p>

**A fully local, always-on voice assistant for Windows.** Say *"Hey Jarvis"*,
then talk: open apps, control media and volume, click buttons on screen,
create documents, run saved tasks, and shut the PC down — all on your own
machine.

No account. No telemetry. No API keys required.

---

## Features

- **"Hey Jarvis" wake word** — openWakeWord, running on-device. **Customizable:**
  choose from built-in presets (Hey Jarvis, Alexa, Hey Mycroft, Hey Rhasspy)
  or point to your own openWakeWord model file for a custom phrase.
- **100% local language models** — [Ollama](https://ollama.com) with a
  two-model router:
  - `qwen3.5:2b` for everyday chat, tools, and screen vision (fast, ~2 GB VRAM)
  - `qwen3.5:9b` for hard reasoning and long tasks (~6 GB VRAM), loaded only
    when needed
- **Fast PC controls** — media keys, volume, mute, answer/hang up, and
  wake-gated good night on a sub-30 ms regex path (no LLM, no VRAM).
- **Screen clicking** — finds buttons by name across two monitors using UI
  Automation, OCR, and a local vision model; verifies the target window and
  never clicks a covering window.
- **Permission tiers** — auto-approved, verbal confirmation, and strict
  double confirmation for destructive actions.
- **Game Mode** — detects games, blocks heavy model loads, unloads VRAM, and
  keeps media/volume controls working.
- **Tasks and documents** — save voice macros, schedule them, and generate
  `.pptx` / `.docx` / `.xlsx` files in the background.
- **App-style installer** — detects your GPU, recommends a model setup,
  installs everything, creates Start Menu / desktop / startup shortcuts, and
  registers an uninstaller in Windows *Installed apps*.
- **Native Windows Settings app** — one Tkinter desktop app (no browser panel)
  to configure everything: wake word, assistant name and personality,
  microphone sensitivity, voice (male/female filter), access switches,
  models, cloud tiers, startup, and integrations.
- **Assistant identity** — choose a name (default "Jarvis") and a personality
  preset (Professional, Friendly, Concise, Witty, Mentor, or Custom
  instructions) that shapes how it speaks.
- **Access switches** — seven capability toggles (Shell, Files, Apps, Screen,
  Web, Power, Integrations) that hide tools from the AI and block matching
  voice commands.
- **Integrations** — Spotify (search/play/pause/next/prev/volume/now-playing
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

1. Download this folder (or clone the repository).
2. Double-click **`Install Jarvis.cmd`**.
3. The installer:
   - installs **uv** and **Ollama** if missing,
   - installs Python 3.13 and the pinned OpenJarvis base + Jarvis Pilot
     patches,
   - detects your GPU and asks about the model setup (12 GB+ VRAM only),
   - downloads the selected models and speech assets,
   - runs self-tests and creates shortcuts.
4. Say **"Hey Jarvis"**.

### Windows permissions and SmartScreen

The installer runs per-user and does not need administrator rights. The
compiled `JarvisPilotSetup.exe` launcher embeds an `asInvoker` manifest so
Windows does not auto-elevate it, the `.cmd`/launcher entry points use
`-ExecutionPolicy Bypass`, and `setup.ps1` clears the Mark-of-the-Web flag
from the repository scripts after launch so child scripts are not blocked.
Source downloads are still unsigned, so SmartScreen may show **Windows
protected your PC**: click **More info → Run anyway**. A local self-signed
build also warns as an unknown publisher on other PCs; removing SmartScreen
warnings requires a CA-issued code-signing certificate and reputation (see
[Docs/Troubleshooting](docs/TROUBLESHOOTING.md)).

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
| `-FullTests` | Run all 303 app tests instead of the fast subset (80 tests) |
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
| No NVIDIA GPU, or under 4 GB VRAM | Single `qwen3.5:2b` (CPU) | — |
| 4–7 GB VRAM | Single `qwen3.5:2b` | — |
| 8–11 GB VRAM | Single `qwen3.5:2b` | Dual available with `-Models dual` |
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
go local               # keep cloud tiers disabled (default)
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
           |
           v
   tools: apps, screen_click, documents, tasks, git, browser
```

- The **listener** stays idle with only the wake model loaded.
- The **worker** starts on the wake word, records until silence, transcribes
  locally, and exits after five idle minutes.
- The **router** is an OpenAI-compatible endpoint pointed at by OpenJarvis;
  it keeps one model loaded at a time and unloads models in Game Mode.
- **Screen clicking** captures monitors DPI-aware, scopes to the named app's
  window, and falls back from UI Automation to icons, crop vision, and OCR.
- The **installer** pins the upstream OpenJarvis commit and applies the
  patches in `overlay/` at install time, so the repository contains no
  compiled binaries or vendored upstream trees.

## Configuration

- Config: `%USERPROFILE%\.openjarvis\config.toml`
- Integrations (no secrets): `%USERPROFILE%\.openjarvis\integrations.json`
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
| `JARVIS_WAKE_THRESHOLD` | `0.35` | Wake sensitivity (0.10–0.90) |
| `JARVIS_MIC_GAIN` | `2.0` | Software pre-amp (1.0–4.0) |
| `JARVIS_CLOUD_TIERS` | unset | `1` enables the dormant cloud chain |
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

Cloud tiers (Gemini → OpenRouter) are **off by default** and require
`JARVIS_CLOUD_TIERS=1` plus your own keys in environment variables. Jarvis
never logs keys. Local mode never probes the internet for chat.

## Privacy

- Voice audio, transcripts, and screen captures stay on the machine.
- No analytics or telemetry.
- The installer downloads only Python packages, Ollama models, and speech
  assets.
- Discord hotkey control works locally with no account or token. Full Discord
  RPC and bot actions are optional and off by default; they run only after you
  enter your own Discord Developer app credentials in Settings. OAuth and bot
  tokens are stored in separate private files, never in `integrations.json`,
  logs, or spoken replies.
- Jarvis Pilot never asks for your Discord account password or user token and
  does not support self-bots. Full control uses Discord's official local RPC
  socket and a bot token you create in the Discord Developer Portal.
- `.env` files, keys, logs, screen captures, and local state are git-ignored.
  Signed release builds (`dist/`) and PFX key bundles (`*.pfx`) are git-ignored too.
- Token and state files are written atomically with owner-only permissions
  (temp file + fsync + replace), and sensitive values are never logged.
- The installer verifies the pinned upstream archive's SHA-256 before
  extracting it, downloads the uv installer to a temp file before running
  it, and checks the Ollama installer's size and Authenticode signature
  before launch. Screen captures are kept under
  `%LOCALAPPDATA%\JarvisPilot\screen_captures` and pruned automatically.
- Document generation never overwrites existing files without confirmation;
  model-created code/text defaults to a `generated/` subfolder.

## Troubleshooting

See [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) for:

- no wake word / wrong microphone,
- Ollama not starting or models missing,
- slow responses and GPU detection,
- SmartScreen / PowerShell execution policy,
- Discord RPC/bot setup and errors,
- log locations and clean reinstall.

Quick checks:

```powershell
ollama list
ollama ps
Get-Content "$env:LOCALAPPDATA\Jarvis\wake\jarvis-wake.log" -Tail 30
```

## Development

```text
installer/   spec detection, tier choice, install, signing + uninstall logic
app/         voice modules, branding assets/, and the seven test suites (303 tests)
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
& $py -m unittest test_phase1 test_phase2 test_phase3 test_phase4 test_phase5 test_settings test_discord_rpc
Pop-Location
& $py .\installer\test_installer.py
```

If Jarvis is running while you run the tests, also set
`$env:JARVIS_DISCORD_RPC_PORT = '11439'` (or another free port) for the test
process so offline-bridge tests do not hit the live bridge on 11436.

`settings_app.py --smoke-test` also builds all nine Settings pages, saves, and
reloads them without leaving real changes behind.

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

To update the upstream base, change the commit in
`installer/models.json` and refresh the files in `overlay/`; every patched
file carries an Apache-2.0 modification header.

## Credits and license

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

Jarvis Pilot is released under the **Apache License 2.0**. See
[LICENSE](LICENSE) and [NOTICE](NOTICE) for attribution and the list of
modified OpenJarvis files.
