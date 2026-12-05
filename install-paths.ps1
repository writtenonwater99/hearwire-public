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
