# GitHub Copilot instructions for Jarvis Pilot

Jarvis Pilot is a local-first, always-on voice assistant for Windows 10/11 x64.
It wakes on "Hey Jarvis", transcribes and answers on-device, routes fast PC
commands through a regex fast path, and falls back to local Ollama models
through a local OpenAI-compatible router. There is no required account,
telemetry, or API key, and the cloud tiers stay dormant unless explicitly
enabled.

This file is the repository-wide guide for the GitHub Copilot app, Copilot
coding agent, Copilot CLI, and editor chat. Read `README.md` and
`app/README.md` for the full user and module documentation.

## Architecture at a glance

- `wake/` — always-on listener, per-utterance worker, shared wake helpers.
  The listener runs openWakeWord (`hey_jarvis` by default) with the worker
  exiting after an idle timeout. `jarvis_turn.py` snapshots Game Mode, runs
  the fast router, and only then invokes the LLM agent.
- `app/` — the installed workspace modules and the seven app test suites:
  - `fast_actions.py` — pre-LLM regex router for apps, media, volume, calls,
    good night, Spotify, IDE, and 15 extended Discord intents. The hot path
    uses precompiled regexes, cached app-alias lookups (env/cwd/file stat),
    and a safe Discord keyword prefilter. Keep it fast.
  - `task_automator.py` — saved custom tasks, triggers, schedules. Caches
    config roots and a normalized trigger index invalidated by file stat/save.
  - `llm_router.py` — local router on `127.0.0.1:11435`. Tier 1 is
    `qwen3.5:2b`; Tier 2 is `qwen3.5:9b` for hard tasks. A user-supplied
    OpenAI-compatible custom API/model (Settings → Models) is tried first when
    switched on, ahead of local and cloud. Cloud chain (Gemini → OpenRouter)
    is off unless `JARVIS_CLOUD_TIERS=1`.
  - `permissions.py` — three-tier permission engine and confirmation prompts.
  - `process_manager.py`, `context_guard.py`, `persona.py`,
    `access_control.py` — app/task control, Game Mode, assistant identity,
    and capability switches (`JARVIS_ACCESS_*`).
  - `doc_builder.py`, `screen_click.py`, `git_workflow.py` — background
    document/code generation, dual-monitor UIA/OCR/vision clicking, and
    Git/GitHub helpers with secret scanning.
  - `settings_core.py`, `settings_widgets.py`, `settings_app.py` — native
    Tkinter/ttk Settings app and its persistence/environment layer.
  - `spotify_integration.py`, `ide_integration.py`, `discord_integration.py`,
    `discord_rpc.py`, `discord_rpc_service.py`, `discord_bot.py`,
    `goodnight.ps1` — optional integrations and shutdown helper.
  - `optimizer.py` — idempotent config/env tuning with atomic writes.
  - `assets/` — branding: `logo.svg` vector master, `logo.png` (1024px),
    `logo-72.png` (Settings sidebar) and multi-resolution `jarvis.ico`
    (16–256 px; window, launcher, shortcuts and Installed apps icon).
- `installer/` — Windows installer, tier logic, model/dependency manifest
  (`models.json`), prefetch helper, native C# launcher, signing script, and
  the 8-test installer suite. The installer pins an OpenJarvis commit and
  verifies its archive SHA-256 before extraction.
- `overlay/` — small Apache-2.0 patches applied onto the pinned upstream
  OpenJarvis checkout at install time. The repository deliberately does not
  vendor upstream code or compiled binaries.
- `templates/` — config and startup templates copied by the installer.
- `benchmarks/bench.py` — standalone startup/router/wake-frame/live-idle
  benchmark, with graceful skips for optional dependencies.
- `docs/TROUBLESHOOTING.md` — user-facing diagnostics (wake, Ollama,
  SmartScreen/signing, Discord, logs, clean reinstall).
- `docs/assets/` — README banner (`banner.png`) and the 1280x640 GitHub
  social preview (`social-preview.png`).

## Non-negotiable invariants

Preserve these when changing code unless a task explicitly changes the
product requirement:

- **Local-first by default.** No telemetry, no required account/API key, and
  no network chat probing in local mode. Cloud tiers must remain dormant
  behind `JARVIS_CLOUD_TIERS=1`.
- **Never expose secrets.** Keys, OAuth tokens, bot tokens, `.env` contents,
  and private config must never appear in logs, spoken replies, exceptions,
  test output, or committed files. Secret/token/state writes stay private
  (owner-only ACL where supported, temp file + `fsync` + atomic replace).
- **Permission tiers.** Tier 1 is auto-approved, Tier 2 requires verbal/read-back
  confirmation, Tier 3 requires strict double confirmation. Do not add a path
  that bypasses `permissions.py`, and keep unknown free-form actions at
  Tier 2 or higher. Saved-task tier/Game-Mode policy is recomputed on load.
- **Game Mode.** In Game Mode, heavy models are not loaded and loaded models
  are unloaded; only media/volume/lightweight controls stay available unless
  the user says "force"/"override" for an LLM action. Preserve the guards in
  `jarvis_turn.py`, `llm_router.py`, and `context_guard.py`.
- **Discord rules.** Use the official local RPC IPC and Discord REST v10 with
  the user's own Developer app. Bot actions are optional and off by default.
  Never add self-bot or user-token support, and never ask for a Discord
  password or user token.
- **Access switches.** Capability toggles (`shell`, `files`, `apps`, `screen`,
  `web`, `power`, `integrations`) must both hide tools and block matching
  fast-router intents. Access-control errors fail closed.
- **Installer safety.** Keep SHA-256 verification for the pinned upstream
  archive, reject unsafe archive paths/links, verify the Ollama installer
  signature before launch, and keep writes atomic. All installer subprocesses
  need timeouts. Keep the `asInvoker` launcher manifest (per-user installs
  must not request elevation) and the Mark-of-the-Web cleanup in `setup.ps1`;
  never add automatic trust-store changes or Defender exclusions to suppress
  SmartScreen.
- **Upstream overlay attribution.** Any modified file under
  `overlay/src/openjarvis/` keeps its Apache-2.0 modification header naming
  the changed behavior and upstream project. Update `NOTICE` when the overlay
  file list or changes change. Do not vendor the upstream tree.
- **No committed artifacts.** `.gitignore` must continue to exclude `.env*`,
  keys/certificates (`*.pem`, `*.key`, `*.p12`, `*.pfx`), logs, local state
  (`router_state.json`, `screen_apps.json`, `custom_tasks.json`,
  `scheduler.db`, `history.json`), `dist/`, screen captures, generated
  Office/code documents, and benchmark JSON reports.

## Coding conventions

- Windows-first, Python 3.13. Standard library first; avoid new runtime
  dependencies unless they are necessary and added to `installer/models.json`
  (and install docs/tests updated).
- The Settings app is Tkinter/ttk, stdlib-first, and must keep working with
  `settings_app.py --smoke-test`.
- Prefer small, focused changes that keep the existing module boundaries and
  fallback behavior. Do not remove fallbacks or health checks just to
  simplify code.
- When editing `fast_actions.py` or `task_automator.py`, avoid adding
  per-call filesystem/env probing, uncached regex compilation, or repeated
  parses to the hot path. Keep caches bounded and invalidated by relevant
  environment, cwd, and file stat. Run `fast_actions.py --bench` and compare.
- Do not make speculative wake/audio micro-optimizations. The synthetic
  80 ms frame is dominated by openWakeWord ONNX inference; preprocessing is
  only ~1-2%. Measure before changing the audio path.
- Preserve existing user-visible voice triggers and friendly replies, and
  update `app/README.md` / `CHANGELOG.md` when commands or behavior change.
- Keep comments and docs neutral and public-repository ready: no personal
  paths, machine names, account credentials, or bot framing.
- Branding lives in `app/assets/` and `docs/assets/`. `logo.svg` is the master
  emblem; regenerate `logo.png`, `logo-72.png`, and multi-resolution
  `jarvis.ico` together, and keep the README banner and social preview
  matching. The Settings sidebar, window/launcher icon, Start Menu/Desktop/
  Startup shortcuts, and Installed apps entry should all use `jarvis.ico` /
  `logo-72.png`.

## Testing

Use the installed virtualenv. From the repository root in PowerShell:

```powershell
$py = "$env:LOCALAPPDATA\Jarvis\.venv\Scripts\python.exe"
Push-Location .\app
# Needed when a live Jarvis/Discord bridge is already on port 11436:
$env:JARVIS_DISCORD_RPC_PORT = '11439'
& $py -X utf8 -B -m unittest test_phase1 test_phase2 test_phase3 test_phase4 test_phase5 test_settings test_discord_rpc
& $py -X utf8 -B .\settings_app.py --smoke-test
Pop-Location
& $py -X utf8 -B .\installer\test_installer.py
```

Expected baseline: 323 app tests, 12 installer tests, and a passing Tk smoke
test that builds all nine Settings pages in a temporary folder. Use `-B` to
avoid writing `__pycache__` into the repository. Use temporary files/env
overrides for tests; never touch the user's real settings, tokens, or live
install.

Safety rules for tests and manual checks:

- Never run `goodnight.ps1` without `-DryRun`; never trigger a real shutdown.
- Do not send real Discord messages, create real invites, or use real
  Spotify/Discord credentials in automated checks.
- `git_workflow.py` tests and helpers must not push or create repositories
  without explicit user confirmation.
- Real microphone/wake/voice end-to-end checks and joining a real Discord
  voice channel are manual user checks; do not claim they were verified from
  unit tests or static inspection.

Benchmarks (optional; wake/live sections skip cleanly when unavailable):

```powershell
& $py -X utf8 -B .\benchmarks\bench.py
& $py -X utf8 -B .\benchmarks\bench.py --with-wake --with-live --idle-seconds 10
& $py -X utf8 -B .\app\fast_actions.py --bench
```

## Git, GitHub, and releases

- The project is developed on `main`. For Copilot agent sessions, make changes
  on a branch and open a pull request; never force-push or rewrite shared
  history. The app's GitHub integration pushes branches/PRs for this repo.
- Before committing or pushing, run the secret scan:
  `& $py -X utf8 -B .\app\git_workflow.py scan .` and inspect `git status` to
  confirm only intended files are staged. Never commit `dist/`, certificates,
  PFX files, logs, local state, or generated reports.
- `app/git_workflow.py` exposes the voice/tool workflow for `git status`,
  `scan`, `create`, `push`, and `check`. `create` and `push` are Tier 2 and
  require the exact read-back plus a clean secret scan; force-push is never
  offered there.
- Release signing is handled by `installer/sign-release.ps1` (Windows
  PowerShell). It stages a clean tree in `dist/JarvisPilot`, compiles
  `installer/launcher/JarvisPilotSetup.cs` to `JarvisPilotSetup.exe`,
  SHA-256 Authenticode-signs every `.ps1` and `.exe` with a timestamp, and
  verifies every signature. It supports a trusted certificate thumbprint, a
  PFX (prompted password), or a local non-exportable self-signed development
  certificate. `.cmd` files cannot be Authenticode-signed. A self-signed
  release proves integrity only (`UnknownError` untrusted root on other PCs);
  SmartScreen trust needs a real CA-issued code-signing certificate.
- Never commit certificates, private keys, PFX files, passwords, or signed
  builds. Never modify the certificate store automatically.

## Documentation expectations

- User-visible behavior: update `README.md` (and `app/README.md` for module
  details) and add a bullet under `CHANGELOG.md` → Unreleased.
- New routing/installer/click behavior: add or update tests in the matching
  suite.
- Troubleshooting steps belong in `docs/TROUBLESHOOTING.md`.
- Keep README examples consistent with the actual defaults and environment
  variable names in `app/settings_core.py` and `templates/config.toml`.
