param(
    [switch]$Yes,
    [switch]$KeepModels,
    [switch]$KeepConfig
)

$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$markerPath = Join-Path $root '.jarvis-install.json'
$marker = $null
if (Test-Path $markerPath) {
    try { $marker = Get-Content $markerPath -Raw | ConvertFrom-Json } catch { }
}

$isInstallFolder = (Test-Path $markerPath) -or ((Split-Path $root -Leaf) -eq 'Jarvis')
if (-not $isInstallFolder) {
    Write-Host "This does not look like a Jarvis Pilot install folder: $root" -ForegroundColor Red
    exit 1
}

if (-not $Yes) {
    Write-Host "This removes Jarvis Pilot from:"
    Write-Host "  $root"
    $answer = Read-Host "Continue? [y/N]"
    if ($answer -notmatch '^(y|yes)$') { exit 0 }
}

Write-Host "Stopping Jarvis processes..."
Get-CimInstance Win32_Process | Where-Object {
    ($_.Name -like 'python*') -and (
        ($_.CommandLine -like '*jarvis_wake.py*') -or
        ($_.CommandLine -like '*jarvis_turn.py*') -or
        ($_.CommandLine -like '*llm_router.py*') -or
        ($_.CommandLine -like '*discord_rpc_service.py*')
    )
} | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds 1

Write-Host "Removing shortcuts..."
$startMenu = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Jarvis Pilot'
$startup = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup\Jarvis.lnk'
$desktop = [Environment]::GetFolderPath('Desktop')
foreach ($path in @($startMenu, $startup, (Join-Path $desktop 'Jarvis.lnk'))) {
    Remove-Item -LiteralPath $path -Recurse -Force -ErrorAction SilentlyContinue
}

Write-Host "Removing the Installed apps entry..."
Remove-Item 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\JarvisPilot' -Recurse -Force -ErrorAction SilentlyContinue

Write-Host "Removing Jarvis environment variables..."
foreach ($name in @(
    'JARVIS_WORKSPACE', 'JARVIS_LIGHT_MODEL', 'JARVIS_BIG_MODEL', 'JARVIS_VISION_MODEL',
    'JARVIS_INPUT_DEVICE', 'JARVIS_WAKE_THRESHOLD', 'JARVIS_MIC_GAIN',
    'JARVIS_CLOUD_TIERS', 'JARVIS_GOODNIGHT_DRYRUN', 'JARVIS_WORKER_IDLE_SECONDS',
    'JARVIS_WAKE_MODEL', 'JARVIS_WAKE_PHRASE', 'JARVIS_WAKE_MODEL_PATH',
    'JARVIS_ASSISTANT_NAME', 'JARVIS_PERSONALITY', 'JARVIS_CUSTOM_INSTRUCTIONS',
    'JARVIS_ACCESS_SHELL', 'JARVIS_ACCESS_FILES', 'JARVIS_ACCESS_APPS',
    'JARVIS_ACCESS_SCREEN', 'JARVIS_ACCESS_WEB', 'JARVIS_ACCESS_POWER',
    'JARVIS_ACCESS_INTEGRATIONS',
    'JARVIS_DISCORD_MUTE_HOTKEY', 'JARVIS_DISCORD_DEAFEN_HOTKEY',
    'JARVIS_DISCORD_RPC_PORT'
)) {
    [Environment]::SetEnvironmentVariable($name, $null, 'User')
}

if (-not $KeepModels -and $marker -and $marker.models) {
    $removeModels = $Yes
    if (-not $Yes) {
        $answer = Read-Host "Remove the downloaded Ollama models ($($marker.models -join ', '))? [y/N]"
        $removeModels = $answer -match '^(y|yes)$'
    }
    if ($removeModels) {
        $ollama = Get-Command ollama -ErrorAction SilentlyContinue
        if ($ollama) {
            foreach ($model in $marker.models) {
                Write-Host "  removing $model"
                & ollama rm $model 2>$null | Out-Null
            }
        }
    }
}

if (-not $KeepConfig) {
    $defaultConfigHome = Join-Path $HOME '.openjarvis'
    $configHome = $defaultConfigHome
    if ($marker -and $marker.config_home) {
        $candidate = [string]$marker.config_home
        try { $resolved = [System.IO.Path]::GetFullPath($candidate).TrimEnd('\') } catch { $resolved = '' }
        try { $homeFull = [System.IO.Path]::GetFullPath($HOME).TrimEnd('\') } catch { $homeFull = '' }
        $leaf = if ($resolved) { Split-Path -Leaf $resolved } else { '' }
        $driveRoot = if ($resolved) { [System.IO.Path]::GetPathRoot($resolved).TrimEnd('\') } else { '' }
        $safe = $resolved -and
            ($resolved -eq $candidate.TrimEnd('\')) -and
            ($leaf -match '^\.?openjarvis') -and
            ($resolved -ne $homeFull) -and
            ($resolved -ne $driveRoot) -and
            (-not ($homeFull -and $homeFull.StartsWith($resolved + '\')))
        if ($safe) {
            $configHome = $resolved
        } else {
            Write-Warning "Ignoring unsafe config path in install marker: $candidate"
        }
    }
    $configLeaf = Split-Path -Leaf $configHome
    if ((Test-Path -LiteralPath $configHome -PathType Container) -and ($configLeaf -match '^\.?openjarvis')) {
        $removeConfig = $Yes
        if (-not $Yes) {
            $answer = Read-Host "Remove Jarvis config and state at $configHome? [y/N]"
            $removeConfig = $answer -match '^(y|yes)$'
        }
        if ($removeConfig) {
            Remove-Item -LiteralPath $configHome -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    # Also remove integrations and token files if they exist outside the config folder
    if ($configLeaf -match '^\.?openjarvis') {
        foreach ($file in @(
            'integrations.json', 'spotify_token.json', 'discord_state.json',
            'discord_token.json', 'discord_bot_token.json', 'discord_rpc_state.json',
            'router_state.json'
        )) {
            $path = Join-Path $configHome $file
            if (Test-Path -LiteralPath $path -PathType Leaf) {
                Remove-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
            }
        }
    }
}

Write-Host "Removing $root ..."
Set-Location $HOME
# The running script lives inside $root, so remove the folder from a
# detached process after this one exits.
$quoted = $root.Replace("'", "''")
Start-Process -WindowStyle Hidden -FilePath 'powershell.exe' -ArgumentList @(
    '-NoProfile', '-Command',
    "Start-Sleep -Seconds 2; Remove-Item -LiteralPath '$quoted' -Recurse -Force -ErrorAction SilentlyContinue"
) | Out-Null

Write-Host "Jarvis Pilot removed." -ForegroundColor Green
