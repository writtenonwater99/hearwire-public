#!/bin/sh
# Hearwire installer for macOS, Linux and WSL. Needs no admin rights and can be rerun.
#   sh install.sh --dry-run            show what would happen, change nothing
#   sh install.sh [--hub HOST] [--no-hooks | --no-speaker]
#   sh install.sh --uninstall
set -eu
cd "$(dirname "$0")"

dry=0
uninstall=0
hub_serve=0
hub_speaker=0
agent_only=0
no_hooks=0
no_instructions=0
no_app=0
no_stt=0
hub_host=
hub_url=
wsl_hooks=0
kernel=$(uname -s)
uv_help='uv was not found on PATH. If pipx is installed, run: pipx install uv. Otherwise see SETUP.md, Install and repair loop.'
if [ "$kernel" = Darwin ]; then
  uv_help='uv was not found on PATH. If Homebrew is installed, run: brew install uv. Otherwise see SETUP.md, Install and repair loop.'
fi
fail() {
  printf '%s\n' "$1" >&2
  exit 1
}

# Keep "$@" intact for the Python installer. Check syntax even on a new system
# with no interpreter, before uv can create an environment or download packages.
value_for=
for arg in "$@"; do
  if [ -n "$value_for" ]; then
    case "$arg" in ''|-*) fail "$value_for needs a value. See sh install.sh --help." ;; esac
    arg="$value_for=$arg"
    value_for=
  fi
  case "$arg" in
    -h|--help)
      echo 'Usage: sh install.sh [--dry-run] [--uninstall] [--hub HOST] [--no-speaker] [--no-hooks] [--no-instructions] [--no-app] [--no-stt] [--hub-serve [--hub-speaker]] [--hub-url URL] [--voices-from DIR] [--app-from FILE]'
      if [ "$kernel" = Darwin ]; then
        echo 'On macOS, use --hub-serve --hub-speaker to run the hub and local speaker. Use --no-speaker to omit phone rendering.'
      else
        echo 'With --hub-serve, use --hub-speaker to add a local Linux speaker and --no-speaker to omit phone rendering.'
      fi
      echo 'To change roles, uninstall and install again with a fresh configuration and hub directory.'
      echo 'On WSL, use the detected Windows speaker checkout or install a standalone WSLg speaker.'
      exit 0 ;;
    --hub-serve) hub_serve=1 ;;
    --hub-speaker) hub_speaker=1 ;;
    --hub|--hub-url|--voices-from|--app-from) value_for=$arg ;;
    --hub=) fail '--hub needs an SSH alias or user@hostname.' ;;
    --hub=*) hub_host=${arg#--hub=}
      case "$hub_host" in
        [!a-zA-Z0-9_]*|*[!a-zA-Z0-9_.@-]*) fail '--hub needs an SSH alias or user@hostname.' ;;
      esac ;;
    --hub-url=) fail '--hub-url needs the address to advertise for pairing.' ;;
    --hub-url=*) hub_url=${arg#--hub-url=} ;;
    --voices-from=) fail '--voices-from needs the folder that holds the voice files.' ;;
    --voices-from=*) ;;
    --app-from=) fail '--app-from needs the archive file path.' ;;
    --app-from=*) ;;
    --no-speaker) agent_only=1 ;;
    --no-hooks) no_hooks=1 ;;
    --no-instructions) no_instructions=1 ;;
    --no-app) no_app=1 ;;
    --no-stt) no_stt=1 ;;
    --wsl) wsl_hooks=1 ;;
    --dry-run) dry=1 ;;
    --uninstall) uninstall=1 ;;
    *) fail "Unknown installer argument: $arg. See sh install.sh --help." ;;
  esac
done
[ -z "$value_for" ] || fail "$value_for needs a value. See sh install.sh --help."
mac_hub=0
if [ "$kernel" = Darwin ] && [ "$hub_speaker" = 1 ] && [ "$hub_serve" = 1 ] && [ "$uninstall" = 0 ]; then
  mac_hub=1
fi
if [ "$hub_speaker" = 1 ] && { [ "$hub_serve" = 0 ] || { [ "$kernel" != Linux ] && [ "$mac_hub" = 0 ]; }; }; then
  if [ "$kernel" = Darwin ] && [ "$hub_serve" = 0 ]; then
    fail '--hub-speaker needs --hub-serve.'
  fi
  fail '--hub-speaker requires --hub-serve on Linux.'
fi

case "$kernel" in
  MINGW*|MSYS*|CYGWIN*)
    echo 'This is Windows (Git Bash). Use the Windows installer instead:' >&2
    echo '  powershell -NoProfile -ExecutionPolicy Bypass -File ./install.ps1 '"$*" >&2
    exit 1 ;;
esac

# Check the logical path before entering a venv or asking uv to write into it.
check_directory() {
  case "$1" in /|.) return ;; esac
  check_directory "$(dirname "$1")"
  if [ "$kernel" = Darwin ] && { [ "$1" = /tmp ] || [ "$1" = /var ]; } &&
     [ "$(readlink "$1")" = "private/${1#/}" ]; then
    return
  fi
  if [ -L "$1" ] || { [ -e "$1" ] && [ ! -d "$1" ]; }; then
    printf 'Inspect the linked or unexpected Hearwire path before rerunning: %s\n' "$1" >&2
    exit 1
  fi
}
checkout=$(pwd -L)
if { [ "$dry" = 1 ] || [ "${HEARWIRE_VALIDATE_ARGS:-0}" = 1 ]; } && [ -n "${HEARWIRE_PLAN_ROOT:-}" ]; then
  checkout=$HEARWIRE_PLAN_ROOT
fi
check_directory "$checkout"
check_directory "$checkout/.venv/bin"
check_directory "$checkout/.venv/lib/python3.12/site-packages"

if [ "$uninstall" = 0 ]; then
  if [ "$hub_serve" = 1 ] && { { [ "$kernel" != Linux ] && [ "$mac_hub" = 0 ]; } || [ -n "$hub_host" ] || [ "$wsl_hooks" = 1 ]; }; then
    fail '--hub-serve requires a local Linux hub. Use --hub HOST to connect to an existing hub.'
  fi
  if [ -n "$hub_url" ] && [ "$hub_serve" = 0 ]; then
    fail '--hub-url is for a local hub. Use it with --hub-serve.'
  fi
  if [ "$agent_only" = 1 ] && [ "$hub_serve" = 0 ] && [ -z "$hub_host" ] && [ ! -e "$checkout/config.local.json" ]; then
    fail '--no-speaker needs --hub HOST on a new agent-only installation.'
  fi
fi

# Let the packaged installer reject bad arguments before installing dependencies.
[ "${HEARWIRE_VALIDATE_ARGS:-0}" != 1 ] || exit 0

if [ "$dry" = 0 ] && [ "$hub_serve" = 0 ] && grep -qi microsoft /proc/sys/kernel/osrelease 2>/dev/null; then
  winroot=
  if command -v cmd.exe >/dev/null && command -v wslpath >/dev/null; then
    profile=$(cmd.exe /d /c 'echo %USERPROFILE%' 2>/dev/null | tr -d '\r')
    if [ -n "$profile" ]; then
      marker="$(wslpath -u "$profile")/.hearwire/windows-speaker"
      if [ ! -L "$marker" ] && [ -f "$marker" ]; then
        winroot=$(wslpath -u "$(cat "$marker")")
        [ -f "$winroot/.venv/Scripts/python.exe" ] || winroot=
      fi
    fi
  fi
  # Pre-marker installs registered the checkout's Python in the named speaker task.
  if [ -z "$winroot" ] && command -v powershell.exe >/dev/null; then
    winpython=$(powershell.exe -NoProfile -NonInteractive -Command '
      $a = (Get-ScheduledTask -TaskName "Hearwire speaker" -ErrorAction SilentlyContinue).Actions
      if ($a.Execute -like "*\python.exe") { $a.Execute }
      elseif ($a.Arguments -match "^--headless `"?(.+?\\python.exe)`"? ") { $Matches[1] }
    ' 2>/dev/null | tr -d '\r')
    if [ -n "$winpython" ]; then
      exe=$(wslpath -u "$winpython")
      case "$exe" in */.venv/Scripts/python.exe) [ ! -f "$exe" ] || winroot=${exe%/.venv/Scripts/python.exe} ;; esac
    fi
  fi
  # Older Windows installs only have the speaker state in their own checkout.
  if [ -z "$winroot" ] && [ -f .venv/Scripts/python.exe ] && [ -f heartbeat ]; then
    winroot=$(pwd -P)
  fi
  if [ "$agent_only" = 0 ] && [ -n "$winroot" ] && ! { [ "$uninstall" = 1 ] && [ -x .venv/bin/python ]; }; then
    echo "WSL relay: Windows speaker checkout: $winroot"
    case "$(pwd -P)" in /mnt/[a-zA-Z]/*) ;; *) echo "Run this installer from $winroot" >&2; exit 1 ;; esac
    [ "$(pwd -P)" -ef "$winroot" ] || { echo "Run this installer from $winroot" >&2; exit 1; }
    command -v python3 >/dev/null || { echo 'WSL relay requires python3. Ask before installing it with sudo.' >&2; exit 1; }
    exec python3 -B core/install_user.py --wsl "$@"
  fi
  [ "$agent_only" = 1 ] || echo "WSL standalone: using Linux audio through WSLg (PULSE_SERVER=${PULSE_SERVER:-unset})."
fi

if [ "$uninstall" = 0 ]; then
  arch=$(uname -m)
  case "$kernel" in
    Darwin)
      # sysctl still identifies Apple silicon when the shell runs under Rosetta.
      arm=$(sysctl -n hw.optional.arm64 2>/dev/null || true)
      release=$(sw_vers -productVersion)
      if [ "$arm" != 1 ] || [ "${release%%.*}" -lt 14 ] || [ "$arch" != arm64 ]; then
        fail "Hearwire requires macOS 14 or later on Apple silicon and must be installed from a native arm64 shell."
      fi ;;
    Linux)
      libc=$(getconf GNU_LIBC_VERSION 2>/dev/null || true)
      major=${libc#glibc }
      minor=${major#*.}
      major=${major%%.*}
      minor=${minor%%.*}
      case "$major:$minor" in
        :*|*:|*[!0-9:]*) major=0; minor=0 ;;
      esac
      if { [ "$arch" != x86_64 ] && [ "$arch" != aarch64 ]; } ||
         [ "$major" -lt 2 ] || { [ "$major" -eq 2 ] && [ "$minor" -lt 28 ]; }; then
        fail "Hearwire requires x86-64 or ARM64 Linux with glibc 2.28 or later."
      fi ;;
    *) fail "Hearwire's shell installer requires macOS or Linux (including WSL)." ;;
  esac
fi

# Planning and option validation only need the standard library.
py="$checkout/.venv/bin/python"
[ -x "$py" ] || py=$(command -v python3 || true)
if [ "$kernel" = Darwin ] && [ "$py" = /usr/bin/python3 ] && ! xcode-select -p >/dev/null 2>&1; then
  py=
fi
[ -n "$py" ] && "$py" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null || py=
if [ "$mac_hub" = 1 ] && [ -z "$py" ]; then
  if command -v uv >/dev/null; then
    py=$(uv python find --offline --system 3.12 2>/dev/null || true)
  fi
  [ -n "$py" ] || fail 'Python is required to check the saved hub speaker layout. Run uv python install 3.12, then rerun the installer.'
fi
if [ "$dry" = 1 ] || [ "$uninstall" = 1 ]; then
  if [ -z "$py" ] && [ "$dry" = 0 ] && command -v uv >/dev/null; then
    py=$(uv python find --offline --system 3.12 2>/dev/null || true)
  fi
  if [ "$dry" = 1 ]; then
    if [ "$uninstall" = 0 ]; then
      command -v uv >/dev/null && echo "uv: found" || printf '%s\n' "$uv_help"
      [ -x "$checkout/.venv/bin/python" ] && echo ".venv: present" || echo ".venv: would be created with Python 3.12, then the packages installed (a few GB with PyTorch)."
    fi
  fi
  if [ -n "$py" ]; then
    if [ "$dry" = 1 ] || [ ! -f core/desktop_install.py ] || [ -n "${HW_MATRIX_CHECKOUT:-}" ]; then
      exec "$py" -B core/install_user.py "$@"
    fi
    "$py" -B core/install_user.py "$@"
    exec "$py" -B core/desktop_install.py --uninstall "$@"
  fi
  if [ "$dry" = 1 ]; then
    echo "Dry run ($kernel, without Python): nothing is changed."
    if [ "$uninstall" = 1 ]; then
      echo 'Would remove owned services and retain the checkout, configuration, models and backups.'
      if [ "$no_hooks" = 0 ]; then echo 'Would remove Hearwire hook entries from agent settings.'; fi
      exit 0
    fi
    if [ "$hub_speaker" = 1 ]; then
      fail 'Python is required to check the saved hub speaker layout.'
    fi
    if [ "$hub_serve" = 1 ]; then
      echo 'Hub: would configure the Linux hub API and its systemd user service.'
      if [ "$agent_only" = 0 ]; then echo 'Would install the headless phone renderer with its voice models.'; fi
      if [ "$no_stt" = 0 ]; then echo 'Speech recognition: would install local English Whisper (small.en; use --no-stt to skip).'; fi
    elif [ "$agent_only" = 1 ]; then
      echo 'Speaker: none on this machine; no local voice models or playback service.'
      echo "Send events to: ${hub_host:-hub in config.local.json}."
    elif [ "$wsl_hooks" = 1 ]; then
      echo 'WSL hooks: would reuse the Windows speaker.'
    else
      echo 'Speaker: would install the local voice models and per-user speaker service.'
      echo 'Tuned voices: would verify and install four states (use --voices-from DIR for local files) and the Pocket English playback model.'
      if [ "$no_stt" = 0 ]; then echo 'Speech recognition: would install local English Whisper (small.en; use --no-stt to skip).'; fi
      if [ "$kernel" = Darwin ] && [ "$no_app" = 0 ]; then echo 'Desktop app: would install signed and notarized Hearwire.app into Applications (use --no-app to skip).'; fi
      if [ -n "$hub_host" ]; then echo "Would configure a speaker relay to $hub_host."; fi
    fi
    if [ "$no_hooks" = 1 ]; then
      echo 'Hooks: none (--no-hooks).'
    else
      echo 'Hooks: would check for Claude Code and Codex and back up settings before merging.'
      if [ "$no_instructions" = 1 ]; then echo 'Would skip adding Hearwire instructions.'; fi
    fi
    echo 'Run the dry run again with Python available to check saved settings and the exact plan.'
    exit 0
  fi
  echo 'Python was not found. With uv on PATH, run: uv python install 3.12. Then rerun: sh install.sh --uninstall' >&2
  exit 1
fi

command -v uv >/dev/null || { printf '%s\n' "$uv_help" >&2; exit 1; }
if [ -n "$py" ]; then
  "$py" -B core/install_user.py --check-options "$@"
fi
if [ ! -x .venv/bin/python ] && ! uv venv --python 3.12 .venv; then
  echo 'Could not create the Python 3.12 environment. See the uv error above. If Python 3.12 is missing, run: uv python install 3.12' >&2
  exit 1
fi
if [ -z "$py" ]; then
  .venv/bin/python -B core/install_user.py --check-options "$@"
fi
uv sync --locked --inexact --only-group install --no-build
if [ "$no_stt" = 0 ] && { [ "$hub_serve" = 1 ] || [ "$agent_only" = 0 ]; }; then
  if ! uv sync --locked --inexact --no-default-groups --group install --no-build-isolation --extra dictation; then
    case "${UV_OFFLINE:-0}" in
      1|true|TRUE|yes|YES|on|ON) uv sync --locked --inexact --no-default-groups --group install --no-build-isolation ;;
      *) exit 1 ;;
    esac
  fi
else
  uv sync --locked --inexact --no-default-groups --group install --no-build-isolation
fi
if [ ! -f core/desktop_install.py ] || [ -n "${HW_MATRIX_CHECKOUT:-}" ]; then
  exec .venv/bin/python -B core/install_user.py "$@"
fi
.venv/bin/python -B core/install_user.py "$@"
exec .venv/bin/python -B core/desktop_install.py --post-install "$@"
