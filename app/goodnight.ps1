param(
    [switch]$DryRun,
    [switch]$Cancel
)

$ErrorActionPreference = "Stop"

# Accept POSIX-style switches too, since the Python router documents them.
if ($args -contains "--dry-run" -or $args -contains "-dry-run") { $DryRun = $true }
if ($args -contains "--cancel" -or $args -contains "-cancel") { $Cancel = $true }

if ($Cancel) {
    if ($DryRun) {
        Write-Output "DRY RUN: would run shutdown.exe /a"
        exit 0
    }
    # shutdown.exe writes "no shutdown in progress" to stderr; PowerShell 5.1
    # turns redirected native stderr into a terminating error under "Stop".
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $output = & shutdown.exe /a 2>&1
    $code = $LASTEXITCODE
    $ErrorActionPreference = $previous
    if ($code -eq 0) {
        Write-Output "Shutdown cancelled."
        exit 0
    }
    Write-Output ("No shutdown to cancel. " + (($output | Out-String).Trim()))
    exit $code
}

$protected = @(
    "explorer",
    "dwm",
    "csrss",
    "winlogon",
    "services",
    "lsass",
    "svchost",
    "smss",
    "wininit",
    "fontdrvhost",
    "sihost",
    "taskhostw",
    "ctfmon",
    "runtimebroker",
    "shellexperiencehost",
    "startmenuexperiencehost",
    "searchhost",
    "textinputhost",
    "python",
    "pythonw",
    "powershell",
    "pwsh",
    "conhost",
    "cmd"
)

$ownPid = $PID
$apps = @(Get-Process | Where-Object {
    $_.MainWindowHandle -ne 0 -and
    $_.Id -ne $ownPid -and
    ($protected -notcontains $_.ProcessName.ToLowerInvariant())
} | Sort-Object ProcessName -Unique)

if ($DryRun) {
    Write-Output "DRY RUN: good night"
    foreach ($app in $apps) {
        Write-Output ("WOULD CLOSE: {0} (pid {1}) - {2}" -f $app.ProcessName, $app.Id, $app.MainWindowTitle)
    }
    Write-Output "WOULD RUN: shutdown.exe /s /t 10"
    exit 0
}

Write-Output "Closing windowed apps..."
foreach ($app in $apps) {
    try {
        $null = $app.CloseMainWindow()
        Write-Output ("CLOSE REQUEST: {0} (pid {1})" -f $app.ProcessName, $app.Id)
    } catch {
        Write-Output ("CLOSE FAILED: {0} (pid {1}) - {2}" -f $app.ProcessName, $app.Id, $_.Exception.Message)
    }
}

Start-Sleep -Seconds 5
Write-Output "Starting shutdown in 10 seconds."
& shutdown.exe /s /t 10 /d p:0:0 /c "Jarvis good night"
exit $LASTEXITCODE
