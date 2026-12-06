# Changelog

## Public free beta

- macOS 1.0 (build 40) ships as a Developer ID–signed, notarized menu-bar app.
- iPhone 1.0.1 is available on the [App Store](https://apps.apple.com/us/app/hearwire/id6839353049).
- The Windows installer includes the tray (0.1.0 build 2) and its PSF-signed Python runtime. Standalone Core and both desktop installers are available from the [downloads section](https://hearwire.com/#apps).

- Optional update awareness. Windows tray Settings has an About and updates section with the installed version and build, Check now, Later and an automatic daily check that can be turned off. A newer build shows only a quiet footer badge. `hearwire update --check` reports the same result read-only. See [release feed contract v1](release-feed.md). Nothing is downloaded, installed or restarted automatically.

## 0.1.0 · First release

- Local speech for agent replies and permission alerts, with voice selection, output routing and mute controls.
- Per-user install, uninstall and diagnostics for Windows, macOS, Linux and WSL.
- Optional hub, paired playback, talk-back and local language packs. See the [README](../README.md) for platform verification status and privacy defaults.
- Captured fresh installs passed on Windows 11 x64, elevated Windows Server 2025, Apple-silicon macOS 15, Ubuntu 24.04 and Fedora 45. The hosted Intel Mac confirmed installer refusal before downloading.
- Built-in Kokoro Bella previews and selects by name on a fresh install.
- The advisory talk-back classifier adds a confirmation step for more flagged inputs. The agent’s own permission system and the owner’s confirmation remain the safety boundary. A route table limits the operations available to paired desktops.
- The hub binds numeric loopback directly, avoiding the hostname lookup that delayed startup on a clean Mac.
- Local dictation and hub voice input create drafts by default. Local settings can enable automatic submission, subject to the hub’s confirmation checks.
- Experimental “Hey Bella” starts off, requires local microphone consent, and supports one-breath commands on standalone desktops, hubs, and hub clients. Automatic wake delivery additionally requires a matching enrolled voiceprint.
- Wake uses the same send rule on every route, and the local desktop backend is scoped to its own machine.
- Threads set to Listen off stay silent when T3’s database is locked, and text is cleaned before speech.
- The tripwire checks risk and approval terms before question forms, and voice answers to question cards stay as drafts while auto-send is off.
- Stuck spool jobs are retried and quarantined when possible so other speech can continue.
- The per-user Windows tray pilot adds reviewed hub pairing, speaker controls, and tap-to-talk drafts to an existing Hearwire installation.
- Paired phones and tablets can preview and confirm a privacy purge on the hub or a relay.
- A relay speaker uses the hub's voice choice for relayed speech, including the default voice and per-agent overrides. Changes take effect on the next line. A voice that is not installed on the speaker falls back without a download. Standalone and offline speech keep local preferences.
- Local T3 peer verification now works on Linux and macOS as well as Windows. The macOS path still needs confirmation on a physical Mac.
- Every spoken line gates experimental wake through existing heartbeats across devices. Missing or stale reports pause wake while speech continues.
- The advisory classifier reduces false flags when risky words appear as nouns. [Held-out results](../.github/SECURITY.md#talk-back-and-dictation) describe the test corpus.
- Queue delivery retained every line on all seven agent paths in the delivery tests.
- Windows hook commands use quoting for the shell each agent invokes. The installer refuses planted links in protected install paths.
- The separate Personal and Store iPhone builds and the Mac menu-bar pilot remain unreleased.
- Voice queue destinations stay unique during bursts, hooks skip locked SQLite reads, and idle speaker CPU fell below 1% of one core in the Windows benchmark.
