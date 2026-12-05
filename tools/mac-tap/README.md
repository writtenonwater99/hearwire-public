# hearwire-tap (macOS)

The Mac version of `bgfx.py` + the Windows ducker: while `~/hearwire/speaking` exists, every other app
is low-passed (20 kHz → `bgfx_cutoff_hz`, two Q `bgfx_q` biquads), smeared with a small reverb
(`bgfx_diffuse`, `bgfx_room`), lowered (`bgfx_gain_db` × `duck_factor`), then eased back
(`bgfx_attack_ms` / `bgfx_release_ms`). Bella (speaker.py) is excluded from the tap, so she stays clean.

Needs macOS 14.2+ (Core Audio process taps): no driver, no admin rights.

    tools/mac-tap/build.sh install   # build, sign, install app + ~/.local/bin/hearwire-tap + LaunchAgent
    hearwire-tap status | off | on

Enable the feature with `"bgfx": true` in `config.local.json`, then tune with the same keys as Windows.
`hearwire-tap off` saves an explicit off choice in `tap-stop`. That choice overrides the configured value
and makes the effective `bgfx` setting false across restarts, updates and reinstalls. Status and doctor
show the stop date in UTC, using the file's modification date for older markers without a timestamp.
`hearwire-tap on` clears the saved stop and starts the tap once
`bgfx` is enabled in the configuration. Setting `bgfx: false` also drops a running tap within 2 s.
To uninstall: `launchctl bootout gui/$(id -u)/hearwire-tap`, then delete
`~/Library/LaunchAgents/hearwire-tap.plist`, `~/Library/Application Support/Hearwire/HearwireTap.app`
and the checkout's `tap-stop` file. The Hearwire uninstaller clears the saved stop.

## Sound mix (Settings → Sound)

The Mac app writes `sound-mix.json` next to `config.local.json`, the same file and integer keys as Windows:
`voice_volume` 10–100 (Bella only: gain (v/100)² on top of `output_gain_db`, so 100 is today's level),
`background_level` 0–100 (the other apps' linear level while she speaks; replaces `bgfx_gain_db` × `duck_factor`
with one reduction) and `muffle` 0–100 (0 = Off; else the closed cutoff from 20 kHz to 250 Hz, log-spaced;
replaces `bgfx_cutoff_hz`). A missing key or file keeps the old keys exactly. While Settings is open the app
also writes `sound-mix.draft.json` (Mac only, 6 s lease) so a slider is heard as it moves. The tap re-reads
both 4 times a second and glides to new values over ~60 ms; speaker.py re-reads `voice_volume` per chunk.

Preview: the app writes `sound-preview/background.wav` and `sound-preview/voice.wav`, then `tap-preview.json`.
The tap mixes the background into the tapped audio before the DSP (one pass through the filter) and the
voice after it, in speaker.py's order (Tone's `output_gain_db` and soft knee, then the voice volume), on
the tap's output. It refuses or stops when she speaks for
real, when `output_device` sends her elsewhere, and when the output changes. State: the heartbeat's `preview`.

Tests: `tools/mac-tap/tests/run.sh` (native, offline: DSP fixtures, bit-exact baseline against the last
release's DSP from git, the mix files, Preview, and Preview's voice against speaker.py's Tone and voice volume, plus the signature gate:
the real tap built and signed ad hoc in a temporary folder must carry Hardened Runtime and only the audio-input
entitlement, and the gate must refuse a signature without the runtime flag or with an extra entitlement).

Signing: `tools/mac-tap/sign.sh` signs every build with Hardened Runtime and `tap.entitlements`
(`com.apple.security.device.audio-input` only) and checks the result, so no other process can inject a library
into the tap and borrow its System Audio Recording grant. The designated requirement is unchanged
(identifier + certificate), so a grant given to an earlier build with the same certificate carries over.

First start: macOS asks to allow "Hearwire Tap" System Audio Recording
(Privacy & Security → Screen & System Audio Recording → System Audio Recording Only).
Log: `~/hearwire/hearwire-tap.log`.

Rebuild on macOS from the target checkout with `bash tools/mac-tap/build.sh`.
With the owner's approval, run `bash tools/mac-tap/build.sh install` to sign and
replace the app bundle, update the CLI link and restart its LaunchAgent. The
standard installer also rebuilds the tap when `bgfx` is enabled and signing is
available. `hearwire-tap status` and doctor report the last Git revision that
changed the tap sources.
A rebuild signed with the same stable designated requirement can retain
permission. An ad-hoc rebuild or a changed signing identity may prompt again.
The owner answers any System Audio Recording prompt.

The control loop writes its own heartbeat every 500 ms. PID file checks and the
fallback process scan use separate workers. The workers have 750 ms to finish.
A PID check that times out keeps the previous exclusion for up to two more
seconds. Only a completed PID check that cannot identify a speaker allows a
fallback scan. Retry delays are one second, two seconds, then five seconds.
If the control loop itself stalls, the audio callback starts releasing the
effect after three missed beats (1.5 s).
The watchdog exits after five seconds without loop progress, so launchd can
restart the tap. A stale heartbeat calls for restarting the tap with
`launchctl kickstart -k "gui/$(id -u)/hearwire-tap"`. Doctor offers System
Settings guidance for an explicit permission denial.

In the November 22 stall, the old single data-fetch syscall returned after
8 minutes 52 seconds. It had no userspace retry loop. An undersized buffer
returns `ENOMEM` after the kernel returns. Apple's published XNU implementation
also waits for process transitions when walking this table. That wait is a
plausible explanation during concurrent builds, but the userspace sample could
not identify the exact kernel wait. The 750 ms budget expires the result and
stops any further scan work when the syscall returns. It cannot interrupt a
syscall already inside the kernel. [XNU process iteration](https://github.com/apple-oss-distributions/xnu/blob/main/bsd/kern/kern_proc.c#L3827)
