param(
    [Parameter(Mandatory = $true)][string]$Path,
    [Parameter(Mandatory = $true)][string]$Target,
    [string]$Arguments = "",
    [string]$WorkingDirectory = "",
    [int]$WindowStyle = 1,
    [string]$Description = "",
    [string]$IconLocation = ""
)

$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($Path)
$shortcut.TargetPath = $Target
if ($Arguments) { $shortcut.Arguments = $Arguments }
if ($WorkingDirectory) { $shortcut.WorkingDirectory = $WorkingDirectory }
$shortcut.WindowStyle = $WindowStyle
if ($Description) { $shortcut.Description = $Description }
if ($IconLocation) { $shortcut.IconLocation = $IconLocation }
$shortcut.Save()
