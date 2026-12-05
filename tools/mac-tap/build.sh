#!/bin/bash
# Build Hearwire Tap (macOS 14.2+) with swiftc and clang, without an Xcode project.
#   tools/mac-tap/build.sh            build into tools/mac-tap/build/HearwireTap.app
#   tools/mac-tap/build.sh install    also install the app, the CLI link and the LaunchAgent
#
# Signing: "System Audio Recording" permission is remembered per code identity. With an
# "Apple Development"/"Developer ID" identity in the keychain the identity can stay stable
# across rebuilds. Ad-hoc signing with the identifier com.hearwire.tap can prompt after
# replacing the build. Override with HEARWIRE_TAP_SIGN="<identity>" (or "-" for ad-hoc).
# Every signature has Hardened Runtime and only the audio-input entitlement (tools/mac-tap/sign.sh),
# so no other process can inject code into the tap and borrow its System Audio Recording grant.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
checkout="$(cd "$here/../.." && pwd)"
build_dir="${HEARWIRE_TAP_BUILD_DIR:-$here/build}"
app="$build_dir/HearwireTap.app"
owner="${HEARWIRE_DIR:-$checkout}"
dest_dir="$HOME/Library/Application Support/Hearwire"
dest="$dest_dir/HearwireTap.app"
label="hearwire-tap"
plist="$HOME/Library/LaunchAgents/$label.plist"

major=$(sw_vers -productVersion | cut -d. -f1); minor=$(sw_vers -productVersion | cut -d. -f2)
if [ "$major" -lt 14 ] || { [ "$major" -eq 14 ] && [ "$minor" -lt 2 ]; }; then
  echo "hearwire-tap needs macOS 14.2 or later (Core Audio process taps)" >&2; exit 1
fi

tap_files() {
  "${HEARWIRE_TAP_PYTHON:-python3}" -I -B - "$checkout" "$owner" "$@" <<'PY'
from pathlib import Path
import sys

checkout, owner, action, *args = sys.argv[1:]
sys.path.insert(0, checkout)
from install_user import Problem, deploy_tap, paths, publish_tap_bundle, tap_paths, verify_tree

try:
    if action == "preflight":
        app = Path(args[0])
        verify_tree(app)
        paths.make_directory(app.parent)
        if args[1] == "install":
            tap_paths(Path.home(), Path(owner))
            paths.inspect(Path(owner) / "hearwire-tap.log")
    elif action == "publish":
        publish_tap_bundle(*map(Path, args))
    elif action == "install":
        deploy_tap(Path(args[0]), Path(owner))
except (Problem, OSError) as exc:
    sys.exit(f"hearwire-tap: {exc}")
PY
}

tap_files preflight "$app" "${1:-}"
stage=$(mktemp -d "$build_dir/.hearwire-tap.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
bundle="$stage/HearwireTap.app"
mkdir -p "$bundle/Contents/MacOS"
cp "$here/Info.plist" "$bundle/Contents/Info.plist"
revision=$(git -C "$checkout" log -1 --format=%H -- tools/mac-tap 2>/dev/null || true)
revision=${revision:-unknown}
if [ "$revision" != unknown ] && [ -n "$(git -C "$checkout" status --porcelain -- tools/mac-tap)" ]; then
  revision="$revision-dirty"
fi
/usr/libexec/PlistBuddy -c "Add :HearwireGitRevision string $revision" "$bundle/Contents/Info.plist"
target="$(uname -m)-apple-macos14.2"
xcrun clang -std=c11 -O2 -target "$target" -c "$here/progress.c" -o "$stage/progress.o"
xcrun swiftc -O -swift-version 5 -target "$target" -import-objc-header "$here/progress.h" \
  -framework CoreAudio -framework AudioToolbox \
  -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker "$bundle/Contents/Info.plist" \
  "$here/sound.swift" "$here/dsp.swift" "$here/preview.swift" "$here/main.swift" "$here/TapControl.swift" \
  "$stage/progress.o" -o "$bundle/Contents/MacOS/hearwire-tap"

ident="${HEARWIRE_TAP_SIGN:-}"
if [ -z "$ident" ]; then
  ident=$(security find-identity -v -p codesigning 2>/dev/null \
          | grep -Eo '"(Apple Development|Developer ID Application): [^"]*"' | tr -d '"' | head -1 || true)
  [ -n "$ident" ] || ident="-"
fi
"$here/sign.sh" "$bundle" "$ident"   # Hardened Runtime, audio input only; checked
tap_files publish "$bundle" "$app"
echo "built $app (signed: $ident)"
codesign -d -r- "$app" 2>&1 | sed -n 's/^designated => /requirement: /p'

[ "${1:-}" = "install" ] || exit 0

domain="gui/$(id -u)"
launchctl bootout "$domain/$label" 2>/dev/null || true
tap_files install "$bundle"
# bootout can return before launchd has finished removing the old job, and bootstrap then fails
# ("Bootstrap failed: 5"). Keep those retries quiet; show launchctl's error only if the last one fails.
for attempt in 1 2 3 4 5; do
  if err=$(launchctl bootstrap "$domain" "$plist" 2>&1); then break; fi
  if [ "$attempt" = 5 ]; then
    [ -z "$err" ] || echo "$err" >&2
    echo "Warning: could not bootstrap $label after 5 attempts; the tap did not start." >&2
    exit 1
  fi
  sleep 1
done

for attempt in 1 2 3 4 5; do
  if [ -e "$owner/tap-stop" ] || launchctl print "$domain/$label" 2>/dev/null | awk '
    $1 == "state" && $2 == "=" && !seen { seen = 1; running = ($3 == "running") }
    END { exit !running }
  '; then
    break
  fi
  if [ "$attempt" = 5 ]; then
    echo "Warning: $label was registered but is not running. Check launchctl print $domain/$label and hearwire-tap.log." >&2
    exit 1
  fi
  sleep 1
done
echo "installed $dest, ~/.local/bin/hearwire-tap and LaunchAgent $plist"
if [ -e "$owner/tap-stop" ]; then
  echo 'Hearwire Tap stays off because you turned it off. Run `hearwire-tap on` to turn it back on.'
fi
