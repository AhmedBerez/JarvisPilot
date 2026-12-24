# Jarvis Pilot - app modules

Always-on local voice assistant modules for Windows 10/11 x64. Tested on an
NVIDIA RTX 3060 12 GB; the installer adapts to the detected GPU (including
CPU-only machines).

## Files

| File | Purpose |
| --- | --- |
| `optimizer.py` | Idempotent config/env tuning: 8k context, 512 max tokens, 6 turns, one Ollama model, 10 min keep-alive, VAD and prompt checks. Backs up `config.toml`. |
| `context_guard.py` | Game Mode snapshot: `in_game`, `active_app`, CPU, RAM, GPU utilization and VRAM. Also unloads Ollama models. |
| `fast_actions.py` | Pre-LLM router: open/close apps, media keys, master/per-app volume, mute, answer/hang up, wake-gated good night, cancel shutdown, Spotify/IDE/Discord commands (15 extended Discord intents: voice channels, call/mic volume, push-to-talk, camera, screen share, soundboard, messages, invites, channel management). Precompiled regexes, cached app-alias lookup, and a safe Discord hint prefilter keep the hot path fast. |
| `persona.py` | Assistant identity and personality presets (`JARVIS_ASSISTANT_NAME`, `JARVIS_PERSONALITY`, `JARVIS_CUSTOM_INSTRUCTIONS`); prompt block is empty when unset so stock behavior is unchanged. |
| `access_control.py` | Settings → Access capability switches (`shell`, `files`, `apps`, `screen`, `web`, `power`, `integrations`) mapped to `JARVIS_ACCESS_*`; absent means enabled. |
| `settings_core.py` | Settings model, validation and persistence: per-user environment variables (`HKCU\Environment`), comment-preserving `config.toml` edits with timestamped backups, `integrations.json`, private Spotify/Discord/IDE state, Startup shortcut, service control. |
| `settings_widgets.py` | Reusable Tkinter/ttk widgets and styling for the settings app. |
| `settings_app.py` | Native Windows desktop settings app (Tkinter + ttk, stdlib only): nine pages (Overview, Assistant, Wake Word, Voice & Mic, Access, Integrations, Models, Behavior, Diagnostics); `--smoke-test` builds, saves and reloads every page. |
| `spotify_integration.py` | Spotify Web API client with OAuth Authorization Code + PKCE (Client ID only, localhost callback `http://127.0.0.1:8888/callback`); tokens live in `spotify_token.json`. |
| `discord_integration.py` | Discord config, hotkey mute/deafen fallback, RPC OAuth PKCE connect/disconnect, state-aware voice/call controls, bot wrappers (messages, channels, invites), friendly error mapping. |
| `discord_rpc.py` | Standard-library Discord local RPC IPC client: named-pipe/socket transports, framing, AUTHORIZE/AUTHENTICATE/SUBSCRIBE and command helpers. |
| `discord_rpc_service.py` | Background Discord RPC bridge (`pythonw discord_rpc_service.py --serve`): one persistent RPC connection + state cache, token refresh, loopback HTTP API on `127.0.0.1:11436` protected by `X-Jarvis-Token`; CLI `--serve` / `--status` / `--stop`. |
| `discord_bot.py` | Standard-library Discord REST v10 bot client (send/read/delete messages, channels, invites, servers), `/users/@me` check, invite URL (permissions 76817), private `discord_bot_token.json` helpers. |
| `ide_integration.py` | Detects VS Code, Cursor, IntelliJ IDEA, PyCharm, Android Studio, Notepad++ or a custom IDE and opens workspace/project folders. |
| `goodnight.ps1` | Gracefully closes windowed apps, waits 5 s, schedules `shutdown /s /t 10`; `-Cancel` runs `shutdown /a`; `-DryRun` previews both. |
| `permissions.py` | Phase 2 three-tier engine: Tier 1 auto-approved, Tier 2 verbal confirmation with exact-target read-back, Tier 3 strict double confirmation. |
| `process_manager.py` | Phase 2 smart app/task control: fuzzy exe/title/frozen matching, hardcoded protected-process blocklist, graceful close first, force-kill only when requested/unresponsive. |
| `task_automator.py` | Phase 2 persistent custom tasks in `~/.openjarvis/custom_tasks.json`, trigger phrases, auto tier/Game-Mode policy, schedules registered in `~/.openjarvis/scheduler.db`. Phase 3 adds `create_document`, `screen_click`, and `git_action` steps. Caches config roots/trigger indexes safely and precompiles parsing patterns. |
| `doc_builder.py` | Phase 3 background `.pptx`/`.docx`/`.xlsx`/code generation in the workspace (python-pptx/python-docx/openpyxl), no GUI apps opened. |
| `git_workflow.py` | Phase 3 Git/GitHub helper: secret scan + `.gitignore` defaults, Tier-2 repo create/push (never force-push), lint/compile/test checks. |
| `screen_click.py` | Phase 3 dual-monitor scan & click: per-monitor DPI-aware `mss` capture (negative offsets), UIA + RapidOCR candidates, numbered overlays, Ollama vision fallback with immediate unload, Tier-3 destructive gate, blocked in Game Mode. Phase 4 routes vision through `llm_router.py` first. |
| `llm_router.py` | Phase 4 hybrid router on 127.0.0.1:11435. Phase 5 default is 100% local two-model: Tier 1 `qwen3.5:2b` (think off, keep-alive 10m / 0 in-game) for everyday chat/tools/vision, Tier 2 `qwen3.5:9b` (think on, keep-alive 60s) only for big tasks. Custom provider (user-supplied OpenAI-compatible API/model, Settings → Models) is tried first when switched on, ahead of local and cloud. Cloud chain (Gemini → OpenRouter) behind `JARVIS_CLOUD_TIERS=1`. Keys only from env/.env/private file (never logged). |
| `test_phase1.py` | 26 non-blocking tests (Phase 1 + regression). |
| `test_phase2.py` | 36 non-blocking tests (permissions, process manager, automator, router + worker wiring, `custom_task` tool). |
| `test_phase3.py` | 33 non-blocking tests (doc builder, git workflow, screen click, automator/router Phase 3 steps, `create_document` tool, optimizer check). |
| `test_phase4.py` | 34 non-blocking tests (env detection without leaking keys, state persistence, simulated cloud failover behind `JARVIS_CLOUD_TIERS=1`, HTTP smoke, voice toggles, Phase 4B optimizations, custom provider routing/failover/cooldown). |
| `test_phase5.py` | 18 non-blocking tests (two-model routing: light default, big-task triggers, in-game 9b block + unload, vision stays light, big/fast voice toggles, app scan, light-model override). |
| `test_settings.py` | 62 non-blocking tests (settings defaults/validation, env + TOML persistence with temp home, Spotify/IDE/Discord connection helpers, token privacy, custom API/model validation and key helpers, Tk smoke test). |
| `test_discord_rpc.py` | 114 non-blocking tests (RPC framing/transports/client, OAuth PKCE, bot client + token helpers, bridge broker/HTTP server/CLI, integration wrappers, Discord voice/chat matchers, friendly errors). |

## Integration

- `wake_common.record_until_silence()` reports speech onset.
- `jarvis_wake.py` writes `jobs/<id>/meta.json` with the verified wake word
  and `wake_age_seconds` (wake trigger to speech onset). Its unloader now
  also frees Ollama VRAM every 60 s while a game is detected, and the worker
  spawn environment puts this workspace on `PYTHONPATH`.
- `jarvis_turn.py` snapshots Game Mode *before* the fast path, then runs
  `fast_actions` with the lazy LLM agent, a verbatim Tier-2/3 voice-confirm
  callback (executor tool prompts that classify as Tier 3 are asked twice),
  and a prompt runner for `jarvis_prompt` automation steps. Heavy reasoning
  is deferred in Game Mode unless the command contains `force`/`override`.
  Verified good night speaks synchronously before the script and then opens
  a short cancel-listening window. The ReAct agent caps each tool
  observation at 4000 characters.
- OpenJarvis gained a `custom_task` tool (chat + scheduler path) delegating
  to `task_automator.py`; voice triggers still run through the fast router
  with no LLM.
- Phase 3: `create_document` tool + voice/automation steps generate files in
  the workspace background via `doc_builder.py`. Coding runs through the
  existing file/shell tools (now including `apply_patch`) so IDEs reload
  edits from disk; lint/test verification happens via CLI before claiming
  success. Screen clicking runs through the voice router/automation steps
  and the gated `screen_click` LLM tool (Game Mode block, Tier-3
  destructive double-confirmation).
- Phase 4: OpenJarvis's agent engine is the OpenAI-compatible `vllm` engine
  pointed at `llm_router.py` (`preferred_engine = "vllm"`,
  `engine.vllm.host = http://127.0.0.1:11435`); the listener spawns the
  router at startup and the worker falls back to direct Ollama if the
  router ever fails health. `screen_click` vision tries the router first
  (direct Ollama fallback). A ReAct text-protocol shim in the router strips
  native tools for Tier‑3/all tiers when the system prompt is text-ReAct, so
  tool use survives every tier. Say “Jarvis, go local” / “go online” to flip
  `local_only` in `~/.openjarvis/router_state.json`; fast PC controls
  (volume/media/calls/good night) never touch the router.
- Phase 5: the router defaults to 100% local two-model routing —
  `qwen3.5:2b` for everyday chat/tools/vision (think off, keep-alive 10m,
  0 in-game), `qwen3.5:9b` (think on, 60s) only for big tasks (explicit
  triggers, coding/debugging, doc generation, long/complex prompts, or a
  light-model failure). In Game Mode the 9b load is blocked (unless
  “force/override” is spoken) and loaded models are unloaded; say
  “use big model” / “fast mode” to force/reset that tier. Phase 4B
  optimizations: Whisper VAD/beam-1 tuning, sentence-chunked streaming TTS
  (good-night stays fully blocking), NVML GPU stats (3 s TTL), Game-Mode
  snapshot (1.5 s), process snapshot (2 s) and UIA (1.5 s) caches,
  in-memory ≤1280px vision JPEGs, bounded doc-generation pool, and Ollama
  flash-attention + `q8_0` KV env persisted via the optimizer.
- Settings: `settings_app.py` is a native Tkinter/ttk desktop app installed as
  **Start Menu → Jarvis Pilot → Settings**. It writes user environment
  variables, `config.toml` (with `config.toml.bak-YYYYmmdd-HHMMSS` backups),
  `integrations.json` and private token files. Most changes apply after
  **Save & Restart Jarvis**. `persona.py` feeds assistant name/personality to
  the agent prompt; `access_control.py` hides tools and blocks fast-action
  intents when a capability switch is off.
- Integrations: Spotify uses OAuth PKCE with only a Client ID and stores tokens
  in `spotify_token.json`; coding IDEs open project folders in the detected
  editor; Discord baseline mute/deafen uses the local hotkeys.
- Discord full control (optional, off by default): `discord_integration.py`
  connects through `discord_rpc_service.py`, a persistent local bridge that
  holds the authenticated RPC connection so voice settings persist. RPC
  handles join/leave voice channel, exact mute/deafen, call/mic volume,
  push-to-talk, camera, screen share and soundboard. Message/invite/channel
  actions go through `discord_bot.py` (REST v10, bot token from the Developer
  Portal). Tokens stay in private files and never appear in
  `integrations.json`, logs, or replies; no self-bot/user-token support.

## Hardening and resource notes

- **Writes**: config, token, state and task-store writes use a lock, unique
  temp file, `fsync` and atomic replace; token files get owner-only ACLs.
  `settings_core.py` prunes old `config.toml` backups (keeps the newest 5).
- **Permissions**: unknown free-form text is classified Tier 2, Tier 3
  requires two confirmations even with `confirmed=True`, access-control
  errors fail closed, and saved task tier/policy is recomputed on load.
- **Documents and code**: creation APIs default to no overwrite (numbered
  siblings); model-generated code/text without an explicit output directory
  lands in `workspace/generated/`; overwriting needs a confirmed Tier-2
  `file_modify` approval. The `create_document` tool allowlists kinds,
  extensions and base names.
- **Tools**: Git helper validates repo names/paths, times out git/gh calls
  via `_run_git`, caches `find_secrets` results (bounded LRU keyed by path,
  mtime, size), skips binaries, and compiles checks in memory. IDE `.cmd`/
  `.bat` launches reject shell metacharacters. Screen-click captures live in
  `%LOCALAPPDATA%\JarvisPilot\screen_captures` and keep the newest 40
  (max 24 h); hint/model-tag caches have short TTLs and bounds; vision pulls
  time out after 600 s; destructive queries are detected by intent.
- **Resources**: `context_guard` prefers NVML and backs off for 240 s when
  `nvidia-smi` is unavailable (30 s negative cache); CPU sampling is
  non-blocking; `discord_integration` caches window process names for 15 s;
  `fast_actions` shuts down its document pool at exit; `optimizer` avoids
  duplicate probes and validates `config.toml` before writing it atomically.
- **Wake**: worker idle timeout is clamped 15-3600 s (default 300 s), the
  listener waits up to 900 s for a worker, and transcripts/details log only
  at DEBUG (INFO logs lengths/counts).

## Performance notes

- **Fast router**: regexes are precompiled at import; app alias lookup is
  cached by environment/cwd and file stat; merged-word and deafen cleanups use
  combined patterns; extended Discord matching has a cheap keyword prefilter.
  `fast_actions.py --bench` dropped from 125.33 ms to roughly 50-60 ms per
  1000 cold routes; the mixed warmed benchmark measures roughly 26-44 us mean
  / 19-20 us p50 / 63-76 us p95 per route. Matcher output was compared against
  the previous implementation across 6,841 generated and test phrases with no
  semantic differences.
- **Task automation**: `config_root()` and custom-task path resolution are
  cached by relevant environment/cwd, trigger lookup uses a normalized
  index invalidated by file mtime/size and saves, and parse patterns are
  precompiled. A cached `config_root()` call costs about 5 us instead of
  0.3-0.5 ms on first resolution.
- **Wake frame**: synthetic 80 ms `hey_jarvis` frames average roughly
  2.6-3.7 ms, of which NumPy gain/clip preprocessing is only about 40-65 us
  (1-2%); the openWakeWord ONNX model dominates. No gain lookup-table change
  was added because its measured saving was negligible next to the model.
- **Benchmarks**: from a repository checkout run
  `& $py ..\benchmarks\bench.py --with-wake --with-live --idle-seconds 10`
  (or `.\benchmarks\bench.py` from the repo root). Optional wake/live sections
  skip cleanly when packages or processes are unavailable.

## Permission tiers

- **Tier 1 (auto):** media/volume/call macros, silent app opens outside Game
  Mode, read-only status, creating new files in the workspace, running
  Tier-1 saved tasks, listing tasks.
- **Tier 2 (say yes):** closing apps/tasks by name (read-back includes exact
  processes and RAM), restarting services, modifying existing files,
  GitHub repo create / `git push`, deleting saved tasks, running saved
  tasks with Tier-2 steps. Unanswered/silent confirmation = cancelled.
- **Tier 3 (confirm twice):** deleting files, force-killing
  system-adjacent processes, force-pushing Git, editing system configs,
  destructive UI buttons (Delete/Format/Send/Purchase). The six absolute
  blocklist processes (`System`, `csrss.exe`, `wininit.exe`, `lsass.exe`,
  `svchost.exe`, `dwm.exe`) can never be killed at all.

## Manual checks

Say **"Hey Jarvis"**, then within five seconds:

- "next track" / "pause" / "previous song"
- "close WhatsApp" (asks: found N processes, X MB — say yes) /
  "open WhatsApp" (deferred with "Blocked." while a game is active) /
  "force close Discord"
- "volume 40" / "volume up 10" / "mute"
- "lower discord volume by 20" / "boost spotify"
- "answer the call" / "hang up"
- "restart spooler service" (Tier-2 confirmation first)
- "save a task called Movie Night that opens Discord then sets volume to 40"
- "movie night" (runs the saved task; needs the wake session)
- "list my tasks" / "run task Movie Night" / "schedule task Movie Night every day at 9 am"
- "delete task Movie Night" (Tier-2 confirmation first)
- "create a presentation about the Moon" (background .pptx in this folder)
- "click the Settings button" (blocked in Game Mode; Delete/Format/Send/Purchase clicks ask twice)
- "create a github repo called demo" / "push to github" (Tier-2 confirmation + secret scan first)
- "go local" / "local mode" / "offline mode" → "Local mode." (cloud tiers skipped, persisted)
- "go online" / "online mode" / "cloud mode" → "Online mode." (cloud tiers re-enabled)
- "use big model" → "Big model." (next tasks use qwen3.5:9b) / "fast mode" → back to qwen3.5:2b
- "good night" (speaks the warning, then dry-run/preview or real shutdown)
- "cancel" / "stop" / "abort" / "nvm" (say it right after the warning, while apps are closing, or during the 10 s countdown)
- "mute Discord" / "deafen on Discord" (enable in Settings → Integrations; local hotkey fallback)
- "join the Lounge voice channel in My Server on Discord" / "leave the Discord voice call" / "set Discord call volume to 75%" / "toggle my camera in Discord" (full RPC control connected in Settings)
- "send a message to general on Discord saying Hello everyone" / "read the last 10 messages from general on Discord" / "list Discord servers" (bot actions enabled in Settings)

A bare "good night" without a wake session or without "Jarvis" in the same
utterance is ignored, and saved-task triggers likewise only run inside an
active wake session.

Game Mode test: start a game and say "Hey Jarvis, what is the weather?" It
should answer only "Blocked." and leave Ollama unloaded. Add "force" to run
the LLM anyway. "Hey Jarvis, open Discord" in a game also just gets
"Blocked."; media/volume still work.

## Commands

```powershell
# Run from the installed app folder, with the install virtualenv Python.
$py = "$env:LOCALAPPDATA\Jarvis\.venv\Scripts\python.exe"
& $py .\optimizer.py --apply --json
& $py .\context_guard.py --json
& $py .\fast_actions.py --bench
# Repository checkout only (from the app folder):
& $py ..\benchmarks\bench.py --with-wake --with-live --idle-seconds 10
& $py .\test_phase1.py
& $py .\test_phase2.py
& $py .\test_phase3.py
& $py .\test_phase4.py
& $py .\test_phase5.py
& $py .\test_settings.py
& $py .\test_discord_rpc.py
& $py .\settings_app.py --smoke-test
& $py .\llm_router.py --status
& $py .\process_manager.py lookup discord
& $py .\task_automator.py list
& $py .\doc_builder.py --deps
& $py .\screen_click.py --dry-run "Settings"
& $py .\git_workflow.py status .\projects\demo
& $py .\discord_rpc_service.py --status
powershell -File .\goodnight.ps1 -DryRun
```

All seven suites together (`test_phase1` … `test_phase5`, `test_settings`,
`test_discord_rpc`) are 323 tests and run from the app folder with
`& $py -m unittest test_phase1 test_phase2 test_phase3 test_phase4 test_phase5 test_settings test_discord_rpc`.

`JARVIS_GOODNIGHT_DRYRUN=1` makes voice good-night use the preview path.
Unset it for real shutdowns. `JARVIS_CUSTOM_TASKS_PATH` /
`JARVIS_SCHEDULER_DB` can point at temp files for isolated testing.
