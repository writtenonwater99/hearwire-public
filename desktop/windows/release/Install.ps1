[CmdletBinding()]
param([Parameter(Mandatory)][string]$HearwireRoot)

$ErrorActionPreference = 'Stop'

# Kept identical to install-paths.ps1 so the signed package needs no checkout script.
function Assert-HearwireInstallPath([string]$Path, [bool]$Directory = $false) {
    $itemPath = [IO.Path]::GetFullPath($Path)
    if (!$Directory) {
        Assert-HearwireInstallPath ([IO.Path]::GetDirectoryName($itemPath)) $true
    } else {
        $parent = [IO.Path]::GetDirectoryName($itemPath)
        if ($parent) { Assert-HearwireInstallPath $parent $true }
    }
    $item = $null
    try { $item = Get-Item -LiteralPath $itemPath -Force -ErrorAction Stop }
    catch [System.Management.Automation.ItemNotFoundException] {}
    if ($item -and (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
                    $item.PSIsContainer -ne $Directory)) {
        throw "Inspect the linked or unexpected Hearwire path before continuing: $itemPath"
    }
}

function Get-HearwireProfileFolder([string]$Name) {
    $value = [Environment]::GetEnvironmentVariable($Name)
    if (!$value -or ![IO.Path]::IsPathRooted($value) -or $value.StartsWith('\\')) {
        throw "Sign in to a normal Windows profile with a local $Name folder, then run this installer again."
    }
    return [IO.Path]::GetFullPath($value)
}

$localData = Get-HearwireProfileFolder 'LOCALAPPDATA'
$roamingData = Get-HearwireProfileFolder 'APPDATA'
$checkout = (Resolve-Path -LiteralPath $HearwireRoot).Path
try {
    Assert-HearwireInstallPath $checkout $true
} catch {
    throw "Pass the Hearwire checkout's own folder, not a link to it, as -HearwireRoot. $($_.Exception.Message)"
}
$python = Join-Path $checkout '.venv\Scripts\python.exe'
$pythonw = Join-Path $checkout '.venv\Scripts\pythonw.exe'
$launcher = Join-Path $checkout 'desktop\windows\launch.py'
$loop = Join-Path $checkout 'desktop\windows\loop.py'
$acl = Join-Path $checkout 'windows_acl.py'
foreach ($required in @($python, $pythonw, $launcher, $loop, $acl)) {
    if (!(Test-Path -LiteralPath $required -PathType Leaf)) {
        throw 'Update your editable Windows Hearwire installation using SETUP.md, then run this installer again.'
    }
    Assert-HearwireInstallPath $required
}
# The shortcut runs this checkout's Python each sign-in. Only the user, SYSTEM and
# Administrators may be able to change what it starts. This check changes nothing.
& $python -I -B $acl --check $checkout $python $pythonw $launcher $loop $acl
if ($LASTEXITCODE -ne 0) {
    throw ('Other accounts can change this Hearwire checkout. Rerun its install.ps1, or run "hearwire doctor" ' +
           'and apply the windows.acl.checkout repair, then run this installer again.')
}
& $python -c 'import tkinter'
if ($LASTEXITCODE -ne 0) { throw 'The Hearwire Python environment needs Tk to open tray windows.' }

$install = Join-Path $localData 'Programs\Hearwire Tray'
$programs = Join-Path $roamingData 'Microsoft\Windows\Start Menu\Programs'
$profileFolder = Join-Path $localData 'Hearwire'
$config = Join-Path $profileFolder 'tray.json'
$link = Join-Path $programs 'Hearwire Tray.lnk'
$record = Join-Path $install 'startup-command.txt'
$copies = @('Hearwire.ico', 'VERSION.txt', 'Uninstall.ps1')
foreach ($folder in @($install, $programs, $profileFolder)) {
    Assert-HearwireInstallPath $folder $true
}
foreach ($file in @($link, $record, $config, ($config + '.dpapi')) + ($copies | ForEach-Object { Join-Path $install $_ })) {
    Assert-HearwireInstallPath $file
}
New-Item -ItemType Directory -Force -Path $install, $programs, $profileFolder | Out-Null
# Give the launcher folder and tray profile the same private DACL install.ps1 uses. The repair
# refuses links, shared hard links and unexpected owners. Afterwards only the user, SYSTEM and
# Administrators can add or replace the files written below.
& $python -I -B $acl --repair $install $profileFolder
if ($LASTEXITCODE -ne 0) { throw 'Resolve the reported Hearwire Tray folder issue, then run this installer again.' }
foreach ($name in $copies) {
    $target = Join-Path $install $name
    Assert-HearwireInstallPath $target
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination $target -Force
}

Assert-HearwireInstallPath $link
$start = New-Object -ComObject WScript.Shell
$shortcut = $start.CreateShortcut($link)
$shortcut.TargetPath = $pythonw
$shortcut.Arguments = '"{0}" --config "{1}"' -f $launcher, $config
$shortcut.WorkingDirectory = $checkout
$shortcut.Description = 'Hearwire Tray'
$shortcut.IconLocation = (Join-Path $install 'Hearwire.ico') + ',0'
$shortcut.Save()

function Quote-Argument([string]$value) {
    if ($value.Contains(' ')) { return '"' + $value + '"' }
    return $value
}
$runCommand = (Quote-Argument $pythonw), (Quote-Argument $launcher), '--config', (Quote-Argument $config), '--sign-in' -join ' '
Assert-HearwireInstallPath $record
$runCommand | Set-Content -LiteralPath $record -Encoding UTF8
Write-Output 'Open Hearwire Tray from Start.'
