# Hearwire installer for Windows. Needs no admin rights and can be rerun.
#
# If PowerShell answers "running scripts is disabled on this system", do not change the machine
# policy. Start the script with a bypass that applies to this one process only:
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 --dry-run
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 [--hub HOST] [--no-hooks | --no-speaker] [--voices-from DIR]
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 --uninstall
$ErrorActionPreference = "Stop"
. "$PSScriptRoot/core/install-paths.ps1"
Set-Location -LiteralPath $PSScriptRoot
$py = Join-Path $PSScriptRoot ".venv/Scripts/python.exe"
$usage = "Usage: install.ps1 [--dry-run] [--uninstall] [--no-hooks] [--no-instructions] [--no-speaker] [--no-app] [--no-stt] [--hub HOST | --hub-serve [--hub-speaker] [--hub-url URL]] [--voices-from DIR] [--app-from FILE]"
$switches = @("--dry-run", "--uninstall", "--no-hooks", "--no-instructions", "--no-speaker", "--no-app", "--no-stt", "--hub-serve", "--hub-speaker")
$options = @{}
$installArgs = @()
for ($i = 0; $i -lt $args.Count; $i++) {
    $token = [string]$args[$i]
    if ($token -cin @("--help", "-h")) { Write-Output $usage; exit 0 }
    if ($switches -ccontains $token) {
        $options[$token] = $true
        $installArgs += $token
        continue
    }
    $parts = $token -split "=", 2
    $key = $parts[0]
    if ($key -cnotin @("--hub", "--hub-url", "--voices-from", "--app-from")) { throw "Unknown installer option '$token'. $usage" }
    if ($parts.Count -gt 1) { $value = $parts[1] } else {
        $i++
        $value = $args[$i]
    }
    if ([string]::IsNullOrWhiteSpace($value) -or $value.StartsWith("-")) { throw "$key needs a value. $usage" }
    if ($key -eq "--hub" -and $value -cnotmatch '\A[A-Za-z0-9_][A-Za-z0-9_.@-]*\z') {
        throw "--hub needs an SSH alias or user@hostname. Put SSH options in your SSH configuration."
    }
    if ($key -eq "--hub-url") {
        # Keep this credential-free origin check available before a Python or WSL download.
        $uri = $null
        if ($value -notmatch '\Ahttps?://[^/?#@\\\s\x00-\x1f]+\z' -or
                ![Uri]::TryCreate($value, [UriKind]::Absolute, [ref]$uri) -or
                !$uri.Host -or $uri.Port -eq 0 -or ($uri.Scheme -ne "https" -and !$uri.IsLoopback)) {
            throw "--hub-url needs an HTTPS origin without a path. HTTP is allowed only on loopback."
        }
        # Uri rewrites "loopback" to "localhost" and expands abbreviated IPv4 forms.
        # The pairing protocol accepts localhost or literal loopback IP addresses.
        if ($uri.Scheme -eq "http" -and $uri.HostNameType -ne [UriHostNameType]::IPv6 -and
                $value -notmatch ('\Ahttp://' + [regex]::Escape($uri.Host) + '(?::[0-9]+)?\z')) {
            throw "--hub-url needs an explicit loopback address for HTTP."
        }
    }
    $options[$key] = $value
    $installArgs += $key, $value
}
$dry = $options.ContainsKey("--dry-run")
$uninstall = $options.ContainsKey("--uninstall")
$noSpeaker = $options.ContainsKey("--no-speaker")
if (!$uninstall -and $options.ContainsKey("--hub-url") -and !$options.ContainsKey("--hub-serve")) {
    throw "--hub-url sets the pairing address for --hub-serve. To join an existing hub use --hub HOST."
}
$nativeHub = $options.ContainsKey("--hub-speaker")
if ($nativeHub -and (!$options.ContainsKey("--hub-serve") -or $uninstall)) {
    throw "--hub-speaker requires --hub-serve when installing. To remove a native hub, use --uninstall."
}
if ($options.ContainsKey("--hub-serve")) {
    if ($options.ContainsKey("--hub")) { throw "Choose --hub HOST to join a hub or --hub-serve to host one." }
    if (!$nativeHub) {
        & "$PSScriptRoot/core/install-wsl-hub.ps1" @installArgs
        exit $LASTEXITCODE
    }
}
$architecture = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
if (!$uninstall -and ($architecture -ne "AMD64" -or [Environment]::OSVersion.Version.Major -lt 10)) {
    [Console]::Error.WriteLine("Hearwire's native installer requires x64 Windows 10 or 11.")
    exit 1
}
# Longest relative path in the locked Windows wheels. Allow 259 UTF-16 units
# under legacy Win32 path handling, including the separator after the checkout.
$wheelPath = '.venv\Lib\site-packages\torch-2.15.0.dist-info\licenses\third_party\cudnn_frontend\python\cudnn\moe_ep\_megamoe_backend\cutedsl_src\LICENSE.Apache-2.0'
$maxLegacyCheckout = 259 - 1 - $wheelPath.Length
if (!$uninstall -and $PSScriptRoot.Length -gt $maxLegacyCheckout) {
    $fileSystemPolicy = Get-ItemProperty -LiteralPath 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem' -Name LongPathsEnabled -ErrorAction SilentlyContinue
    if ($fileSystemPolicy.LongPathsEnabled -ne 1) {
        $shortPath = Join-Path $env:USERPROFILE 'hw'
        $example = if ($shortPath.Length -le $maxLegacyCheckout -and $shortPath -notmatch '[^\x00-\x7f]') { " such as $shortPath" } else { "" }
        throw "This checkout is too long for the locked Windows packages with legacy path handling ($($PSScriptRoot.Length) UTF-16 units; maximum $maxLegacyCheckout). Clone into a shorter permanent, user-writable ASCII path$example and run the dry run there."
    }
}
$uv = [bool](Get-Command uv -ErrorAction SilentlyContinue)
$uvHelp = "uv was not found on PATH. Ask before accepting any winget terms, then run: winget install --id astral-sh.uv -e --scope user. Open a new PowerShell and rerun the installer."
Assert-HearwireInstallPath $py
$route = $options["--hub"]
$configPath = Join-Path $PSScriptRoot "config.local.json"
$saved = $null
if (!$uninstall -and (Test-Path -LiteralPath $configPath)) {
    Assert-HearwireInstallPath $configPath
    try {
        $saved = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json -ErrorAction Stop
    } catch { throw "Cannot read config.local.json as a JSON object. Review it before setup." }
    if ($saved -isnot [PSCustomObject]) { throw "config.local.json must contain a JSON object." }
    if (!$route) { $route = $saved.hub }
    if ($route -and ($route -isnot [string] -or $route -cnotmatch '\A[A-Za-z0-9_][A-Za-z0-9_.@-]*\z')) {
        throw "The saved hub must be an SSH alias or user@hostname."
    }
}
if ($noSpeaker -and !$route -and !$uninstall -and !$nativeHub) { throw "--no-speaker needs --hub HOST or a hub saved in config.local.json." }

# Check eligibility before downloading Python or changing the checkout or state.
$nativePython = $null
if ($nativeHub) {
    if (Test-Path -LiteralPath $py) {
        $nativePython = $py
    } elseif ($uv) {
        $nativePython = uv python find --offline --system 3.12
        if ($LASTEXITCODE) { $nativePython = $null }
    }
    if (!$nativePython -and $dry) {
        $available = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($available -and $available.Source -notlike '*\Microsoft\WindowsApps\*') {
            & $available.Source -I -B -c "import sys; sys.exit(sys.version_info < (3, 12))"
            if ($LASTEXITCODE -eq 0) { $nativePython = $available.Source }
        }
    }
    if (!$nativePython) {
        if (!$uv) { Write-Output $uvHelp }
        throw "A native hub needs Python 3.12 before it can check eligibility. Run uv python install 3.12, then rerun the dry run."
    }
}

if ($dry) {
    if (!$uninstall) {
        if ($uv) { Write-Output "uv: found" } else { Write-Output $uvHelp }
    }
    if (Test-Path $py) {
        Write-Output ".venv: present"
        & $py -B core/install_user.py @installArgs
        exit $LASTEXITCODE
    }
    if ($uninstall) {
        Write-Output "Dry run: would remove services owned by this checkout with an existing Python."
        if ($options.ContainsKey("--no-hooks")) { Write-Output "Hooks: none (--no-hooks)." }
        else { Write-Output "Hooks: remove this checkout's entries and keep unrelated settings." }
        Write-Output "Would keep backups, config.local.json, models and the checkout."
        exit 0
    }
    Write-Output ".venv: would install Python 3.12 and the locked packages for this checkout."
    if ($nativeHub) {
        & $nativePython -B core/install_user.py @installArgs
        exit $LASTEXITCODE
    }
    # Use an existing interpreter for the same detailed plan as a warm install. Avoid Store aliases.
    $available = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($available -and $available.Source -notlike '*\Microsoft\WindowsApps\*' -and (Test-Path -LiteralPath "core/install_user.py")) {
        & $available.Source -I -B -c "import sys; sys.exit(sys.version_info < (3, 12))"
        if ($LASTEXITCODE -eq 0) {
            & $available.Source -B core/install_user.py @installArgs
            exit $LASTEXITCODE
        }
    }
    Write-Output "Dry run: nothing is changed."
    if ($route) { Write-Output "Hub: $route (configured SSH route)." } else { Write-Output "Hub: none (standalone)." }
    if ($noSpeaker) {
        Write-Output "Speaker: none on this machine. No local models or speaker task; agents send replies to the hub."
        if ($saved.device -and $saved.local_speaker -ne $false) { Write-Output "The previous local speaker would be retired." }
    } else {
        Write-Output "Speaker: use the local audio output, download missing voice models, and register a per-user speaker task at logon."
        Write-Output "Tuned voices: would verify and install four states (use --voices-from DIR for local files) and the Pocket English playback model."
        if (-not $options.ContainsKey("--no-stt")) { Write-Output "Speech recognition: would verify or download local English Whisper (small.en; use --no-stt to skip)." }
        if (-not $options.ContainsKey("--no-app")) { Write-Output "Desktop app: would install Hearwire Tray with its signed Python runtime and Start Menu shortcut (use --no-app to skip)." }
        if ($route) { Write-Output "Relay: register a per-user hub relay task at logon." }
        Write-Output "Playback: play one test line and ask whether you heard it."
    }
    if ($options.ContainsKey("--no-hooks")) {
        Write-Output "Hooks: none (--no-hooks)."
    } else {
        $detected = 0
        foreach ($agent in @("claude", "codex")) {
            if ($agent -eq "claude") { $directory = $env:CLAUDE_CONFIG_DIR; $file = "settings.json"; $note = "CLAUDE.md" }
            else { $directory = $env:CODEX_HOME; $file = "hooks.json"; $note = "AGENTS.md" }
            if (!$directory) { $directory = Join-Path $env:USERPROFILE ".$agent" }
            if ((Test-Path -LiteralPath $directory) -or (Get-Command $agent -CommandType Application -ErrorAction SilentlyContinue)) {
                $detected++
                Write-Output "Hooks: back up existing settings and merge $agent hooks into $(Join-Path $directory $file)."
                if ($options.ContainsKey("--no-instructions")) {
                    Write-Output "Agent notes: skip adding the note and remove obsolete Hearwire wording from $(Join-Path $directory $note)."
                } else { Write-Output "Agent notes: add the Hearwire note to $(Join-Path $directory $note)." }
            }
        }
        if (!$detected) { Write-Output "Hooks: no Claude Code or Codex detected. Review other adapters with hearwire agents or pipe a final reply into hearwire say." }
    }
    exit 0
}
if ($uninstall -and -not (Test-Path -LiteralPath $py)) {
    $interpreter = $null
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        & py.exe -3 -B core/install_user.py @installArgs
        $rc = $LASTEXITCODE
        if (-not $rc -and (Test-Path -LiteralPath "core/desktop_install.py") -and -not $env:HW_MATRIX_CHECKOUT) {
            & py.exe -3 -B core/desktop_install.py --uninstall @installArgs
        }
        exit $rc
    }
    if ($uv) {
        $interpreter = uv python find --offline --system 3.12
        if ($LASTEXITCODE) { $interpreter = $null }
    }
    if (-not $interpreter) {
        $systemPython = Get-Command python.exe -ErrorAction SilentlyContinue
        if ($systemPython -and $systemPython.Source -notlike '*\Microsoft\WindowsApps\python.exe') {
            $interpreter = $systemPython.Source
        }
    }
    if (-not $interpreter) {
        throw "Python was not found. With uv on PATH, run: uv python install 3.12. Then rerun this command with --uninstall."
    }
    & $interpreter -B core/install_user.py @installArgs
    $rc = $LASTEXITCODE
    if (-not $rc -and (Test-Path -LiteralPath "core/desktop_install.py") -and -not $env:HW_MATRIX_CHECKOUT) {
        & $interpreter -B core/desktop_install.py --uninstall @installArgs
    }
    exit $rc
}
if (-not $uninstall) {
    if (-not $uv) { throw $uvHelp }
    if ($nativeHub) {
        $interpreter = $nativePython
    } else {
        $interpreter = uv python find --system 3.12
        if ($LASTEXITCODE) {
            uv python install 3.12
            if ($LASTEXITCODE) { throw "Python 3.12 is missing and uv could not download it. Check the uv error above, then run: uv python install 3.12" }
            $interpreter = uv python find --system 3.12
            if ($LASTEXITCODE) { exit $LASTEXITCODE }
        }
    }
    & $interpreter -B core/install_user.py --check-options @installArgs
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
    if ($nativeHub) {
        & $interpreter -I -B core/windows_acl.py --repair $PSScriptRoot
    } else {
        & $interpreter -I -B core/windows_acl.py --repair $PSScriptRoot "$HOME/.hearwire"
    }
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
    if (-not (Test-Path -LiteralPath $py)) {
        uv venv --python 3.12 .venv
        if ($LASTEXITCODE) { exit $LASTEXITCODE }
    }
    uv sync --locked --inexact --only-group install --no-build --link-mode copy
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
    if ((-not $noSpeaker -or $nativeHub) -and -not $options.ContainsKey("--no-stt")) {
        uv sync --locked --inexact --no-default-groups --group install --no-build-isolation --extra dictation --link-mode copy
        if ($LASTEXITCODE -and ($env:UV_OFFLINE -match '^(1|true|yes|on)$')) {
            uv sync --locked --inexact --no-default-groups --group install --no-build-isolation --link-mode copy
        }
    } else {
        uv sync --locked --inexact --no-default-groups --group install --no-build-isolation --link-mode copy
    }
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
    if ((Test-Path -LiteralPath "core/desktop_install.py") -and -not $env:HW_MATRIX_CHECKOUT) {
        & $py -B -c "import sys; sys.path.insert(0, 'core'); import desktop_install, pathlib; desktop_install.ensure_windows_cli_wrappers(pathlib.Path('.'))"
        if ($LASTEXITCODE) { exit $LASTEXITCODE }
    }
}
& $py -B core/install_user.py @installArgs
$rc = $LASTEXITCODE
if ($rc) { exit $rc }
if ((Test-Path -LiteralPath "core/desktop_install.py") -and -not $dry -and -not $env:HW_MATRIX_CHECKOUT) {
    if ($uninstall) {
        & $py -B core/desktop_install.py --uninstall @installArgs
    } else {
        & $py -B core/desktop_install.py --post-install @installArgs
    }
    exit $LASTEXITCODE
}
exit 0
