#!/bin/bash
# Sign Hearwire Tap with Hardened Runtime and check the result.
#   tools/mac-tap/sign.sh <HearwireTap.app> <identity>   sign ("-" = ad hoc), then check
#   tools/mac-tap/sign.sh --check <HearwireTap.app>      check only
#
# The tap holds the System Audio Recording grant. Without Hardened Runtime any process running as
# the user could inject a library into it (DYLD_INSERT_LIBRARIES in its LaunchAgent) and borrow
# that grant. The check refuses a signature without the runtime flag, with a different identifier,
# or with any entitlement other than audio input (no get-task-allow, no cs.* exceptions).
# The designated requirement stays identifier + certificate, so an existing grant carries over.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"

check() {
  local bundle=$1 signature entitlements
  codesign --verify --strict "$bundle" || { echo "hearwire-tap: signature does not verify: $bundle" >&2; return 1; }
  signature=$(codesign -dvv "$bundle" 2>&1)
  if ! grep -q '^Identifier=com\.hearwire\.tap$' <<<"$signature"; then
    echo "hearwire-tap: signing identifier is not com.hearwire.tap" >&2; return 1
  fi
  if ! grep -Eq '^CodeDirectory .*flags=0x[0-9a-f]+\([^)]*runtime[^)]*\)' <<<"$signature"; then
    echo "hearwire-tap: signed without Hardened Runtime" >&2; return 1
  fi
  entitlements=$(codesign -d --entitlements - --xml "$bundle" 2>/dev/null)
  if ! /usr/bin/python3 -I -c 'import plistlib, sys
raw = sys.stdin.buffer.read()
sys.exit(not raw or plistlib.loads(raw) != {"com.apple.security.device.audio-input": True})' <<<"$entitlements"; then
    echo "hearwire-tap: entitlements must be exactly com.apple.security.device.audio-input" >&2; return 1
  fi
}

if [ "${1:-}" = "--check" ] && [ "$#" -eq 2 ]; then
  check "$2"
elif [ "$#" -eq 2 ] && [ "${1:-}" != "--check" ]; then
  codesign --force --options runtime --entitlements "$here/tap.entitlements" \
    --sign "$2" --identifier com.hearwire.tap "$1"
  check "$1"
else
  echo "usage: $0 <HearwireTap.app> <identity> | --check <HearwireTap.app>" >&2; exit 2
fi
