#Requires -Version 5.1
<#
.SYNOPSIS
    Build and Authenticode-sign a Jarvis Pilot release folder.

.DESCRIPTION
    Copies a clean runtime/release tree into a separate folder, compiles the
    native launcher (JarvisPilotSetup.exe), and signs every .ps1 script plus
    the launcher with a code-signing certificate. Source files in the repo are
    never modified and private keys are never copied into the output.

    Signing options (choose one):
      -Thumbprint <sha1>     Certificate already in Cert:\CurrentUser\My
      -PfxPath <file.pfx>     Import a PFX into Cert:\CurrentUser\My, then sign
      -CreateSelfSigned       Create/reuse a local non-exportable self-signed cert

    A self-signed certificate is suitable for local integrity checks only.
    Other PCs will not trust it and SmartScreen reputation requires a real
    CA-issued code-signing certificate (or a cloud signing service).

.EXAMPLE
    .\installer\sign-release.ps1 -Thumbprint 0123456789ABCDEF0123456789ABCDEF01234567

.EXAMPLE
    .\installer\sign-release.ps1 -PfxPath .\certs\release.pfx -PfxPassword $secure

.EXAMPLE
    .\installer\sign-release.ps1 -CreateSelfSigned
#>
[CmdletBinding()]
param(
    [string]$OutDir = '',
    [string]$Thumbprint = '',
    [string]$PfxPath = '',
    [SecureString]$PfxPassword,
    [switch]$CreateSelfSigned,
    [string]$Subject = 'CN=Jarvis Pilot Local Development',
    [string]$TimestampServer = 'http://timestamp.digicert.com',
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$repo = Split-Path -Parent $here

function Get-FullPath([string]$PathValue) {
    return [System.IO.Path]::GetFullPath($PathValue).TrimEnd('\')
}

function Assert-SafeOutDir([string]$SourceRoot, [string]$TargetDir) {
    $source = Get-FullPath $SourceRoot
    $target = Get-FullPath $TargetDir
    if (-not $target) { throw 'Output folder is empty.' }
    if ($target -eq [System.IO.Path]::GetPathRoot($target).TrimEnd('\')) {
        throw "Refusing to use a drive root as output folder: $target"
    }
    if ($target -eq $source) {
        throw "Refusing to overwrite the source tree: $target"
    }
    if ($source.StartsWith($target + '\', [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Output folder cannot be an ancestor of the source tree: $target"
    }
    $leaf = Split-Path -Leaf $target
    if (-not $leaf.StartsWith('JarvisPilot', [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Output folder name must start with 'JarvisPilot' so -Force cannot delete unrelated folders: $leaf"
    }
    foreach ($protected in @($env:USERPROFILE, $env:LOCALAPPDATA, $env:APPDATA, $env:TEMP, $env:WINDIR)) {
        if ($protected -and ($target -eq (Get-FullPath $protected))) {
            throw "Refusing to use a protected folder as output: $target"
        }
    }
}

function Test-ReleasePath([string]$RelativePath) {
    $blockedNames = @(
        '__pycache__', '.git', '.venv', 'venv', 'screen_captures', 'dist',
        'custom_tasks.json', 'scheduler.db', 'history.json', 'router_state.json',
        'screen_apps.json', '.jarvis-install.json', 'Thumbs.db', 'desktop.ini'
    )
    foreach ($segment in ($RelativePath -split '[\\/]')) {
        if (-not $segment) { continue }
        if ($blockedNames -contains $segment) { return $false }
        if ($segment -eq '.env' -or $segment -like '.env.*') { return $false }
        if ($segment -match '\.(log|pyc|pyo|pfx|p12|pem|key|tmp)$') { return $false }
    }
    return $true
}

function Copy-ReleaseDir([string]$SourceDir, [string]$DestinationDir, [string]$RepoRoot) {
    if (-not (Test-Path -LiteralPath $SourceDir -PathType Container)) { return }
    $files = Get-ChildItem -LiteralPath $SourceDir -Recurse -File -Force
    foreach ($file in $files) {
        $relative = $file.FullName.Substring($SourceDir.Length).TrimStart('\')
        if (-not (Test-ReleasePath $relative)) { continue }
        $destination = Join-Path $DestinationDir $relative
        $parent = Split-Path -Parent $destination
        if (-not (Test-Path -LiteralPath $parent -PathType Container)) {
            New-Item -ItemType Directory -Path $parent -Force | Out-Null
        }
        Copy-Item -LiteralPath $file.FullName -Destination $destination -Force
    }
}

function Copy-ReleaseTree([string]$SourceRoot, [string]$TargetDir) {
    $rootFiles = @(
        'setup.ps1', 'uninstall.ps1', 'Install Jarvis.cmd', 'README.md',
        'LICENSE', 'NOTICE', 'CHANGELOG.md', 'CONTRIBUTING.md'
    )
    foreach ($name in $rootFiles) {
        $source = Join-Path $SourceRoot $name
        if (-not (Test-Path -LiteralPath $source -PathType Leaf)) {
            throw "Required release file is missing: $source"
        }
        Copy-Item -LiteralPath $source -Destination (Join-Path $TargetDir $name) -Force
    }
    foreach ($dir in @('app', 'wake', 'overlay', 'templates', 'installer', 'docs', 'benchmarks')) {
        $sourceDir = Join-Path $SourceRoot $dir
        if (-not (Test-Path -LiteralPath $sourceDir -PathType Container)) {
            if ($dir -eq 'benchmarks') { continue }
            throw "Required release folder is missing: $sourceDir"
        }
        Copy-ReleaseDir $sourceDir (Join-Path $TargetDir $dir) $SourceRoot
    }
}

function Find-CSharpCompiler {
    $candidates = @(
        (Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'),
        (Join-Path $env:WINDIR 'Microsoft.NET\Framework\v4.0.30319\csc.exe')
    )
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
    }
    $command = Get-Command csc.exe -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }
    throw 'The .NET Framework C# compiler (csc.exe) was not found; install .NET Framework 4.x.'
}

function Build-Launcher([string]$SourceRoot, [string]$TargetDir) {
    $sourceFile = Join-Path $SourceRoot 'installer\launcher\JarvisPilotSetup.cs'
    if (-not (Test-Path -LiteralPath $sourceFile -PathType Leaf)) {
        throw "Launcher source is missing: $sourceFile"
    }
    $csc = Find-CSharpCompiler
    $output = Join-Path $TargetDir 'JarvisPilotSetup.exe'
    $arguments = @(
        '/nologo', '/optimize+', '/target:exe', '/platform:anycpu',
        "/out:$output"
    )
    $manifest = Join-Path $SourceRoot 'installer\launcher\JarvisPilotSetup.manifest'
    if (-not (Test-Path -LiteralPath $manifest -PathType Leaf)) {
        throw "Launcher manifest is missing: $manifest"
    }
    $icon = Join-Path $SourceRoot 'app\assets\jarvis.ico'
    if (Test-Path -LiteralPath $icon -PathType Leaf) {
        $arguments += "/win32icon:$icon"
    }
    $arguments += "/win32manifest:$manifest"
    $arguments += $sourceFile
    & $csc @arguments
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $output -PathType Leaf)) {
        throw "Launcher compilation failed with exit code $LASTEXITCODE."
    }
    Write-Host "Built launcher: $output"
}

function Resolve-SigningCertificate {
    if ($CreateSelfSigned) {
        if ($Thumbprint -or $PfxPath) {
            throw 'Use only one of -CreateSelfSigned, -Thumbprint, or -PfxPath.'
        }
        $existing = Get-ChildItem Cert:\CurrentUser\My -CodeSigningCert -ErrorAction SilentlyContinue |
            Where-Object {
                $_.Subject -eq $Subject -and $_.HasPrivateKey -and
                $_.NotAfter -gt (Get-Date).AddDays(30)
            } |
            Sort-Object NotAfter -Descending |
            Select-Object -First 1
        if ($existing) {
            Write-Host "Reusing self-signed certificate $($existing.Thumbprint)."
            $cert = $existing
        } else {
            $notAfter = (Get-Date).AddYears(2)
            $cert = New-SelfSignedCertificate `
                -Type Custom `
                -Subject $Subject `
                -FriendlyName 'Jarvis Pilot Local Development Code Signing' `
                -CertStoreLocation 'Cert:\CurrentUser\My' `
                -KeyAlgorithm RSA `
                -KeyLength 3072 `
                -HashAlgorithm SHA256 `
                -KeyUsage DigitalSignature `
                -KeyExportPolicy NonExportable `
                -NotAfter $notAfter `
                -TextExtension @('2.5.29.37={text}1.3.6.1.5.5.7.3.3')
            Write-Host "Created local self-signed certificate $($cert.Thumbprint) (private key is non-exportable)."
        }
        return $cert
    }

    if ($Thumbprint) {
        if ($PfxPath) { throw 'Use only one of -Thumbprint or -PfxPath.' }
        $clean = ($Thumbprint -replace '[^0-9A-Fa-f]', '').ToUpperInvariant()
        if ($clean.Length -ne 40) { throw 'Thumbprint must be a 40-character SHA-1 certificate thumbprint.' }
        $cert = Get-ChildItem Cert:\CurrentUser\My | Where-Object { $_.Thumbprint -eq $clean } | Select-Object -First 1
        if (-not $cert) { throw "No certificate with thumbprint $clean exists in Cert:\CurrentUser\My." }
        if (-not $cert.HasPrivateKey) { throw "Certificate $clean has no private key in Cert:\CurrentUser\My." }
        return $cert
    }

    if ($PfxPath) {
        $resolved = (Resolve-Path -LiteralPath $PfxPath -ErrorAction Stop).Path
        $importArgs = @{
            FilePath = $resolved
            CertStoreLocation = 'Cert:\CurrentUser\My'
        }
        if ($PfxPassword) { $importArgs.Password = $PfxPassword }
        $imported = Import-PfxCertificate @importArgs
        if (-not $imported) { throw "Import-PfxCertificate returned no certificate for $resolved." }
        $cert = Get-ChildItem Cert:\CurrentUser\My | Where-Object { $_.Thumbprint -eq $imported.Thumbprint } | Select-Object -First 1
        if (-not $cert -or -not $cert.HasPrivateKey) {
            throw "The imported PFX certificate has no usable private key."
        }
        Write-Host "Imported signing certificate $($cert.Thumbprint) into Cert:\CurrentUser\My."
        return $cert
    }

    throw 'Choose a signing identity: -Thumbprint <sha1>, -PfxPath <file>, or -CreateSelfSigned.'
}

if (-not $OutDir) {
    $OutDir = Join-Path $repo 'dist\JarvisPilot'
}
Assert-SafeOutDir $repo $OutDir
$outFull = Get-FullPath $OutDir

if (Test-Path -LiteralPath $outFull) {
    if (-not $Force) {
        throw "Output folder already exists: $outFull (pass -Force to rebuild it)."
    }
    Remove-Item -LiteralPath $outFull -Recurse -Force
}
New-Item -ItemType Directory -Path $outFull -Force | Out-Null

Write-Host "Staging release in $outFull"
Copy-ReleaseTree $repo $outFull
Build-Launcher $repo $outFull

$cert = Resolve-SigningCertificate
if ($cert.NotAfter -lt (Get-Date)) {
    throw "Signing certificate $($cert.Thumbprint) expired on $($cert.NotAfter)."
}
Write-Host "Signing with: $($cert.Subject) [$($cert.Thumbprint)]"

$targets = @(
    Get-ChildItem -LiteralPath $outFull -Recurse -File |
        Where-Object { $_.Extension -eq '.ps1' -or $_.Extension -eq '.exe' } |
        Sort-Object FullName
)
if (-not $targets) { throw 'No signable .ps1 or .exe files were staged.' }

foreach ($file in $targets) {
    $signArgs = @{
        FilePath = $file.FullName
        Certificate = $cert
        HashAlgorithm = 'SHA256'
        ErrorAction = 'Stop'
    }
    if ($TimestampServer) {
        $signArgs.TimestampServer = $TimestampServer
    }
    $result = Set-AuthenticodeSignature @signArgs
    $relative = $file.FullName.Substring($outFull.Length).TrimStart('\')
    Write-Host ("  signed {0} ({1})" -f $relative, $result.Status)
}

$isSelfSigned = ($cert.Subject -eq $cert.Issuer)
$failures = @()
foreach ($file in $targets) {
    $check = Get-AuthenticodeSignature -LiteralPath $file.FullName
    $relative = $file.FullName.Substring($outFull.Length).TrimStart('\')
    $signerThumbprint = ''
    if ($check.SignerCertificate) {
        $signerThumbprint = $check.SignerCertificate.Thumbprint
    }
    $timestamp = ''
    if ($check.TimeStamperCertificate) {
        $timestamp = " timestamp=$($check.TimeStamperCertificate.Thumbprint)"
    }
    $signerMatches = ($signerThumbprint -eq $cert.Thumbprint)
    # A local self-signed certificate is not in the trusted root store, so
    # Windows reports UnknownError ("terminated in a root certificate which is
    # not trusted"). The signature itself is still cryptographically checked:
    # tampering or a missing signature produces HashMismatch / NotSigned instead.
    $localSelfSignedOk = (
        $isSelfSigned -and
        $check.Status -eq 'UnknownError' -and
        $signerMatches -and
        $check.SignatureType -eq 'Authenticode' -and
        $check.StatusMessage -like '*not trusted by the trust provider*'
    )
    $trustedOk = ($check.Status -eq 'Valid' -and $signerMatches)
    $statusNote = $check.Status
    if ($localSelfSignedOk -and -not $trustedOk) {
        $statusNote = "$($check.Status) (local self-signed; not trusted on other PCs)"
    }
    Write-Host ("  verify {0}: {1} signer={2}{3}" -f $relative, $statusNote, $signerThumbprint, $timestamp)
    if (-not ($trustedOk -or $localSelfSignedOk)) {
        $failures += "$relative -> $($check.Status) ($($check.StatusMessage))"
    } elseif ($TimestampServer -and -not $check.TimeStamperCertificate) {
        $failures += "$relative -> no timestamp from $TimestampServer"
    }
}
if ($failures.Count -gt 0) {
    throw ("Signature verification failed:`n  " + ($failures -join "`n  "))
}

$launcher = Join-Path $outFull 'JarvisPilotSetup.exe'
if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
    throw 'The staged release does not contain JarvisPilotSetup.exe.'
}
Write-Host ''
Write-Host "Signed release ready: $outFull" -ForegroundColor Green
Write-Host "Run: $launcher"
if ($isSelfSigned) {
    Write-Warning 'Self-signed signatures verify only on PCs that trust this certificate. SmartScreen reputation requires a real CA-issued code-signing certificate.'
}
