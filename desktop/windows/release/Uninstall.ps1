[CmdletBinding(SupportsShouldProcess)]
param(
    [switch]$ForgetConnection,
    [string]$RunKeyPath = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
)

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
        throw "Sign in to a normal Windows profile with a local $Name folder, then run this uninstaller again."
    }
    return [IO.Path]::GetFullPath($value)
}

$localData = Get-HearwireProfileFolder 'LOCALAPPDATA'
$install = Join-Path $localData 'Programs\Hearwire Tray'
$shortcut = Join-Path (Get-HearwireProfileFolder 'APPDATA') 'Microsoft\Windows\Start Menu\Programs\Hearwire Tray.lnk'
$record = Join-Path $install 'startup-command.txt'
$profile = Join-Path $localData 'Hearwire'
# Removing a file through a linked folder would delete the link target's file instead.
Assert-HearwireInstallPath $install $true
Assert-HearwireInstallPath $profile $true
Assert-HearwireInstallPath $shortcut
Assert-HearwireInstallPath $record
if (Test-Path -LiteralPath $record -PathType Leaf) {
    $expected = (Get-Content -LiteralPath $record -Raw).TrimEnd()
    $actual = (Get-ItemProperty -LiteralPath $RunKeyPath -Name 'Hearwire Tray' -ErrorAction SilentlyContinue).'Hearwire Tray'
    if ($expected -and $actual -ceq $expected -and $PSCmdlet.ShouldProcess($RunKeyPath, 'Remove Hearwire Tray value')) {
        Remove-ItemProperty -LiteralPath $RunKeyPath -Name 'Hearwire Tray'
    }
}

$files = @($shortcut)
foreach ($name in @('Hearwire.ico', 'VERSION.txt', 'Uninstall.ps1', 'startup-command.txt')) {
    $files += Join-Path $install $name
}
if (Test-Path -LiteralPath $profile -PathType Container) {
    $profile = (Resolve-Path -LiteralPath $profile).Path
    $profilePrefix = $profile.TrimEnd('\') + '\'
    function Remove-ObsoleteDeliveryFolder([IO.DirectoryInfo]$folder) {
        if (!$folder.FullName.StartsWith($profilePrefix, [StringComparison]::OrdinalIgnoreCase)) {
            return
        }
        if (!($folder.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            foreach ($child in Get-ChildItem -LiteralPath $folder.FullName -Force) {
                if ($child.PSIsContainer) {
                    Remove-ObsoleteDeliveryFolder $child
                } else {
                    Remove-Item -LiteralPath $child.FullName -Force
                }
            }
        }
        [IO.Directory]::Delete($folder.FullName)
    }
    foreach ($folder in Get-ChildItem -LiteralPath $profile -Directory -Filter 'tray.json.delivery-*' -Force) {
        if ($folder.Parent.FullName -ine $profile -or !$PSCmdlet.ShouldProcess($folder.FullName, 'Remove obsolete delivery data')) {
            continue
        }
        Remove-ObsoleteDeliveryFolder $folder
    }
}
if ($ForgetConnection) {
    $config = Join-Path $profile 'tray.json'
    $files += $config, ($config + '.dpapi')
}
foreach ($path in $files) {
    Assert-HearwireInstallPath $path
    if ((Test-Path -LiteralPath $path -PathType Leaf) -and $PSCmdlet.ShouldProcess($path, 'Remove')) {
        Remove-Item -LiteralPath $path -Force
    }
}
if ((Test-Path -LiteralPath $install -PathType Container) -and
        !(Get-ChildItem -LiteralPath $install -Force | Select-Object -First 1) -and
        $PSCmdlet.ShouldProcess($install, 'Remove empty directory')) {
    Remove-Item -LiteralPath $install
}
