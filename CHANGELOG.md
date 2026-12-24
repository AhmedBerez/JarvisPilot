# Changelog

## Unreleased - security, performance, storage and resource pass

- **Installer integrity and safety**: the pinned OpenJarvis tarball is
  verified against its pinned SHA-256 in `installer/models.json`. Downloads
  stream to a temp file (with fsync) and are verified before replacing the
  target; partial files are removed on failure. Archive extraction rejects
  absolute paths, `..`, links/devices, and oversized archives. The temp
  upstream cache is cleaned up after install. Config, marker, report and
  launcher writes are atomic, and installer subprocesses (tests, optimizer,
  prefetch) have timeouts.
- **Bootstrapper hardening**: `setup.ps1` downloads the uv installer to a
  temp script before running it instead of piping into `Invoke-Expression`.
  The Ollama installer checks minimum size and a valid Authenticode signature
  before launch, and both temp downloads are removed in `finally`.
  `uninstall.ps1` only removes a marker `config_home` after validating it is
  an `openjarvis`-named folder that is not a drive root, home folder, or
  ancestor of home.
- **Private state and config writes**: token/config/state writes use a
  per-file lock, unique temp file, `fsync`, owner-only ACL where supported,
  and atomic replace. `integrations.json` write errors are handled; router
  state and `.env` handling restore permissions after replacement.
- **Permission engine**: unknown free-form text is treated as Tier 2,
  Tier 3 cannot be bypassed by a single `confirmed=True`, access-control
  errors fail closed, and saved task tier/Game-Mode policy is always
  recomputed from the current steps.
- **Tool safety**: document creation allowlists kinds/extensions/base names,
  sends model-generated code/text to `generated/`, and requires confirmation
  before overwriting existing files (numbered siblings by default). Git
  helper validates repo names/paths, bounds git/gh calls with timeouts,
  caches secret scans, and compiles checks in memory. IDE `.cmd`/`.bat`
  launches reject shell metacharacters. Screen-click marks destructive
  queries, keeps captures under `%LOCALAPPDATA%\JarvisPilot\screen_captures`
  with pruning, caches model tags briefly, and bounds vision pulls.
- **Privacy**: transcripts, queries, answers, tool results and fast-action
  details are logged at DEBUG only; INFO logs lengths/counts. Worker history
  writes are atomic and worker timeout handling writes a `done` status.
- **Resources**: GPU metrics back off when NVML/`nvidia-smi` is missing,
  CPU sampling no longer blocks, Discord window scans cache process names,
  model-tag queries are cached, document/vision caches are bounded and
  cleaned up, the wake worker timeout is 900 s, and the optimizer avoids
  duplicate probes.
- **Fast router and task automation hot paths**: precompiled regex helpers,
  combined normalization/deafen patterns, cached app-alias lookup and config
  paths keyed by environment/cwd/file stat, a normalized trigger index
  invalidated by stat/save, and a cheap keyword prefilter before the extended
  Discord matcher. `fast_actions.py --bench` improved from 125.33 ms to
  roughly 50-60 ms per 1000 cold routes; a warmed mixed corpus runs at
  ~26-44 us mean, ~19 us p50, ~63-76 us p95. Output was checked against the
  pre-change router on 6,841 generated/test phrases (no semantic differences).
- **Benchmarks and wake profile**: added `benchmarks/bench.py` for cold
  imports/startup, router latency percentiles, optional synthetic wake-frame
  timing and optional live idle CPU/RAM via `psutil`. Reference 10 s live
  idle samples: ~4.5-6.9% CPU / ~131-132 MB RSS total (wake listener
  ~4.4-5.6% / ~78 MB, router ~26 MB, Discord RPC bridge ~27-28 MB; worker not
  resident). An 80 ms `hey_jarvis` frame averages ~2.6-3.7 ms, with NumPy
  preprocessing only ~40-65 us; openWakeWord ONNX dominates, so no risky
  gain-LUT change was made.
- **Release signing**: added `installer/sign-release.ps1` to stage a clean
  tree into `dist\JarvisPilot`, compile the native `JarvisPilotSetup.exe`
  launcher, SHA-256 Authenticode-sign all `.ps1` and the launcher with
  timestamping, and verify every signature/signer/timestamp. Supports a
  trusted thumbprint, PFX import, or local non-exportable self-signed
  certificate. `.gitignore` now excludes `dist/` and `*.pfx`. A local
  self-signed release verifies integrity locally (`UnknownError` due to
  untrusted root) but still needs a CA-issued certificate for SmartScreen
  trust on other PCs.
- **Branding and app logo**: added the `app/assets/logo.svg` vector master,
  1024px `logo.png`, 72px Settings mark, and a regenerated multi-resolution
  `jarvis.ico` (16-256 px). The Settings sidebar/window icon, setup launcher,
  Start Menu/Desktop/Startup shortcuts, and Windows Installed apps entry now
  use the Jarvis Pilot logo instead of the generic Python icon. Added the
  README banner and 1280x640 GitHub social preview under `docs/assets/`.
  Installer unit tests cover the asset set, shortcut/Installed-apps icon
  wiring, and the icon fallback.
- **Windows install permissions**: the native `JarvisPilotSetup.exe` launcher
  now embeds an `asInvoker` manifest (with DPI and long-path awareness) so
  per-user installs do not trigger UAC installer detection, and `setup.ps1`
  clears Mark-of-the-Web from downloaded repository scripts after launch.
  Added `.gitattributes` so `.cmd` launchers stay CRLF in source archives.
  SmartScreen publisher warnings still require a trusted code-signing
  certificate and reputation; local self-signed builds remain `UnknownError`
  on other PCs. Installer tests assert the manifest and unblock hook.
- **Bring your own API and model (custom provider)**: new optional
  OpenAI-compatible custom provider in Settings → Models → Custom API & model.
  Non-secret fields (`custom_api_enabled`, `custom_api_base_url`,
  `custom_api_model`) live in `integrations.json`; the API key is stored
  privately in owner-only `custom_api_key.json` and never logged, spoken, or
  returned. When switched on, the router tries the custom API first — ahead of
  local Ollama and even before the cloud chain — and falls back to local
  models (or Gemini → OpenRouter when cloud tiers are on) on failure. Custom
  routing works for localhost endpoints without an internet probe and honors
  env overrides `JARVIS_CUSTOM_API_ENABLED` / `BASE_URL` / `MODEL` / `KEY`
  (env → `.env` → private file). Covered by new tests in
  `app/test_phase4.py` (`CustomProviderTests`) and `app/test_settings.py`.
- **Installer custom model selection**: the installer now offers a "Custom"
  model setup option (option 3) in addition to dual/single. Users can enter
  their own Ollama model tags for the light model, optional big model, and
  vision model, and choose single or dual mode. Supported via `-Models custom`
  in `setup.ps1` and `--models custom` in `installer/install.py`.
- **README and open-source presentation**: rewrote README with clearer
  feature, install, custom API/model, cloud fallback, privacy, configuration,
  and troubleshooting sections; added badges and updated test counts
  (323 app + 12 installer). Reviewed LICENSE/NOTICE/CONTRIBUTING for
  public-open-source presentation.
- **GitHub Copilot context**: added `.github/copilot-instructions.md` with
  the architecture map, non-negotiable safety/privacy invariants, test
  commands, Git/GitHub rules, and release-signing notes so the GitHub Copilot
  app and coding agent can work on the whole project consistently.

## 1.0.0 - 2026-12-20

First public release.

- One-click Windows installer with GPU detection and model recommendations:
  - CPU / under 4 GB VRAM: single `qwen3.5:2b`
  - 4-7 GB VRAM: single `qwen3.5:2b`
  - 8-11 GB VRAM: single `qwen3.5:2b` (dual optional)
  - 12 GB+ VRAM: asks between dual `2b + 9b` (recommended) and single `2b`
- Pinned OpenJarvis base plus an Apache-2.0 overlay (native ReAct observation
  cap, Whisper VAD tuning, CDP browser support, five new tools).
- "Hey Jarvis" wake word, local Whisper STT, Kokoro TTS.
- 100% local two-model routing with Game Mode unload/block rules.
- Dual-monitor screen clicking (UIA, icons, crop vision, OCR).
- Fast regex path for media, volume, calls, and wake-gated good night.
- Permission tiers, saved tasks, document generation, Git helper.
- 303 app tests across seven suites plus 8 installer unit tests.
- Start Menu, desktop, and optional startup shortcuts; uninstall entry in
  Windows *Installed apps*.

### Settings & Integrations

- **Native Windows Settings app** (Tkinter + ttk, stdlib-only) with nine pages:
  Overview, Assistant, Wake Word, Voice & Mic, Access, Integrations, Models,
  Behavior, Diagnostics.
- **Assistant identity & personality**: choose name (default "Jarvis") and
  preset (Professional, Friendly, Concise, Witty, Mentor, Custom only with
  free-form instructions up to 1000 chars).
- **Wake word selection**: four built-in openWakeWord presets
  (Hey Jarvis, Alexa, Hey Mycroft, Hey Rhasspy) with one-time download on
  first restart, plus custom model file picker (.onnx/.tflite) with spoken
  phrase field.
- **Voice filter**: male/female/all grouping for the Kokoro voice list; speed
  slider preserved.
- **Access switches** (seven capabilities): Shell, Files, Apps, Screen, Web,
  Power, Integrations — each toggled off hides tools from the AI and blocks
  matching voice commands.
- **Integrations page**:
  - Spotify: OAuth PKCE flow (Client ID only, localhost callback), Web API
    client for search/play/pause/next/prev/volume/now-playing. Tokens stored
    privately in `spotify_token.json` (never displayed).
  - Discord baseline: local mute/deafen via window focus + hotkeys (defaults
    `Ctrl+Shift+M` / `Ctrl+Shift+D`), no bot token needed. Both hotkeys are
    editable in Settings → Integrations (validated and persisted as
    `JARVIS_DISCORD_MUTE_HOTKEY` / `JARVIS_DISCORD_DEAFEN_HOTKEY`).
  - Discord full control (optional, off by default): bring your own Discord
    Developer app (Application ID / Client ID + local RPC authorization with
    OAuth PKCE; no client secret). Discord's `AUTHORIZE` over IPC sends
    `response_type: code` (no `redirect_uri`), and the token exchange names
    `http://127.0.0.1`, which must be the app's first registered redirect URI;
    Public Client is needed for token refresh. A persistent loopback bridge
    (`discord_rpc_service.py`, default `127.0.0.1:11436`, per-run token)
    keeps voice settings alive and enables state-aware mute/deafen, join/leave
    voice channels, call and mic volume, push-to-talk, camera, screenshare,
    soundboard, and connection status. Hotkey mute/deafen remains as fallback.
  - Discord bot actions (optional, off by default): stdlib REST v10 client
    using your own bot token (stored privately in `discord_bot_token.json`) for
    sending and reading channel messages, deleting the bot's last message,
    creating invites and text/voice channels, and listing servers/channels.
    Never uses user tokens or self-bots and cannot change account status,
    control local mute, or read DMs.
  - 15 new Discord fast-action intents under the Integrations access switch,
    dry-run previews, and verbal confirmation for destructive actions (leave
    call, delete message, create channel). OAuth and bot tokens are stored in
    separate private files and redacted from errors and logs.
  - Coding IDEs: auto-detect VS Code, Cursor, IntelliJ, PyCharm, Android Studio,
    Notepad++; custom IDE name/path; projects folder; `open project <name>`
    commands. Detection is case-insensitive for Windows environment variables
    (finds Program Files installs such as IntelliJ and Notepad++).
- **Persona overlay** injected into the OpenJarvis native ReAct agent via
  `overlay/src/openjarvis/agents/persona.py` and a small patch to
  `native_react.py` — stock prompt and custom system prompt remain untouched
  when no identity settings are set.
- **Fast actions** updated with Spotify intents (now-playing, next, prev,
  pause, resume, volume, play), Discord control intents (mute/unmute/deafen/
  undeafen plus the 15 extended RPC/bot intents), and IDE `open_project`
  intent — all gated by the new Access switches.
- **Spotify now-playing regex** fixed for "what song is playing on spotify".
- **Settings app smoke test** exercises all nine pages, saves, validates
  reload, and checks Discord RPC/bot integration fields and private token
  files.
- **Installer** adds Start Menu `Settings.lnk` launching the settings app;
  `-FullTests` runs all 303 app tests (fast subset: 80).
- **Uninstaller** removes all `JARVIS_*` environment variables and integration
  state files, and stops the Discord RPC bridge.
- **Documentation** updated: README, TROUBLESHOOTING with new sections for
  wake word, access, integrations, and Discord RPC/bot setup and errors.
