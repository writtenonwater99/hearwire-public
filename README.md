<p align="center">
  <img src="docs/media/hearwire-face.png" width="128" height="128" alt="Bella, the Hearwire voice">
</p>

<h1 align="center">Hearwire</h1>

<p align="center">
  <b>Hear your AI coding agents.</b><br>
  Replies and permission alerts from Claude Code, Codex and other agents, read aloud by a voice that runs on your own computer.
</p>

<p align="center">
  <a href="https://hearwire.com">Website</a> ·
  <a href="https://hearwire.com/#customize">Live Interactive Demo</a> ·
  <a href="#install-with-one-prompt">Install</a> ·
  <a href="#apps">Apps</a> ·
  <a href="SETUP.md">Setup guide</a> ·
  <a href="docs/verify-privacy.md">Privacy</a>
</p>

<p align="center">
  <a href="https://hearwire.com/#customize">
    <img src="docs/media/hearwire-showcase.gif" width="840" alt="Hearwire live customization showcase across Mac, Windows, and iPhone Dynamic Island">
  </a>
  <br>
  <sub>Frosted Dark, Frosted Light &amp; Clear Glass · Portrait, Text only &amp; Pill strip · Mac, Windows, Linux &amp; iPhone Dynamic Island — <a href="https://hearwire.com/#customize">try it live at hearwire.com</a></sub>
</p>

The goal of Hearwire is to give all your coding agents one private voice, from plain terminals to apps like Claude Code, Codex, and T3 Code, keeping you updated with the same voice across all your devices. It sits as a layer on top without making you change your setup, whether you use app terminals or regular terminals. Speech is synthesized locally on your CPU and can route to another machine you control through an optional shared hub.

- **Free, with no account.** There is nothing to sign in to.
- **Local speech.** The voice is synthesized on your own CPU.
- **Four voices.** Bella is the default. Diana, Sarah and Heart install with her.
- **Talk back.** Speak or type a message to any agent thread. Drafts wait for you to send them.
- **One computer or several.** One computer needs nothing else. Several share one voice through a hub you run.

## Install with one prompt

Paste this prompt into your coding agent on the computer you want to set up. One computer can run several agents and play all their replies. If you already have a hub, that computer can also send replies to your chosen speaker.

```text
Set up Hearwire so I can hear my agents. Reuse my Hearwire checkout, clone
https://github.com/writtenonwater99/hearwire-public, or download
https://hearwire.com/downloads/hearwire-core-1.0.zip and verify it against
https://hearwire.com/downloads/SHA256SUMS.txt before extracting it. Then
follow SETUP.md. Check which agents I use and where I want to listen. Show
the dry run and ask before making changes. Finish by checking that I hear a
reply from each agent I chose.
```

Your agent follows [SETUP.md](SETUP.md). It shows a dry run first and asks before downloads, changes to agent settings, background services, or anything that needs a password or a restart. It finishes when you have heard a reply from each agent you chose.

## Apps

The apps are optional remotes for a Hearwire install. Each one shows what Bella is saying, chooses the speaker, mutes or skips a line, and lets you talk to your agents.

<table>
  <tr>
    <td align="center" width="25%"><img src="docs/media/iphone.webp" height="300" alt="iPhone Lock Screen and Dynamic Island: Bella speaking with live inbox sections and quick controls"></td>
    <td align="center" width="25%"><img src="docs/media/mac.webp" height="300" alt="Mac menu-bar panel in Frosted Dark: clean portrait, real brand icons, Mute and Skip, smooth wave and live captions"></td>
    <td align="center" width="25%"><img src="docs/media/windows.webp" height="300" alt="Windows tray panel in Frosted Dark: clean portrait, real brand icons, Mute and Skip, smooth wave and live captions"></td>
    <td align="center" width="25%"><img src="docs/media/terminal.png" height="300" alt="Terminal running an AI coding agent while Hearwire speaks the reply locally"></td>
  </tr>
  <tr>
    <td align="center" valign="top"><b>iPhone</b><br>Hear replies, read captions and answer approval requests away from your desk.</td>
    <td align="center" valign="top"><b>Mac menu bar</b><br>A panel and a small floating strip for the Mac you work on.</td>
    <td align="center" valign="top"><b>Windows tray</b><br>A tray panel and a small strip for a Windows PC.</td>
    <td align="center" valign="top"><b>Terminal</b><br>The <code>hearwire</code> command on Windows, macOS and Linux.</td>
  </tr>
  <tr>
    <td align="center" valign="top"><a href="https://apps.apple.com/us/app/hearwire/id6839353049"><b>App Store</b></a><br><sub>Reaches your hub over your own Tailscale network.</sub></td>
    <td align="center" valign="top"><a href="https://hearwire.com/#apps"><b>Download for Mac</b></a><br><sub>Installed by <code>install.sh</code>, or download standalone.</sub></td>
    <td align="center" valign="top"><a href="https://hearwire.com/#apps"><b>Download for Windows</b></a><br><sub>Included in the Windows installer.</sub></td>
    <td align="center" valign="top"><b>Included in CLI</b><br><sub>Part of the one-prompt install; one computer needs nothing extra.</sub></td>
  </tr>
</table>

## How the pieces connect

One computer needs nothing else: no SSH, no hub and no Tailscale. Several computers share one voice over SSH between them; one of them runs the hub. The iPhone app reaches the hub over Tailscale (Tailscale Serve publishes the hub's HTTPS address to your own tailnet). The optional Windows tray on a second PC also reaches the hub at its tailnet HTTPS address, so that PC needs Tailscale too, while a tray on the same PC as the speaker connects locally and needs nothing else.

## Manual install

For a manual install, enter the checkout and follow [SETUP.md](SETUP.md) to install uv for your user and run the dry run. Then install and test. These commands run from the checkout in PowerShell on Windows or a shell on macOS and Linux.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
.\.venv\Scripts\python.exe hearwire.py doctor --json
.\.venv\Scripts\python.exe hearwire.py test
```

```sh
sh install.sh
.venv/bin/hearwire doctor --json
.venv/bin/hearwire test
```

Hearwire uses Python 3.12. The native installer targets x64 Windows 10/11, Apple silicon on macOS 14 or later, and x86-64 or ARM64 Linux with glibc 2.28 or later. A sound output is needed for a standalone speaker. See [the support matrix](docs/support-matrix.md) for WSL, headless layouts and the current test coverage. Below, `hearwire` means the executable in the checkout's venv. Activate that venv or use the full path shown above.

Intel Macs, macOS before 14, Windows on ARM, and Linux with musl or glibc older than 2.28 are refused before any download. On Windows, eSpeak needs an ASCII-only full checkout path. A non-ASCII home folder works with an ASCII checkout.

A default install uses Hearwire's tuned Bella voice with Pocket TTS. The installer also provisions Diana, Sarah and Heart. When Pocket playback is unavailable, Hearwire speaks with standard Kokoro Bella. Claude Code and Codex receive hooks during setup. Run `hearwire agents` to review other detected adapters, or pipe reply text from any compatible tool into `hearwire say --agent NAME --project NAME`.

`hearwire voice preview Bella` renders the installed Bella voice to M4A with FFmpeg or WAV otherwise. `hearwire voice use Bella --agent codex` selects it for Codex replies. Run `hearwire voice list` to see which voice states are installed. The installer accepts a local folder of states with `--voices-from DIR`.

For a terminal or local model, follow [Choose the setup](SETUP.md#choose-the-setup). If you already have the iPhone app, start with [Pair a phone or tablet](SETUP.md#pair-a-phone-or-tablet).

## What works today

| Setup | Evidence and limits |
| --- | --- |
| Windows 11 x64 | A fresh local install passed with captured audio and synthetic Claude Code and Codex hooks. On a test Windows PC the locked packages and verified models totaled 590,401,364 bytes, and the first reported playback took about 127 seconds. Physical playback and native task startup are separate checks. |
| Windows Server 2025 x64 | A fresh install from an elevated administrator account passed with captured playback on a GitHub-hosted runner. |
| Windows 10 x64 | Expected. Clean-machine playback and task startup remain unverified. |
| Apple silicon, macOS 14 or later | A clean macOS 15 GitHub-hosted install passed with captured playback. macOS 14, physical audio and LaunchAgent login behavior still need separate checks. The hosted Intel Mac confirmed refusal before downloads. |
| Linux x86-64, glibc 2.28 or later | Fresh installs passed on hosted Ubuntu 24.04 and in clean Ubuntu 24.04 and Fedora 45 WSL2 guests with captured audio and synthetic hooks. Native Linux desktop audio and user services still need acceptance. |
| Linux ARM64, glibc 2.28 or later | Expected from the locked wheels. End-to-end installation and playback remain unverified. |
| WSL2 layouts | The clean x64 guest runs verified install, captured playback and uninstall. Windows speaker reuse, physical WSLg output and a real WSL2 hub need separate acceptance. WSL1 is outside scope. |
| Agent integration | Claude Code and Codex passed synthetic Stop events through installed hooks. Gemini CLI, OpenCode and Aider have adapter tests. Live trust prompts and current agent versions need acceptance. Cursor CLI can use the wrapper or a tool-provided post-reply command. |
| Voice and volume | Built-in Bella preview and selection passed. Windows can duck other apps, macOS needs the optional tap, and Linux has no music ducking. The optional effects need separate hardware checks. |
| Talk-back and paired apps | Typed `hearwire tell` targets T3 Code threads, tmux panes and `hearwire run` terminals. The hub and relay have automated coverage. See [phone pairing](SETUP.md#pair-a-phone-or-tablet) for multi-machine setup. |

See the [support matrix](docs/support-matrix.md) for verified setups and the [fresh-install checklist](docs/fresh-install-matrix.md) for manual acceptance steps.

## Windows tray

The optional tray runs on a Windows PC with Hearwire already installed. Its per-user launcher is built from this checkout. Use the local speaker or pair with your hub after reviewing the address. The tray can select a speaker, mute or skip speech, show live threads, copy replies, and review or send typed and spoken drafts. Tap to talk records until you tap **Stop and review**, or while you hold the button, then shows the transcript and recipient. Drafts wait for Send by default. A desktop is scoped to its own machine unless the hub owner grants broader access.

On a test Windows PC, the paired tray used under 0.003% of one logical CPU at idle and about 19–23 MiB of private memory, measured over ten minutes against a loopback test hub. Real microphone capture, Bluetooth, the talk key with another app focused, login startup, sleep and resume, and screen-reader behavior still need testing. See [tray setup](SETUP.md#windows-tray).

The iPhone app and the Mac menu-bar app are built in a separate project. See [Apps](#apps) for how to get them.

In the Windows playback benchmark, every job survived the 20-line enqueue bursts, hooks skipped locked SQLite reads instead of waiting for the lock, and the idle speaker used under 1% of one logical CPU. See the [offline performance harness](tools/perf/README.md).

## Voice drafts and experimental desktop wake

Voice input creates drafts by default. Local tmux dictation types the text for you to review and submit with Enter. Hub voice messages from a phone, desktop app, or wake listener wait for you to send them. The text classifier adds an advisory confirmation step when it flags wording. The coding agent’s permissions and your own confirmation govern what can run. See the [classifier evaluation](.github/SECURITY.md#talk-back-and-dictation).

Experimental “Hey Bella” is off by default. It can run on a standalone desktop, a hub machine, or a hub client. Enable it locally from the Windows tray or with `hearwire wake on`, then use the tray or run `hearwire wake run` in a terminal. Say “Hey Bella, tell Codex to run the tests” in one breath, or pause for the listening tone. Recognition stays on the listening device. A hub client sends command text through its configured connection. Use `hearwire wake status` to check the microphone, and turn it off with the tray switch, `hearwire wake off`, or “stop listening” after the wake name.

Wake commands wait for confirmation by default. Automatic delivery requires local opt-in on the hub, a matching enrolled voiceprint, and a single unflagged route. Every spoken line gates wake across connected devices through existing playback reports. Missing or stale reports pause wake. Speech continues without waiting for the gate. The synthetic evaluation recorded two false accepts in six hours and 4.5% misses on held-out synthetic voices. Live microphone recognition and macOS and Linux wake operation remain unverified. See [wake setup](SETUP.md#try-the-experimental-desktop-wake-name).

## Privacy

Standard playback queues and synthesizes speech on your own machine. With a shared hub, event text travels over your SSH connection. For phone playback, the hub renders clips and the paired app fetches them over HTTPS. Keep pairing links and QR codes private because they contain credentials.

Cloud summaries are off by default. If you opt in, eligible reply excerpts go to Anthropic through your Claude CLI. Microphone recording retention and the spoken transcript log are off by default. Enabled speech input, local chats and the hub may keep local state. See the [privacy guide](docs/verify-privacy.md) and [configuration reference](docs/reference.md).

## Uninstall and get help

Use the same installer with `--uninstall`. On Windows, add `--hub-serve` to uninstall a Windows-hosted WSL hub. Uninstall removes Hearwire’s hooks and services and keeps the checkout, local configuration, model downloads and backups.

Run `hearwire doctor --json` for troubleshooting. Review its output for private information before sharing it in a [bug or setup issue](https://github.com/writtenonwater99/hearwire-public/issues/new/choose). Email security reports to hello@hearwire.com (see [SECURITY.md](.github/SECURITY.md)). For anything else, write to hello@hearwire.com.

## Reference and license

The [command and configuration reference](docs/reference.md) covers voice settings, events, routing and troubleshooting. See [CONTRIBUTING.md](.github/CONTRIBUTING.md) for development and [CHANGELOG.md](docs/CHANGELOG.md) for release notes.

Hearwire is free to use and you can adapt it to your own needs under [FSL-1.1-ALv2](LICENSE). The product and name stay Hearwire. See the [trademark policy](docs/TRADEMARKS.md) for naming and branding and [third-party notices](docs/THIRD_PARTY.md) for upstream licenses.
