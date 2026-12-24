#Requires -Version 5.1
<#
.SYNOPSIS
    Jarvis Pilot bootstrapper.

.DESCRIPTION
    Installs uv (and Ollama unless only checking), then hands off to
    installer\install.py which detects the hardware and installs everything.

.EXAMPLE
    .\setup.ps1
    .\setup.ps1 -Check
    .\setup.ps1 -Models dual
    .\setup.ps1 -Yes -SkipTests
#>
[CmdletBinding()]
param(
    [switch]$Check,
    [switch]$DryRun,
    [switch]$Yes,
    [ValidateSet('auto', 'single', 'dual', 'custom')][string]$Models = 'auto',
    [string]$Root = '',
    [switch]$SkipModels,
    [switch]$SkipPrefetch,
    [switch]$SkipTests,
    [switch]$FullTests,
    [switch]$NoShortcuts,
    [switch]$NoAutostart,
    [switch]$NoDesktop,
    [switch]$NoBrowser,
    [switch]$RefreshUpstream
)

$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$log = Join-Path $here 'install-log.txt'

# Remove Mark-of-the-Web from a downloaded/extracted copy so child scripts
# (shortcut.ps1, goodnight.ps1, ...) are not blocked by PowerShell.
try {
    Get-ChildItem -LiteralPath $here -Recurse -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Extension -in '.ps1', '.psm1', '.cmd', '.bat' } |
        Unblock-File -ErrorAction SilentlyContinue
} catch { }

function Write-Step([string]$Text) {
    Write-Host ""
    Write-Host "== $Text ==" -ForegroundColor Cyan
}

function Refresh-Path {
    $machine = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $user = [Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = "$machine;$user;$env:USERPROFILE\.local\bin"
}

try {
    Start-Transcript -Path $log -Append | Out-Null
} catch {
    Write-Warning "Could not start the install log; continuing."
}

try {
    Write-Host "Jarvis Pilot installer" -ForegroundColor Green
    Write-Host "A local, always-on voice assistant for Windows."

    # ------------------------------------------------------------------
    # uv
    # ------------------------------------------------------------------
    Write-Step "uv"
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        Write-Host "Installing uv..."
        $installed = $false
        if (Get-Command winget -ErrorAction SilentlyContinue) {
            try {
                winget install --id astral-sh.uv -e --accept-source-agreements --accept-package-agreements --silent | Out-Host
                $installed = $true
            } catch {
                Write-Warning "winget could not install uv; using the official installer."
            }
        }
        Refresh-Path
        if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
            $uvScript = Join-Path $env:TEMP ("uv-install-{0}.ps1" -f $PID)
            try {
                Invoke-WebRequest -Uri 'https://astral.sh/uv/install.ps1' -OutFile $uvScript -UseBasicParsing
                & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $uvScript
                if ($LASTEXITCODE -ne 0) { throw "uv installer exited with code $LASTEXITCODE" }
            } finally {
                Remove-Item -LiteralPath $uvScript -Force -ErrorAction SilentlyContinue
            }
            Refresh-Path
        }
    }
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        throw "uv could not be installed."
    }
    Write-Host ("uv " + (& uv --version))

    # ------------------------------------------------------------------
    # Ollama (skipped for a read-only check)
    # ------------------------------------------------------------------
    if (-not $Check -and -not $DryRun) {
        Write-Step "Ollama"
        if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) {
            $candidate = Join-Path $env:LOCALAPPDATA 'Programs\Ollama\ollama.exe'
            if (Test-Path $candidate) {
                $env:Path = "$(Split-Path $candidate);$env:Path"
            }
        }
        if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) {
            Write-Host "Installing Ollama (per-user, no admin required)..."
            $setup = Join-Path $env:TEMP ("OllamaSetup-{0}.exe" -f $PID)
            try {
                Invoke-WebRequest 'https://ollama.com/download/OllamaSetup.exe' -OutFile $setup -UseBasicParsing
                $info = Get-Item -LiteralPath $setup
                if ($info.Length -lt 50MB) {
                    throw "Ollama installer download looks incomplete ($($info.Length) bytes)."
                }
                $sig = Get-AuthenticodeSignature -LiteralPath $setup
                if ($sig.Status -ne 'Valid') {
                    throw "Ollama installer signature check failed ($($sig.Status))."
                }
                Start-Process -FilePath $setup -ArgumentList '/VERYSILENT', '/NORESTART' -Wait
            } finally {
                Remove-Item -LiteralPath $setup -Force -ErrorAction SilentlyContinue
            }
            $env:Path = "$env:LOCALAPPDATA\Programs\Ollama;$env:Path"
        }
        if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) {
            throw "Ollama could not be installed."
        }
        Write-Host ("ollama " + ((& ollama --version) -join ' '))
    }

    # ------------------------------------------------------------------
    # Python + installer
    # ------------------------------------------------------------------
    Write-Step "Python 3.13"
    & uv python install 3.13 | Out-Host

    $installArgs = @((Join-Path $here 'installer\install.py'))
    if ($Check) { $installArgs += '--check' }
    if ($DryRun) { $installArgs += '--dry-run' }
    if ($Yes) { $installArgs += '--yes' }
    $installArgs += @('--models', $Models)
    if ($Root) { $installArgs += @('--root', $Root) }
    if ($SkipModels) { $installArgs += '--skip-models' }
    if ($SkipPrefetch) { $installArgs += '--skip-prefetch' }
    if ($SkipTests) { $installArgs += '--skip-tests' }
    if ($FullTests) { $installArgs += '--full-tests' }
    if ($NoShortcuts) { $installArgs += '--no-shortcuts' }
    if ($NoAutostart) { $installArgs += '--no-autostart' }
    if ($NoDesktop) { $installArgs += '--no-desktop' }
    if ($NoBrowser) { $installArgs += '--no-browser' }
    if ($RefreshUpstream) { $installArgs += '--refresh-upstream' }

    Write-Step "Installing Jarvis Pilot"
    & uv run --python 3.13 --no-project @installArgs
    $code = $LASTEXITCODE
    if ($code -ne 0) {
        throw "The installer exited with code $code. See $log"
    }
} catch {
    Write-Host ""
    Write-Host "ERROR: $_" -ForegroundColor Red
    Write-Host "Log: $log"
    exit 1
} finally {
    try { Stop-Transcript | Out-Null } catch { }
}
