# Troubleshooting

## Installer

### Windows protected your PC / SmartScreen

Source downloads launched with `Install Jarvis.cmd` are unsigned by default,
so SmartScreen may show "Windows protected your PC". Click **More info ->
Run anyway**. For fewer per-file warnings, right-click the downloaded ZIP ->
**Properties -> Unblock** before extracting, or unblock the extracted folder:

```powershell
Get-ChildItem -Recurse | Unblock-File
```

The installer is per-user and needs no administrator rights. The compiled
`JarvisPilotSetup.exe` launcher embeds an `asInvoker` manifest so Windows does
not auto-elevate it, its entry points use `-ExecutionPolicy Bypass`, and
`setup.ps1` clears Mark-of-the-Web from repository scripts after launch.
Those steps address execution-policy and UAC blocks, not SmartScreen's
publisher check.

For a signed build, run `installer\sign-release.ps1` from the repository
checkout (see the README). It creates `dist\JarvisPilot\JarvisPilotSetup.exe`
and signs it plus every `.ps1` with a code-signing certificate. `.cmd` files
cannot be Authenticode-signed, so launch the signed `.exe`. Only a real
CA-issued code-signing certificate avoids unknown-publisher warnings and
builds SmartScreen reputation on other PCs; a local self-signed certificate
only provides local tamper-evidence and still reports an untrusted root.

To inspect a signed build:

```powershell
Get-AuthenticodeSignature .\dist\JarvisPilot\JarvisPilotSetup.exe |
    Format-List Status, StatusMessage, SignerCertificate, TimeStamperCertificate
```

A trusted release reports `Valid`. A local self-signed release reports
`UnknownError` with "not trusted by the trust provider" (the signer thumbprint
and timestamp still verify); tampering or a missing signature reports
`HashMismatch` or `NotSigned`.

### PowerShell says scripts are disabled

`Install Jarvis.cmd` and `JarvisPilotSetup.exe` already use
`-ExecutionPolicy Bypass`, and `setup.ps1` clears Mark-of-the-Web from the
repository's scripts after launch. If you run `setup.ps1` directly, use:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\setup.ps1
```

### uv or Ollama fails to install

The bootstrapper first tries `winget`, then the official per-user installers.
If both fail, install them manually:

- uv: <https://docs.astral.sh/uv/getting-started/installation/>
- Ollama: <https://ollama.com/download/windows>

Then re-run `Install Jarvis.cmd`.

### The install stopped part-way

Re-run `Install Jarvis.cmd`; it is idempotent and reuses the downloaded
upstream checkout and virtualenv. The log is `install-log.txt` next to the
installer.

### Checksum or signature failure

The installer verifies the pinned OpenJarvis archive against the SHA-256 in
`installer/models.json` and fails closed on a mismatch (the temporary cache
is under `%TEMP%\jarvis-install` and is safe to delete). `setup.ps1` also
requires the downloaded Ollama installer to have a valid Authenticode
signature and downloads the uv installer to a temporary script before
running it. If your network intercepts TLS or a download was truncated,
re-run `Install Jarvis.cmd`. The uninstaller ignores unsafe `config_home`
paths in `.jarvis-install.json` and falls back to `~\.openjarvis`.
For release signing, `installer\sign-release.ps1` stages to a new `dist\`
folder, refuses to overwrite the source tree, compiles `JarvisPilotSetup.exe`,
and requires a valid timestamp and matching signer thumbprint on every `.ps1`
and `.exe` it signs. Never commit `dist\`, PFX files, or private keys.

### Uninstall

Use **Start Menu → Jarvis Pilot → Uninstall Jarvis Pilot**, or Windows **Settings → Apps
→ Installed apps → Jarvis Pilot**. The uninstaller asks before
removing models and the config folder. To keep them:

```powershell
.\uninstall.ps1 -KeepModels -KeepConfig
```

## Wake word

### "Hey Jarvis" is not detected

1. Pick your microphone in **Start Menu → Jarvis Pilot → Settings → Voice & Mic**
   (the same screen has wake sensitivity and mic gain sliders). If you prefer
   the command line, set the device by index or name instead:

   ```powershell
   [Environment]::SetEnvironmentVariable('JARVIS_INPUT_DEVICE', '1', 'User')
   ```

   To list devices:

   ```powershell
   $py = "$env:LOCALAPPDATA\Jarvis\.venv\Scripts\python.exe"
   & $py -c "import sounddevice as sd; print(sd.query_devices())"
   ```

2. Restart the listener: **Start Menu → Jarvis Pilot → Stop Jarvis**, then **Jarvis**.
3. Look at the log:

   ```powershell
   Get-Content "$env:LOCALAPPDATA\Jarvis\wake\jarvis-wake.log" -Tail 40
   ```

The wake model is sensitive to gain. Headset microphones may need the Windows
input level raised, or a higher **Mic gain** in Settings. If false wakes are
frequent, raise the wake threshold; if the wake word is missed, lower it.

### It wakes, but the command is missed

- Wait for the two-tone "wake" chime, then speak within five seconds.
- Keep commands short; long pauses end the recording.
- Check `jarvis-worker.log` for the transcript and the chosen route.

## Models and GPU

### Ollama is not running

```powershell
ollama --version
ollama list
ollama ps
```

Start it with `ollama serve` or launch the Ollama app. The listener starts the
router automatically, and the router talks to `http://127.0.0.1:11434`.

### A model is missing

```powershell
ollama pull qwen3.5:2b
ollama pull qwen3.5:9b
```

### GPU is not detected

`nvidia-smi` must work for GPU acceleration. If it is missing, install or
repair the NVIDIA driver. Without it, Ollama falls back to the CPU and the
installer recommends the single 2B setup.

### Responses are slow

- `ollama ps` shows whether a model is loaded and on which processor.
- In Game Mode the 9B model is deliberately blocked and models are unloaded.
- The first reply after idle reloads the model; later replies are faster.
- On 8 GB cards, single (`qwen3.5:2b`) is the responsive choice.

## Voice output

- Kokoro downloads its voice on first use; the installer pre-fetches
  `bm_george`.
- If there is no audio, check the Windows output device and the worker log.
- Good night always finishes speaking before the shutdown script runs. Use
  `JARVIS_GOODNIGHT_DRYRUN=1` to preview.

## Screen clicking

- Name the app in the command: *"press the Deafen button on Discord"*. This
  scopes the search to that window.
- Discord is Electron and exposes few UIA buttons; the icon + crop-vision
  path handles it. Keep Discord unminimized.
- A minimized or fully covered window cannot be clicked visually. The click
  code verifies the target window and posts a single click to it rather than
  clicking whatever is on top.
- The app scanner refreshes `%USERPROFILE%\.openjarvis\screen_apps.json`
  every five minutes after startup. Force a scan with:

  ```powershell
  & $py "$env:LOCALAPPDATA\Jarvis\app\screen_click.py" --scan-apps
  ```

- Screen clicking is blocked in Game Mode unless you say "force" or
  "override". Destructive buttons require two confirmations.

## Logs and state

| Path | Contents |
| --- | --- |
| `%LOCALAPPDATA%\Jarvis\wake\jarvis-wake.log` | listener, wake scores, worker lifecycle |
| `%LOCALAPPDATA%\Jarvis\wake\jarvis-worker.log` | transcripts, routing, tools, TTS |
| `%LOCALAPPDATA%\Jarvis\install-report.txt` | detected specs, models, test result |
| `%USERPROFILE%\.openjarvis\config.toml` | engine, tools, speech |
| `%USERPROFILE%\.openjarvis\router_state.json` | local/online and big/fast toggles |
| `%USERPROFILE%\.openjarvis\screen_apps.json` | last app scan per monitor |
| `%USERPROFILE%\.openjarvis\integrations.json` | Spotify/Discord/IDE settings (no secrets) |
| `%USERPROFILE%\.openjarvis\spotify_token.json` | Spotify OAuth tokens (private, 600 perms) |
| `%USERPROFILE%\.openjarvis\discord_token.json` | Discord RPC OAuth tokens (private, 600 perms) |
| `%USERPROFILE%\.openjarvis\discord_bot_token.json` | Discord bot token (private, 600 perms) |
| `%USERPROFILE%\.openjarvis\discord_rpc_state.json` | Discord RPC bridge port/token state (private) |
| `%USERPROFILE%\.openjarvis\discord_rpc_service.log` | Discord RPC bridge events and errors (no tokens) |

## Wake word (custom)

Changing the wake word in **Settings → Wake Word**:
- **Built-in presets** (Hey Jarvis, Alexa, Hey Mycroft, Hey Rhasspy) download
  the openWakeWord model on first restart (internet needed once).
- **Custom model** requires an openWakeWord `.onnx` or `.tflite` file trained
  for your exact phrase. The phrase is not inferred from the model filename;
  you must also set the "Spoken wake phrase" field in Settings.
- If the custom model is missing or invalid, the listener falls back to
  "Hey Jarvis" and logs a warning in `jarvis-wake.log`.
- The live phrase appears in the Settings overview and the listener log:
  `Listening for "Your phrase"`.

## Access switches (Settings → Access)

Each toggle hides the matching tools from the AI and blocks the
corresponding voice commands. If a command is blocked you will hear:
*"Shell and coding tools is turned off in Jarvis Pilot Settings under Access."*

| Toggle | Blocks | Example commands |
| --- | --- | --- |
| Shell and coding tools | `shell_exec`, `code_interpreter` | "run `dir`", "write a Python script" |
| File and document access | `file_read`, `file_write`, `create_document` | "create a file", "read notes.txt" |
| App control | `open_app`, `close_app`, `open_in_opera` | "open Discord", "close Chrome" |
| Screen and browser control | `screen_click`, `browser_navigate`... | "press the button", "go to github.com" |
| Web search | `web_search` | "search for Rust async" |
| Power controls | `goodnight`, `service_restart` | "good night", "restart Jarvis" |
| Integration commands | Spotify/Discord/IDE intents | "play ... on Spotify", "open project X" |

Changes take effect after **Save & Restart Jarvis**.

## Integrations (Settings → Integrations)

### Spotify
1. Create a free app at <https://developer.spotify.com/dashboard>.
2. Add **Redirect URI**: `http://127.0.0.1:8888/callback` (or your custom one).
3. Copy the **Client ID** into Settings.
4. Click **Connect Spotify** — a browser window opens for authorization.
5. Tokens are stored in `spotify_token.json` (never shown or logged).
6. **Playback control requires Spotify Premium** and an active Spotify player;
   free accounts can connect but Spotify may refuse playback commands.

Commands: `play <song> on Spotify`, `pause Spotify`, `next song on Spotify`,
`what's playing on Spotify`, `volume 50 on Spotify`.

### Discord

Jarvis Pilot has three Discord layers. Hotkey control works out of the box;
full RPC control and bot actions are optional and use your own free Discord
Developer application.

#### 1. Hotkey control (default, no token)

No bot token or server setup needed. Jarvis focuses the Discord window
(launching it if it is not running) and presses your mute/deafen hotkey.

- **Enable/disable and hotkeys:** Settings → Integrations. Defaults are
  `Ctrl+Shift+M` (mute) and `Ctrl+Shift+D` (deafen); set the same combinations
  you use in Discord → User Settings → Keybinds. Hotkey format is modifiers
  (`Ctrl`, `Alt`, `Shift`, `Win`) plus one letter or number, for example
  `Ctrl+Shift+M`. The equivalent environment variables are
  `JARVIS_DISCORD_MUTE_HOTKEY` / `JARVIS_DISCORD_DEAFEN_HOTKEY`.
- **Toggles:** Discord's shortcuts toggle state, so saying "mute" while
  already muted unmutes (and the reply says "Mute toggled in Discord").
- If Jarvis cannot bring Discord to the front, click Discord once and retry.

Commands: `mute Discord`, `unmute Discord`, `deafen on Discord`, `undeafen on Discord`.

#### 2. Full Discord RPC control (optional)

Uses Discord's official local RPC socket for exact mute/deafen, joining and
leaving voice channels, call and microphone volume, push-to-talk, camera,
screen share, and soundboard. It requires the **Discord desktop app** to be
running and logged in on this PC.

One-time setup in the [Discord Developer Portal](https://discord.com/developers/applications):

1. Click **New Application**, name it (for example `Jarvis Pilot`), accept the
   terms, and create it.
2. Open **OAuth2**:
   - Under **Redirects**, click **Add Redirect** and enter exactly
     `http://127.0.0.1` (no trailing slash, no port, no path). If the app has
     other redirects, `http://127.0.0.1` must be the **first** one: Discord's
     desktop app authorizes with the application's first registered redirect.
   - Turn on **Public Client** so Jarvis can use PKCE and refresh tokens
     without a client secret.
   - Click **Save Changes**.
3. Open **General Information** and copy the **Application ID** (this is the
   Client ID).
4. Add your Discord account under **App Testers** for the application. While
   the app is unapproved, Discord only shows the RPC authorization prompt to
   accounts on this list (up to 50 testers).
5. In **Jarvis Pilot Settings → Integrations → Discord**:
   - Keep **Enable Discord commands** on.
   - Turn on **Full Discord RPC control (optional)**.
   - Paste the Application ID into **Discord Client ID (Application ID)**.
   - Click **Save changes**.
   - With the Discord desktop app running and logged in, click **Connect
     Discord** and approve the prompt inside Discord.
   - Click **Save & Restart Jarvis** so the listener picks up the changes.

The first time, Discord shows a one-time authorization prompt inside the
desktop app. The bridge stays running while full RPC control is on so Discord
keeps the voice settings Jarvis applies; RPC voice changes reset if the
controlling app disconnects. Only one app can modify Discord voice settings at
a time (another game or RPC tool may need to disconnect first).

Commands: `join the Lounge voice channel in My Server on Discord`,
`leave the Discord voice call`, `set Discord call volume to 75%`,
`set Discord microphone volume to 60%`, `push to talk in Discord`,
`release push to talk`, `toggle my camera in Discord`,
`toggle screenshare in Discord`, `play airhorn on the Discord soundboard`,
`discord status`.

| Message | What to do |
| --- | --- |
| *Discord needs a redirect URI on your Discord application…* | OAuth2 → Redirects: add `http://127.0.0.1` and put it first in the list, Save Changes, then click Connect Discord again. |
| *Discord rejected the redirect URI…* | Same fix: `http://127.0.0.1` must be registered and first, then click Connect Discord again. |
| *Discord rejected that Client ID… / Discord rejected the Client ID…* | Copy the numeric **Application ID** from General Information (not the client secret or bot token) into the Client ID field, click Save changes, and reconnect. |
| *Could not start the Discord bridge…* | Start and sign in to the Discord desktop app, then retry. See `discord_rpc_service.log`. |
| *Discord authorization was cancelled or denied.* | Click Connect Discord again and approve the prompt in Discord. Make sure your account is under App Testers. |
| *Discord authorization failed: …* | Read the reason in the dialog; usually a missing tester entry or redirect URI. |
| *Full Discord control (RPC) is turned off…* | Turn on **Full Discord RPC control (optional)** in Settings → Integrations and click Save changes. |
| *Discord isn't connected yet…* | Click **Connect Discord** in Settings → Integrations. |
| *Discord authorization expired… / no longer valid…* | Click **Disconnect**, then **Connect Discord** again. If it keeps expiring after several days, check that **Public Client** is on under OAuth2. |
| *Discord didn't allow that command…* | Reconnect Discord; for bot actions also check the bot's role permissions. |
| *Discord couldn't find that server / channel / soundboard sound.* | Use the exact name or ID from Discord; `discord status`, `list Discord servers` and `list Discord channels in <server>` show what Jarvis sees. |
| *Discord timed out switching voice channels.* | Try again; Discord may still be finishing the previous switch. |

Check the bridge from PowerShell:

```powershell
$py = "$env:LOCALAPPDATA\Jarvis\.venv\Scripts\python.exe"
& $py "$env:LOCALAPPDATA\Jarvis\app\discord_rpc_service.py" --status
```

#### 3. Discord bot actions (optional)

Bot actions send and read channel messages, create invites, delete the bot's
last message, create text or voice channels, and list servers and channels.
They use the Discord REST API with your own bot token; no always-on gateway
process is needed.

One-time setup in the [Discord Developer Portal](https://discord.com/developers/applications):

1. Open your application → **Bot**.
2. Click **Reset Token** and copy the token (Discord shows it only once). Do
   not type `Bot ` in front of it.
3. On the Bot page, turn on **Message Content Intent** (needed to read message
   text) and save.
4. In **Settings → Integrations → Discord**, turn on **Discord bot actions
   (optional)**, paste the token into **Discord bot token**, and click **Save
   changes**. The token is stored privately in `discord_bot_token.json`; it is
   never written to `integrations.json`, logs, or replies. **Clear token**
   removes it.
5. Click **Copy bot invite link** and open the link to invite the bot to your
   server. The link requests permissions 76817: View Channels, Send Messages,
   Manage Messages, Read Message History, Manage Channels, and Create Invite.
6. Optional: enter a **Default Discord server** (name or ID) for commands that
   don't name a server.
7. Click **Save & Restart Jarvis**.

Commands: `send a message to general on Discord saying Hello everyone`,
`read the last 10 messages from general on Discord`, `list Discord servers`,
`list Discord channels in My Server`, `create a Discord invite for general`,
`delete my last message in general on Discord`,
`create a text channel called events in My Server`.

The bot cannot change your account status (online, idle, DND), cannot control
your local mute/deafen (use RPC or hotkeys), and cannot read your direct
messages. Jarvis never asks for your Discord password or user token and does
not support self-bots.

| Message | What to do |
| --- | --- |
| *Discord rejected the bot token…* | Reset the token under Bot, paste the new value (without `Bot `), and click Save changes. |
| *The Discord bot doesn't have permission to do that…* | Give the bot's role View Channel, Send Messages, Read Message History, Manage Messages / Manage Channels / Create Invite as needed, or re-invite it with the invite link. |
| *Discord couldn't find that channel, server, or message…* | Use the exact channel name or ID; run `list Discord servers` or `list Discord channels in <server>`. |
| *Discord is rate limiting requests. Try again in N second(s).* | Wait and repeat the command. |
| *Discord bot is not configured…* | Paste a bot token and click Save changes. |
| *Discord bot commands are turned off…* | Turn on **Discord bot actions (optional)** and click Save changes. |
| Reading messages returns empty text | Turn on **Message Content Intent** on the Bot page. |

### Coding IDEs
- **Default IDE**: Auto (first installed: VS Code, Cursor, IntelliJ, PyCharm,
  Android Studio, Notepad++) or a specific choice.
- **Custom IDE**: set a display name and full `.exe`/`.cmd` path.
- **Projects folder**: where your project folders live (one folder per project).
  Defaults to `JarvisWorkspace\projects`.

Commands: `open project <name>`, `open project <name> in <IDE>`,
`open workspace in <IDE>`.

## Custom API and model (Settings → Models → Custom API & model)

### "Use my custom API & model" is on but requests still fail

1. Open **Settings → Models → Custom API & model** and confirm the base URL,
   model name, and whether a key is expected.
2. Check `http://127.0.0.1:11435/health`. It reports
   `custom_api.enabled`, `custom_api.configured`, `custom_api.key_present`,
   `custom_api.key_source`, and `custom_api.model` — but never the key value.
   The config may be invalid even if the flag is on.
3. If your provider requires authentication, clear and re-enter the API key,
   then click **Save & Restart Jarvis**. After any failure the custom provider
   is skipped for 60 seconds before it is retried (cooldown).
4. Confirm the model ID matches your provider exactly (for example
   `gpt-4o-mini`, `deepseek-chat`, `llama-3.3-70b-versatile`). Names must be
   1–120 chars: letters, digits, and `. _ : / @ + -`, starting with a letter
   or digit.

### URL and key rules

- The base URL must use `https://`. Plain `http://` is accepted only for
  `http://localhost`, `http://127.0.0.1`, and `http://[::1]`. Usernames,
  passwords, query strings, and `#` fragments are rejected.
- The key is optional for local servers without authentication. It is stored
  atomically in `%USERPROFILE%\.openjarvis\custom_api_key.json` with
  owner-only permissions; it is never written to `integrations.json`, logs,
  or replies. Use **Clear key** to delete it.
- Env overrides take precedence over saved values:
  `JARVIS_CUSTOM_API_ENABLED`, `JARVIS_CUSTOM_API_BASE_URL`,
  `JARVIS_CUSTOM_API_MODEL`, `JARVIS_CUSTOM_API_KEY` (also read from `.env`).

### Routing behavior

- Custom API is tried **first** whenever switched on, even when cloud tiers
  are off. It does not require the internet connectivity probe, so local
  servers work offline.
- On failure (timeout, connection error, HTTP error, invalid response), Jarvis
  falls back to local Ollama; with **Enable cloud tiers** also on, Gemini and
  then OpenRouter are tried before local.
- **Local-only mode** (`go local`) wins over everything remote: custom API and
  cloud tiers are both skipped until you say "go online".

## Cloud tiers

The default is local-only. Cloud tiers stay dormant unless you set
`JARVIS_CLOUD_TIERS=1` and provide your own keys. They are not required for
any core feature, and keys are never written to logs.
