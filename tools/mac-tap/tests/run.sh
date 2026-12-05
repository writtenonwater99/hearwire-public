#!/bin/bash
# Native fixture tests for hearwire-tap (no audio devices, tap, permission or live files are touched).
# Also builds the real tap into a temporary folder, signs it ad hoc and checks the signature gate.
#   tools/mac-tap/tests/run.sh            baseline = merge-base with main (fallbacks below when there is no main)
#   TAP_BASELINE=<rev> tools/mac-tap/tests/run.sh
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
repo="$(cd "$here/../.." && pwd)"
out="$(mktemp -d "${TMPDIR:-/tmp}/hearwire-tap-tests.XXXXXXXX")"
trap 'rm -rf -- "$out"' EXIT
# Without a local main (a clone of one release branch, a bundle), try origin/main, then the fork point of
# the last merge that touched the tap (both merged lines' common ancestor), then HEAD itself.
baseline() {
  local ref parents
  for ref in main origin/main; do
    if git -C "$repo" rev-parse -q --verify "$ref^{commit}" >/dev/null; then
      git -C "$repo" merge-base HEAD "$ref"; return
    fi
  done
  parents=$(git -C "$repo" log -1 --merges --format=%P HEAD -- tools/mac-tap)
  # shellcheck disable=SC2086
  if [ -n "$parents" ] && git -C "$repo" merge-base --octopus $parents 2>/dev/null; then
    echo "no main branch; baseline = fork point of the last tap merge" >&2; return
  fi
  echo "no main branch; baseline = HEAD" >&2
  git -C "$repo" rev-parse HEAD
}
base="${TAP_BASELINE:-$(baseline)}"
# The previous release's DSP section (Shared, Diffuser, DSP), renamed so both can be linked together:
# main.swift's DSP section before the split into dsp.swift, dsp.swift's DSP part after it.
{ echo "import Foundation"
  if git -C "$repo" cat-file -e "$base:tools/mac-tap/dsp.swift" 2>/dev/null; then
    git -C "$repo" show "$base:tools/mac-tap/dsp.swift" | awk '/^\/\/ -+ Bella.s output stage/{exit} {print}'
  else
    git -C "$repo" show "$base:tools/mac-tap/main.swift" \
      | awk '/^\/\/ -+ DSP \(bgfx.py/{on=1} /^\/\/ -+ the tap \+ aggregate/{on=0} on'
  fi | perl -pe 's/\b(Shared|Diffuser|DSP)\b/Base$1/g'; } > "$out/baseline.swift"
grep -q 'final class BaseDSP' "$out/baseline.swift" || { echo "baseline DSP not found at $base" >&2; exit 1; }
# A baseline from the liveness change on reads the control loop's audio lease instead of a `speaking` field.
baseline_flags=()
if grep -q 'progress: ControlProgress' "$out/baseline.swift"; then baseline_flags=(-D TAP_BASELINE_PROGRESS); fi
cp "$here/tests/fixtures.swift" "$out/main.swift"            # top-level code must live in main.swift
target="$(uname -m)-apple-macos14.2"
xcrun clang -std=c11 -O2 -target "$target" -c "$here/progress.c" -o "$out/progress.o"
xcrun swiftc -O -swift-version 5 -target "$target" -import-objc-header "$here/progress.h" -framework AudioToolbox \
  ${baseline_flags[@]+"${baseline_flags[@]}"} \
  "$here/TapControl.swift" "$here/sound.swift" "$here/dsp.swift" "$here/preview.swift" \
  "$out/baseline.swift" "$out/main.swift" "$out/progress.o" -o "$out/fixtures"
echo "arch $(uname -m), $(sw_vers -productName) $(sw_vers -productVersion); baseline $(git -C "$repo" rev-parse --short "$base")"
file "$out/fixtures" | sed 's/^.*: /binary: /'
"$out/fixtures"
# Preview's voice gain stage against speaker.py's Tone (the real Bella path), sample for sample.
"${HEARWIRE_PYTHON:-python3}" -I - "$repo" "$out/fixtures" <<'PY'
import subprocess, sys
import numpy as np
sys.path.insert(0, sys.argv[1])
import speaker
x = np.linspace(-1.2, 1.2, 20001).astype(np.float32)
worst = 0.0
for db in (-12.0, -3.0, 0.0, 3.0, 9.0):
    ref = speaker.Tone(None, db)(x.copy()).astype(np.float32)
    got = np.frombuffer(subprocess.run([sys.argv[2], "tone", str(db)], input=x.tobytes(), capture_output=True,
                                       check=True).stdout, dtype=np.float32)
    if db == 0.0:
        ref = np.clip(x, -1, 1)   # Tone without EQ returns its input at unity; real Bella never exceeds +-1
    worst = max(worst, float(np.max(np.abs(ref - got))))
ok = worst < 2e-6
print(("ok   " if ok else "FAIL ") + f"tone stage matches speaker.py Tone at -12/-3/0/+3/+9 dB (worst {worst:.2e})")
sys.exit(0 if ok else 1)
PY
# Preview's whole voice path against speaker.py's: Tone(output_gain_db) as written, then Speaker._voice_level
# (the sound mix's voice volume, after Tone). Net gain above 1 (the knee bites) and below 1.
"${HEARWIRE_PYTHON:-python3}" -I - "$repo" "$out/fixtures" <<'PY'
import subprocess, sys, types
import numpy as np
sys.path.insert(0, sys.argv[1])
import sound_mix, speaker
x = np.linspace(-1.0, 1.0, 20001).astype(np.float32)
worst, cases = 0.0, []
for db, volume in ((9.0, 100), (9.0, 71), (6.0, 50), (3.0, 90), (-3.0, 50), (-12.0, 30)):
    mix = sound_mix.Mix(voice_volume=volume)
    me = types.SimpleNamespace(mix=types.SimpleNamespace(current=lambda m=mix: m), _voice_gain=None, np=np,
                               _mac_draft_gain=lambda gain: gain)    # no draft file: the saved mix stands
    tone = speaker.Tone(None, db)(x.copy())
    ref = speaker.Speaker._voice_level(me, tone).astype(np.float32)
    got = np.frombuffer(subprocess.run([sys.argv[2], "voice", str(db), str(volume)], input=x.tobytes(),
                                       capture_output=True, check=True).stdout, dtype=np.float32)
    worst = max(worst, float(np.max(np.abs(ref - got))))
    cases.append(f"{db:+g} dB x {sound_mix.voice_gain(mix):.2f}")
ok = worst < 2e-6
print(("ok   " if ok else "FAIL ") + f"preview voice = speaker.py Tone then voice volume at {', '.join(cases)} (worst {worst:.2e})")
sys.exit(0 if ok else 1)
PY

# Signature gate: the real tap, built and signed ad hoc in $out only (nothing installed or launched as a tap).
tapapp="$out/HearwireTap.app"
mkdir -p "$tapapp/Contents/MacOS"
cp "$here/Info.plist" "$tapapp/Contents/Info.plist"
xcrun swiftc -O -swift-version 5 -target "$target" -import-objc-header "$here/progress.h" \
  -framework CoreAudio -framework AudioToolbox \
  -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker "$here/Info.plist" \
  "$here/sound.swift" "$here/dsp.swift" "$here/preview.swift" "$here/main.swift" "$here/TapControl.swift" \
  "$out/progress.o" -o "$tapapp/Contents/MacOS/hearwire-tap"
"$here/sign.sh" "$tapapp" - >/dev/null
echo "ok   signed tap: Hardened Runtime, identifier com.hearwire.tap, entitlements audio-input only"
# The hardened binary still loads: an unknown command prints usage and exits 2 before any audio or file work.
mkdir -p "$out/home"
set +e
usage=$(HOME="$out/home" HEARWIRE_DIR="$out/home" "$tapapp/Contents/MacOS/hearwire-tap" signature-smoke 2>&1); rc=$?
set -e
if [ "$rc" -eq 2 ] && [ "$usage" = "usage: hearwire-tap run|on|off|status [--json]" ]; then
  echo "ok   hardened tap binary launches (usage, exit 2)"
else
  echo "FAIL hardened tap binary did not launch cleanly (exit $rc): $usage" >&2; exit 1
fi
# The gate refuses what build.sh used to produce, and any extra entitlement.
refuses() {
  if "$here/sign.sh" --check "$tapapp" 2>/dev/null; then echo "FAIL gate accepted $1" >&2; exit 1; fi
  echo "ok   gate refuses $1"
}
codesign --force --sign - --identifier com.hearwire.tap "$tapapp" 2>/dev/null
refuses "a signature without Hardened Runtime"
printf '%s\n' '<?xml version="1.0" encoding="UTF-8"?>' \
  '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">' \
  '<plist version="1.0"><dict><key>com.apple.security.device.audio-input</key><true/>' \
  '<key>com.apple.security.cs.allow-dyld-environment-variables</key><true/></dict></plist>' > "$out/extra.entitlements"
codesign --force --options runtime --entitlements "$out/extra.entitlements" --sign - --identifier com.hearwire.tap "$tapapp" 2>/dev/null
refuses "an extra entitlement (allow-dyld-environment-variables)"
codesign --force --options runtime --entitlements "$here/tap.entitlements" --sign - --identifier com.example.tap "$tapapp" 2>/dev/null
refuses "a different identifier"
