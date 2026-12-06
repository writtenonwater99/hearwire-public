# Install the committed Windows checkout into a separate Linux working tree.
$ErrorActionPreference = "Stop"
$checkoutRoot = Split-Path -Parent $PSScriptRoot  # this script lives in core/
if ($args -contains "--hub-speaker") {
    throw "Run the local speaker option with sh install.sh in the Linux hub checkout. This wrapper does not change the WSL local speaker role."
}
if (!(Get-Command wsl.exe -ErrorAction SilentlyContinue)) {
    throw "needs: admin, restart. Ask the owner to run wsl --install, restart, and finish distro setup."
}
$marker = Join-Path $checkoutRoot ".wsl-hub"
. "$PSScriptRoot/install-paths.ps1"  # beside this script in core/
Assert-HearwireInstallPath $marker
$selection = @()
if (Test-Path -LiteralPath $marker) {
    $selection = @("-d", (Get-Content -LiteralPath $marker -Raw).Trim())
}
$target = if ($selection.Count) { $selection[1] } else { "the default distro (marked * in wsl --list --verbose)" }
Write-Output "Hub checkout in ${target}: ~/hearwire-main."
if ($args -contains "--uninstall") {
    Write-Output "Would stop and remove this checkout's WSL hub services and clean up its Windows distro marker."
} else {
    Write-Output "Services: the Linux hub API requires git, uv and a systemd user session."
    if ($args -contains "--no-speaker") {
        Write-Output "Renderer: API only. No local speech models or phone rendering service."
    } else {
        Write-Output "Renderer: install voice models and a headless phone rendering service. FFmpeg is required."
    }
    if ($args -contains "--no-hooks") { Write-Output "Hooks: none (--no-hooks)." }
    else { Write-Output "Hooks: back up and merge settings for detected Claude Code and Codex installations inside this distro." }
    Write-Output "Other machines need SSH into the distro. Windows OpenSSH Server and forwarding need admin. With Tailscale inside WSL, initial install/sshd setup may need admin and tailscale up needs login."
    Write-Output "Inside WSL verify: systemctl --user show-environment. For Tailscale run tailscale up (needs: login), then tailscale serve --bg --https=8443 http://127.0.0.1:3790."
    Write-Output "On Ubuntu check systemctl status ssh. Installing openssh-server or enabling ssh needs: admin. See SETUP.md for the Windows jump-host alternative (needs: admin)."
}
if ($args -contains "--hub") { throw "Install the WSL main with --hub-serve. Run a separate Windows speaker install with --hub HOST." }
if ($args -contains "--dry-run") {
    wsl.exe --list --verbose
    if ($LASTEXITCODE) { throw "Run wsl --list --verbose. Enabling WSL needs admin and a restart." }
    Write-Output "Dry run: no distro started."
    exit 0
}
if ($args -notcontains "--uninstall") {
    $aclScript = Join-Path $checkoutRoot "windows_acl.py"
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        & py.exe -3 -I -B $aclScript --repair $checkoutRoot "$HOME/.hearwire"
    } elseif (Get-Command uv -ErrorAction SilentlyContinue) {
        $hostPython = uv python find --system 3.12
        if ($LASTEXITCODE) { throw "No Windows Python 3.12 was found for checkout permission repair. Run: uv python install 3.12" }
        & $hostPython -I -B $aclScript --repair $checkoutRoot "$HOME/.hearwire"
    } else {
        $hostPython = Get-Command python.exe -ErrorAction SilentlyContinue
        if (!$hostPython -or $hostPython.Source -like '*\Microsoft\WindowsApps\python.exe') {
            throw "No Windows Python was found for checkout permission repair. With uv on PATH, run: uv python install 3.12"
        }
        & $hostPython.Source -I -B $aclScript --repair $checkoutRoot "$HOME/.hearwire"
    }
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
}
if ($args -contains "--uninstall" -and !$selection.Count) {
    throw "No recorded distro for this checkout. Inspect the original Linux installation."
}
$distro = wsl.exe @selection --exec printenv WSL_DISTRO_NAME
if ($LASTEXITCODE -or !$distro) { throw "Could not identify the WSL distro." }
$distro = ($distro -replace [char]0, '').Trim()
$recorded = if ($selection.Count) { $selection[1] } else { $null }
$wasRecorded = $selection.Count -gt 0
if ($wasRecorded -and $recorded -ne $distro) { throw "The recorded WSL distro no longer matches." }
$selection = @("-d", $distro)
$voiceSourceIndex = [array]::IndexOf($args, "--voices-from")
if ($voiceSourceIndex -ge 0 -and $args -notcontains "--uninstall" -and $args -notcontains "--no-speaker") {
    if ($voiceSourceIndex + 1 -ge $args.Count -or $args[$voiceSourceIndex + 1] -like "--*") {
        throw "Pass a folder after --voices-from."
    }
    $voiceSource = $args[$voiceSourceIndex + 1]
    if (!$voiceSource.StartsWith("/")) {
        $windowsVoiceSource = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($voiceSource)
        $linuxVoiceSource = wsl.exe @selection --exec wslpath -a $windowsVoiceSource
        if ($LASTEXITCODE -or !$linuxVoiceSource) { throw "Could not locate the voice folder inside WSL." }
        $args[$voiceSourceIndex + 1] = $linuxVoiceSource.TrimEnd()
    }
}
if (!$wasRecorded) {
    Assert-HearwireInstallPath $marker
    $temporary = "$marker." + [guid]::NewGuid()
    $stream = [IO.File]::Open($temporary, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
    try {
        try {
            $bytes = [Text.Encoding]::UTF8.GetBytes($distro)
            $stream.Write($bytes, 0, $bytes.Length)
        } finally { $stream.Dispose() }
        Assert-HearwireInstallPath $marker
        [IO.File]::Move($temporary, $marker)
    } finally { [IO.File]::Delete($temporary) }
}
if ($args -notcontains "--uninstall") {
    wsl.exe @selection --exec sh -c 'command -v git >/dev/null'
    if ($LASTEXITCODE) { throw "Inside Ubuntu WSL: sudo apt-get install git (needs: admin)." }
    if ($args -notcontains "--no-speaker") {
        wsl.exe @selection --exec sh -c 'command -v ffmpeg >/dev/null || test -x ~/.local/bin/ffmpeg'
        if ($LASTEXITCODE) { throw "Install FFmpeg inside WSL. On Ubuntu: sudo apt-get install ffmpeg (needs: admin)." }
    }
    wsl.exe @selection --exec sh -c 'command -v uv >/dev/null || test -x ~/.local/bin/uv'
    if ($LASTEXITCODE) { throw "uv was not found inside WSL. If pipx is installed there, run: pipx install uv. Otherwise see SETUP.md, Install and repair loop." }
    wsl.exe @selection --exec sh -c 'systemctl --user show-environment >/dev/null'
    if ($LASTEXITCODE) { throw "Enable systemd in /etc/wsl.conf and restart WSL (needs: admin, restart). See SETUP.md." }
}

if ($args -contains "--uninstall") {
    wsl.exe @selection --exec sh -c 'test ! -L ~/hearwire-main && test ! -L ~/hearwire-main/.git'
    if ($LASTEXITCODE) { throw "Inspect the linked WSL checkout before continuing." }
    $owner = wsl.exe @selection --cd '~/hearwire-main' --exec git config --local --get hearwire.source
    if (!$owner -or $owner.Trim() -ne $checkoutRoot) { throw "WSL checkout belongs to another Windows installation." }
    wsl.exe @selection --cd '~/hearwire-main' --exec sh install.sh @args
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
    Assert-HearwireInstallPath $marker
    if (Test-Path -LiteralPath $marker) { Remove-Item -LiteralPath $marker }
    exit 0
}
$temporary = Join-Path ([IO.Path]::GetTempPath()) ("hearwire-" + [guid]::NewGuid())
Assert-HearwireInstallPath $temporary $true
New-Item -ItemType Directory -Path $temporary | Out-Null
$bundle = Join-Path $temporary "hearwire.bundle"
try {
    git -C $checkoutRoot bundle create $bundle HEAD
    if ($LASTEXITCODE) { throw "Could not package the committed checkout." }
    $linuxPath = wsl.exe @selection --exec wslpath -a $bundle
    if ($LASTEXITCODE) { throw "Could not locate bundle inside WSL." }
    $setup = 'set -eu
cd
test ! -L hearwire-main && test ! -L hearwire-main/.git || {
    echo "Inspect the linked WSL checkout before continuing." >&2; exit 1; }
if [ ! -e hearwire-main ]; then
    git clone "$1" hearwire-main
    git -C hearwire-main config --local hearwire.source "$2"
else
    test -d hearwire-main/.git
    test -z "$(find hearwire-main/.git -type l -print -quit)" || {
        echo "Inspect the linked Git metadata before continuing." >&2; exit 1; }
    test "$(git -C hearwire-main rev-parse --show-toplevel)" = "$HOME/hearwire-main"
    test "$(git -C hearwire-main config --local --get hearwire.source)" = "$2" || {
        echo "Inspect the existing checkout and record its Windows owner before reusing it." >&2; exit 1; }
    test -z "$(git -C hearwire-main status --porcelain)" || { echo "WSL checkout is dirty" >&2; exit 1; }
    git -C hearwire-main fetch "$1" HEAD
    git -C hearwire-main merge-base --is-ancestor HEAD FETCH_HEAD
    git -C hearwire-main merge --ff-only FETCH_HEAD
fi
cd hearwire-main
shift 2
export PATH="$HOME/.local/bin:$PATH"
exec sh install.sh "$@"
# Windows pipeline newline'
    # Send the script on stdin to keep shell syntax separate from Windows argv.
    $setup.Replace("`r", "").TrimEnd() | wsl.exe @selection --exec sh -s -- $linuxPath $checkoutRoot @args
    if ($LASTEXITCODE) { throw "WSL hub installer failed. Inspect the distro prerequisites above." }
} finally {
    if (Test-Path -LiteralPath $bundle) { Remove-Item -LiteralPath $bundle }
    [IO.Directory]::Delete($temporary)
}
