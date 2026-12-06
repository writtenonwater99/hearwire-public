# Set up or repair Hearwire

Choose the user's goal below. Work in a permanent, user-owned checkout because hooks and services point to it. A Git clone downloads the source. If the user has not requested a clone, offer an existing checkout and ask before downloading. Back up local configuration and agent settings before editing them. Ask before admin access, a password, a login, accepting terms, a restart or a user click. If a security product blocks a command, report its error and stop. Do not change system security policy, persistent PowerShell execution policy or sudoers.

On Windows, use an ASCII-only absolute checkout path, including its parent folders. A non-ASCII home folder is fine if the checkout path is ASCII. Check the [support matrix](docs/support-matrix.md) before installing. The installer refuses Intel Macs, macOS before 14, native Windows ARM and Linux with musl or glibc older than 2.28 before downloading dependencies.

On Windows with legacy path handling, choose a permanent checkout whose absolute path fits within 108 UTF-16 code units for the current dependency lock. A short user-writable folder such as `%USERPROFILE%\hw` works when its full path meets the ASCII requirement. The installer checks the chosen path before resolving packages.

## Choose the setup

One computer needs nothing else: no SSH, no hub and no Tailscale. Several computers share one voice over SSH between them; one of them runs the hub. The iPhone app reaches the hub over Tailscale (Tailscale Serve publishes the hub's HTTPS address to your own tailnet). The optional Windows tray on a second PC also reaches the hub at its tailnet HTTPS address, so that PC needs Tailscale too, while a tray on the same PC as the speaker connects locally and needs nothing else.

Start with two facts: which app or terminal produces the reply, and where the person wants to hear it. Reuse answers they already gave. For "this laptop" with local agents, offer the standalone install. For an existing installation, identify its checkout, current role, hub and selected output before proposing changes. Preserve any existing config directory overrides. If the role or source is unclear, ask one short question about that decision.

| What the user wants | First path |
| --- | --- |
| Hear several agents on one computer | Run the local installer with no role flags. One speaker serves them all. The terminal workflow works without T3, a separate hub, a phone or a tray. |
| Hear agents running on a different machine | Use the existing hub if available. The machine running the agents uses `--no-speaker --hub HOST` when it has no local playback role. A computer that plays replies and runs agents uses `--hub HOST`. A dedicated speaker adds `--no-hooks`. Match the hub directory before testing the route. |
| Listen on an iPhone with Hearwire installed | Pair in the app with a reachable hub's private link or QR. If this is the first device, explain that a computer must run the agents and a hub must render the phone's speech. Start with [Pair a phone or tablet](#pair-a-phone-or-tablet) and [Be the main](#be-the-main) if needed. |
| Keep using an existing installation | Use its original installer flags and settings paths for a repair. Review any proposed change of role before proceeding. Offer the Windows tray or Mac menu-bar app only if the person wants desktop controls. |

Choose an integration for each **interface**, even if two interfaces use the same model:

If the user wants only one of several detected agents, use `--no-hooks` for the base install. Then use `hearwire agents setup claude` or `hearwire agents setup codex` to review and enable just the selected adapter. A setup limited to a post-reply pipe or local Ollama chat can keep `--no-hooks` throughout.

| Interface | How a reply reaches the speaker |
| --- | --- |
| Claude Code CLI or Codex CLI | Setup detects their hook configuration. Show the paths in the dry run. Start a new session or reload hooks after approval. On Windows, Claude Code hooks require Git Bash. |
| Claude Desktop, Code tab | Ask whether the session runs locally, over SSH or in the cloud. Local Claude Code uses the same user settings as the CLI. Review the detected hooks and test one reply from the Code tab itself. For an SSH session, set up on its actual host. A cloud session needs its own supported integration. [Claude Code settings](https://code.claude.com/docs/en/settings) |
| Gemini CLI, OpenCode or Aider | Review `hearwire agents`, then the relevant `hearwire agents setup NAME` plan. Aider's notification announces readiness. Test the actual event the user needs. |
| An installed Ollama model | Start `hearwire agent --model MODEL` with a model the user already has, send a short turn, and listen. This covers conversations started through Hearwire's local chat. |
| Custom terminal tool | Have the tool pass its finished reply as UTF-8 on stdin to `hearwire say --agent NAME --project NAME`. No paid provider is required. A one-line pipe tests the adapter; the tool's next real reply tests the integration. |
| Claude Desktop chat or another GUI | Identify the exact app and mode first. Claude Desktop chat has no automatic reply hook here. If the app can explicitly invoke a supported tool or export a final reply, test that route. Otherwise report the coverage gap and offer a supported CLI if the user wants to switch. |

## Install and repair loop

Clean hosted installs with captured playback passed on macOS 15 with Apple silicon, Ubuntu 24.04, and Windows Server 2025 from an elevated administrator account. Standard-user Windows 11 passed separately. The hosted checks used captured audio streams. Verify that the actual output device plays the spoken test on this machine.

1. Run the read-only dry run before changing anything. Choose the role flags from the sections below and pass them to both the dry run and real install. The Windows execution-policy flag applies only to the child PowerShell process. If the user declines that process-level bypass, use an existing approved script policy or stop.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 --dry-run
```

```sh
sh install.sh --dry-run
```

2. Review the plan with the user and ask before downloading or installing prerequisites. In the permanent checkout, run `uv --version`. When uv is missing, use `winget install --id astral-sh.uv -e --scope user` on Windows, `brew install uv` on macOS if Homebrew is already set up, or `pipx install uv` on Linux and WSL if pipx is available. Ask before accepting terms or installing a system package manager. If none applies, use a versioned uv wheel or release archive and verify the publisher's SHA-256 before running it. Open a new shell afterward. The installer uses the committed lock and CPython 3.12. If it cannot obtain the interpreter, check the error, run `uv python install 3.12`, and retry. With Python 3.12 installed but no Hearwire CLI, run `python hearwire.py doctor --json` from the checkout.

   Ask the user to approve the relevant effects below before running a real install.

   | Effect | How to skip it |
   | --- | --- |
   | Creates or updates the virtual environment. uv may download Python 3.12 and locked packages, including PyTorch. Speaker installs download about 354 MB of Kokoro files if missing. | Use existing dependencies and models if available. For an agent-only hub client, `--no-speaker --hub HOST` skips local models but still needs the environment. If required downloads are declined, defer setup. |
   | Installs tuned Bella, Diana, Sarah and Heart. The four states total about 20 MB from hearwire.com, and the pinned ungated Pocket English model and tokenizer add about 219 MB if missing. | Pass `--voices-from DIR` to read the four states from a local folder. Standard Kokoro Bella remains available if the state server or Pocket playback is unavailable. |
   | Installs local English speech recognition (`Whisper small.en`, about 463 MB if missing) so push-to-talk works out of the box. | Pass `--no-stt` to skip downloading the speech-to-text model during setup. |
   | Installs the desktop companion app: Hearwire Tray on Windows (with its PSF Authenticode-signed Python runtime and Start Menu shortcut) or signed and notarized `Hearwire.app` into Applications on macOS. | Pass `--no-app` to install only the CLI and background services. |
   | Backs up and changes detected Claude Code and Codex hook settings. It also installs the [global agent note](#global-agent-note), by default in `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md`. Settings backups can contain credentials already stored there, so they go to the private folder `~/.hearwire/backups` (three per file), never beside a linked dotfiles copy. With `HEARWIRE_BACKUP_DIR` set, they go to a private `hearwire-backups` folder inside it. See [what Hearwire stores](docs/verify-privacy.md#5-what-hearwire-stores-locally-and-how-to-clear-it). | Use `--no-instructions` to skip adding the note and remove older versions, or `--no-hooks` to skip both and invoke `hearwire say` manually. |
   | Registers and starts a per-user speaker using Windows Task Scheduler, a macOS LaunchAgent, or Linux systemd or a detached process. A shared speaker can start a relay. Windows can harden access controls on the checkout and Hearwire state directories. | An agent-only client can use `--no-speaker --hub HOST` with an existing hub. If services or access-control changes are declined and the role requires them, defer setup. |
   | With a hub, the hub or relay reads a local T3 Code database, if there is one, to speak its replies (`t3_watch: auto`). The dry run says when it finds one. | Set `"t3_watch": "off"` in `config.local.json` before starting the relay or hub. |

3. After approval, run the applicable installer. If flags changed, repeat the dry run. Leave optional hub, pairing, microphone, language and effect features out of a basic local install. Review previously enabled options before an upgrade because rerunning the installer can restart them.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

```sh
sh install.sh
```

For local voice files, pass `--voices-from DIR` to either installer. Use an absolute folder path containing `bella.safetensors`, `diana.safetensors`, `pocket_sarah_205.safetensors` and `pocket_heart_205.safetensors`. Diana's file may also be named `biana.safetensors`; when both names are present, `diana.safetensors` is used. The installer verifies each file's size and SHA-256. It can still fetch the pinned Pocket English model if it is missing.

A dry run with an interpreter names the settings paths. Keep `CLAUDE_CONFIG_DIR` and `CODEX_HOME` set to the same values when installing, diagnosing, running the agents or uninstalling. Use `--no-hooks` on a speaker-only machine. Ask before restarting the agents after installing their hooks, and ask the user to open `/hooks` in Codex and approve the Hearwire entries. On Linux, ask before installing PortAudio if it is missing.

Activate the checkout virtual environment or call its CLI directly (`.venv\Scripts\hearwire` / `.venv\Scripts\python.exe hearwire.py` on Windows, or `.venv/bin/hearwire` on macOS and Linux).

**Repair.** Start here when the user asks to repair Hearwire. On a configured shared setup, tell them before diagnostics contact the configured SSH hub, probe a local summary server or start the recorded WSL distro. If declined, inspect only local logs and configuration. Run `hearwire doctor --json`, review the check named by `next` and explain any proposed changes before using its suggested commands. Ask for the same permissions as in the original setup. Repeat until `next` is null or an unresolved check needs a decision. If a fix repeats, inspect the speaker, hook or relay log before retrying.

**Playback.** Run `hearwire test` if the installer did not already play its test line and ask whether the user heard it. A successful enqueue alone cannot confirm audible playback.

**First reply.** In each chosen agent, ask for a distinct short line, such as "Claude is ready" or "The local model is ready." Check that it plays once on the intended output. If a lone speaker test succeeds but a source stays silent, inspect that source's loaded hook, adapter or callback before reinstalling the speaker. On a source-only machine, use the agent reply to test the remote route; `hearwire test` targets local audio. Report each source as heard, queued, or still awaiting verification. After voice works, offer the optional desktop controls or iPhone pairing.

## Global agent note

Before writing, the installer announces that it will add the note and names the destination.

> When the user asks to move or mute the spoken voice, run `hearwire devices`, `hearwire switch <device words>`, or `hearwire mute` as needed. For problems, run `hearwire doctor --json` (ask first if it would contact a service or start WSL), explain its suggestions, and ask before applying any fix or making other system changes.

A normal upgrade replaces any of the three earlier Hearwire wordings with this one. Pass `--no-instructions` to the dry run and install to skip adding the note and remove earlier wordings. A copy already using the current wording stays in place. Uninstall removes the note when no other Hearwire checkout still uses it.

## Speak here

Install with no flags for local speech. For a shared speaker, get approval for the SSH connection and hub registration of the device name first. Set hub_directory to the main's directory in config.local.json and install with `--hub HOST`. Use `--no-hooks` on a speaker-only machine. The installer keeps a configured device ID and fills in device_name (hostname) and device_form (laptop when a battery is present). Each ID must be unique. On a remote speaker the relay registers it when it connects.

For an unusual Windows audio setup, set output_device and bgfx_out to "auto" for follow mode, select a physical output and test. If PortAudio is missing on Linux, installing it (libportaudio2 on Debian/Ubuntu) typically downloads packages and requires admin. WSL can reuse an existing Windows speaker or use standalone WSLg audio. Disclose Windows interop and Linux-home hook changes before reuse. Standalone WSLg may also require downloading and installing an ALSA PulseAudio plugin with admin. If the user declines a required package, defer local playback. Linux SSH relays require a systemd user session.

## Let this machine's agents reach Hearwire

On a headless client use `--no-speaker --hub HOST`. Set hub_directory to the same value on every participant. Use a verified SSH alias with working batch authentication. Verify a new host fingerprint with its owner. Ask before restarting Claude Code or Codex and let the user approve Codex hooks. If they decline, defer hook activation. Ask before wiring another agent's post-reply command to `hearwire say --project NAME --agent NAME`, passing the reply on stdin.

Explain what the shared hub receives before connecting a machine. Relay traffic can include reply text, agent and project names, device details and registered session metadata. If the relay finds the local T3 Code database, its watcher can read it to speak replies from providers without hooks. Ask whether to enable that access. Set `"t3_watch": "off"` in `config.local.json` before starting the relay if declined.

Set `speak_child_permissions` in the agent machine's `config.local.json` to `"after_grace"` (the default), `"now"`, or `"never"`. By default a subagent or agent-created thread is announced once if its permission request is still pending after `child_permission_grace_s` (20 seconds by default, configurable from 1 to 120). An owner-created main thread, a thread with unknown lineage, or a child with explicit `voice on` gets an immediate first notice. A distinct owner request also gets an immediate notice once the earlier request is known settled. If the earlier notice may still be open, new owner requests arriving during the 30-second cooldown are checked together when it ends. One reminder counts the requests in that group that still need an answer. After the cooldown, a different request ID in an owner thread gets a new notice. For owner requests with no comparable ID, the open notice stops blocking a new request after 60 seconds. Cross-machine notices name their origin. The inbox shows requests immediately, and the signed phone approval flow keeps its own announcements.

The origin checks T3's live pending state or matching terminal lifecycle events before it sends a delayed notice. If T3's pending state stays unreadable after one retry, Bella says the thread may still need permission. A standalone terminal can report acceptance only when a matching lifecycle event arrives. An accepted tool that finishes late or prompts through a custom rule outside the completion matcher can still produce one reminder. A missed grace check is dropped instead of replayed later. If the origin cannot record a request or start a checker, including when Windows prevents detachment or all 16 checker slots are busy, it uses the immediate notice.

`hearwire doctor` shows the configured mode. Update the hooks on each machine that runs agents, and review new Codex entries in `/hooks` on that machine. An older origin announces requests immediately. An older speaker may use generic wording for reminders it receives.

When a local T3 grant is configured, Hearwire checks the loopback server's process identity before sending it. See [the platform checks](.github/SECURITY.md#local-t3-server-identity) for Windows, Linux and macOS.

For a multi-machine setup, restrict the SSH relay keys before trusting secondary machines with access. Until lock-down, a relay's SSH key can run shell commands as the hub user and read or write the shared command and playback spool. The steps below create keys, edit SSH authorization and restart relays. Ask before doing so, and defer remote setup if declined.

1. Create a dedicated Ed25519 key and SSH alias for each relay. Pin the hub's host key in the alias and set `IdentitiesOnly yes` and the dedicated `IdentityFile`.
2. On the hub, run `hearwire hub lock-down --key ORIGIN PUBLIC_KEY`, repeating `--key` for each relay. Review and stage the generated restricted key entries in the hub user's `authorized_keys`.
3. On each relay, set `hub` to its dedicated alias and set `hub_locked_down` to `true` in `config.local.json`. Run `hearwire hub lock-down --verify`, then restart the relay.
4. Set `hub_locked_down` to `true` on the hub, then run `hearwire hub lock-down --check` there. Once all relays verify, remove their old unrestricted keys from the hub account.

For a client still using legacy SSH, `offline_speech` in `config.local.json` controls ordinary local speech if the SSH executable is unavailable. If SSH times out or loses the hub response, the client stays silent because the hub may already have queued the reply.

- `"recent"` is the default. The client speaks only if the most recent hub state is at most ten minutes old and shows that this client was selected, unmuted, and outside any active speech policy.
- `"always"` allows local speech unless the last known hub state shows mute, an active speech policy, or a different selected speaker. That state has no age limit.
- `"never"` keeps ordinary speech silent in this case.

Permission prompts still fall back to the local speaker in every mode. Standalone machines use their usual local settings. Restricted SSH clients also keep ordinary speech silent when the hub may have accepted the reply.

Summaries default to off. Ask before changing summary settings or installing a separate model. Leave summaries off if declined. Set `summary` to `"local"` in `config.local.json` to summarize with a loopback OpenAI-compatible model. For example:

```json
{"summary":"local","summary_url":"http://127.0.0.1:11434/v1","summary_model":"llama3.2:3b"}
```

Set the mode on every machine that processes replies, including the main for app playback. `"summary": "cloud"` sends eligible Claude reply excerpts to Anthropic through your Claude CLI. You can explicitly allow other agents' excerpts with `"summary_cross_vendor": true`. The legacy setting `"summary": "claude"` retains that cross-vendor behavior on upgrade.

## Be the main

Skip this optional role for local speech. The hub installer downloads packages and models and starts systemd user services. Missing prerequisites can require downloads or admin. Tailscale Serve separately publishes the API to the tailnet and needs an existing account or login and operator approval. If declined, skip Serve and defer remote pairing.

In a permanent Linux checkout with uv, FFmpeg and a systemd user session, after approval run:

```sh
sh install.sh --hub-serve --no-hooks --hub-url https://YOUR-TAILNET-NAME:8443
tailscale serve --bg --https=8443 http://127.0.0.1:3790
```

The hub and headless renderer use the current user's ~/.voice-spool. On each client set hub_directory to ".voice-spool". For API-only hosting add --no-speaker. Hub logs are available with journalctl --user -u hearwire-hub -u hearwire-phone. The renderer defaults to tuned Bella with the installed Pocket English model and falls back to standard Kokoro Bella when Pocket playback is unavailable. It uses glossary.local.json when provisioned.

**macOS main.** On Apple silicon with macOS 14 or later, run `sh install.sh --hub-serve --hub-speaker --hub-url https://YOUR-TAILNET-NAME:8443` from a permanent checkout. Start with a new installation or this checkout's standalone speaker. The hub, speaker, local follower and phone renderer run as per-user LaunchAgents while you are logged in. FFmpeg is required for phone clips. If you only need the API and desktop playback, add `--no-speaker`. Publish the API separately with the Tailscale Serve command above. Run `sh install.sh --uninstall` from the same checkout to remove its services.

The hub binds numeric loopback directly. Startup does not depend on resolving the machine's hostname.

For voice replies, ask before running `hearwire lang add en` on the hub. It downloads about 486 MB so English recognition can use local files. Skip it for playback only.

### Windows hub with its own speaker

On Windows 10 or 11 x64, a fresh checkout or an eligible standalone speaker can host the phone API and keep playing through its local speaker. With uv and Python 3.12 available, preview the per-user Scheduled Tasks, hook changes and private hub state:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 --hub-serve --hub-speaker --dry-run
```

Run the same command without `--dry-run` after approving setup. Add `--no-speaker` to omit phone audio and keep local playback. For phone audio, make `ffmpeg.exe` available on the user PATH or in `~/.local/bin`. The tasks start at sign-in under the installing user.

For phone access, run `tailscale serve --bg --https=8443 http://127.0.0.1:3790` after the tailnet operator approves it. Use the private HTTPS origin that Serve reports as `--hub-url` on the native installer. Run `hearwire doctor --json`, then run `hearwire hub pair --name "My phone"` in a private terminal and scan the QR on the iPhone. To remove the native services and hooks, use `install.ps1 --uninstall`.

### Windows hub in WSL

Run `install.ps1 --hub-serve` to choose WSL. The Windows hub dry run uses `wsl --list --verbose` without starting a distro. Check the named distro before the full run. The first Windows hub install uses the default distro and records it for later runs. A Linux-side WSL install checks for a native Windows speaker during the actual install. Without a Windows speaker, standalone WSL playback requires a usable WSLg audio output. The real install can start the target distro. Ask before starting or creating a distro. Creating one can need a download, admin, a restart and first-user setup. Install records the target distro for later installs and uninstall, and creates ~/hearwire-main from the committed Windows checkout. Updates require a clean, matching checkout. Keep the distro running and the laptop awake when others depend on it. Run doctor and hub pair inside that checkout. Install the native Windows speaker separately as a client. Check prerequisites inside WSL with `systemctl --user show-environment`, `git --version`, `uv --version` and `ffmpeg -version`. For Ubuntu with systemd disabled, back up /etc/wsl.conf and set systemd=true under [boot]. Ask before admin edits and before running `wsl --shutdown`, which stops all running distros. If declined, defer the WSL hub.

Other machines must reach the same Linux user over SSH. Choose one route:

- With Tailscale running **inside WSL**, bring the distro online with tailscale up (needs login), enable the distro's SSH server and use its tailnet name for HOST. Serve the HTTPS API from that distro. Installing or enabling sshd and tailscaled can need Linux admin.
- With Windows OpenSSH Server, use the Windows host as a jump host. Configure the SSH client alias with ProxyJump WINDOWS_USER@WINDOWS_HOST, HostName 127.0.0.1, Port 2222 and User LINUX_USER. Configure the distro's sshd to listen on 2222, verify Windows can reach localhost:2222, and allow SSH forwarding on the jump host. Installing Windows OpenSSH Server and configuring the firewall need admin. Publish the phone API separately with Tailscale Serve against the reachable loopback port.

If the user declines network or login changes, skip remote access. An existing WSL distro, user services and configured network access allow a per-user installation. A fresh Windows machine cannot guarantee an admin-free shared hub.

## Add the music effect

Skip this optional feature unless requested. On Windows, VB-Cable needs a driver download and admin. Ask before installing it, editing the config and starting the background task. Set bgfx to true and both outputs to "auto", rerun the installer and test physical playback. Use python bgfx.py off to restore routing. On macOS 14.2+ enable bgfx and rerun to build hearwire-tap with Swift tools and a signing identity. Ask before downloading Swift tools, editing the config, installing the LaunchAgent and asking the user to grant System Audio Recording permission. Leave the effect off if declined.

## Add languages or voice input

Skip these features for basic speech. `hearwire lang add` downloads models and may install additional packages. Dictation and speaker verification require microphone access, optional dependencies and local models. Voiceprint enrollment may download the speaker model. Get approval before installing, opening the microphone or enrolling. Leave recording retention off unless explicitly enabled.

## Try the experimental desktop wake name

Skip this section for playback-only setup. Wake is off by default. It can use standalone session records on this machine, local state on a hub machine, or a configured connection from a hub client. A standalone speaker can use wake without running a hub service.

Ask before installing the pinned `dictation` and `verification` extras and the verified offline speech pack. From an installed checkout, use `uv sync --locked --inexact --no-default-groups --group install --no-build-isolation --extra dictation --extra verification`, then `hearwire lang add en` for English recognition. Enabling wake can download the pinned 17.63 MB keyword model if missing. Explain the download and microphone access before enabling it.

With the user's consent, use the Windows tray's wake toggle or run `hearwire wake on` and then `hearwire wake run` in a terminal. On macOS, the user manages access in System Settings → Privacy & Security → Microphone. If no input opens, check `hearwire wake status` or doctor and set `wake_input_device` to the intended PortAudio device name in `config.local.json`.

For remote wake, update the hub and desktop together. A restricted SSH client uses the updated broker. For legacy SSH, use the configured alias and set `wake_hub_checkout` in the desktop's local settings if the hub checkout differs from `~/hearwire`. On Windows, a paired desktop token can use the hub API. If the hub has an enrolled voiceprint, the remote desktop needs a matching private copy and the pinned verifier model before it can route wake commands. Provision these only on an owner-approved desktop and keep the profile owner-only.

Every spoken line gates wake across devices. The existing heartbeats report pending and active playback and completed lines. Wake pauses when a report is missing or stale. Playback continues normally even if the hub or wake monitor is unavailable.

Say “Hey Bella, tell Codex to run the tests” in one breath, or pause for the listening tone before speaking. Recognition runs locally. Only post-wake command audio is eligible for transcription or opt-in WAV retention. A remote hub receives the command text and routing metadata. Draft text may appear in the talk-back audit. Revoke local microphone consent with `hearwire wake off`, the tray toggle, or the post-wake command “stop listening”. Live microphone recognition and wake operation on macOS and Linux remain unverified.

## Review and send voice drafts

- **Local tmux dictation** uses `"inject_auto_submit": false` by default. It types a draft for you to review and submit with Enter. To opt in to automatic Enter, set `"inject_auto_submit": true` in `config.json` on the machine running the injector.
- **Hub voice messages** from the phone, desktop app, or wake name use `"auto_send_voice": false` by default. Review the text and destination, then explicitly send the draft. To opt in to automatic delivery of unflagged messages, set `"auto_send_voice": true` in `config.local.json` on the hub machine and restart the hub. The value must be a JSON boolean. A remote client cannot enable it.
- **Wake commands** require confirmation in standalone mode. With a hub, automatic wake delivery also requires a matching enrolled owner voiceprint and a single unflagged route. Missing verification, uncertainty, ambiguity, or a flagged command requires review.

The talk-back classifier is an advisory tripwire that adds a confirmation step for messages it flags. It can miss consequential requests and flag ordinary ones. The agent’s permission system and the owner’s review and confirmation form the safety boundary.

## Pair a phone or tablet

Get [Hearwire for iPhone on the App Store](https://apps.apple.com/us/app/hearwire/id6839353049). The [macOS download](https://hearwire.com/#apps) includes the notarized menu-bar app.

Pair only a device the user approves. This optional step creates an access credential on the hub. Set `hub_url` to the main's reachable HTTPS address before pairing a phone. In your own private terminal on the main, run `hearwire hub pair --name "My tablet" --form tablet` (phone is the default). Scan the QR or open the private link in the app. The QR code is shown by default. Add `--show-token` to print the private link as well. Both forms contain a credential. Keep the output private and clear terminal scrollback after pairing. Use `hub tokens` to list paired names and `hub revoke` with the original pairing name to remove access and its device. Existing paired phones stay paired on upgrade.

A paired desktop tray holds a separate hub credential even when its relay SSH key is restricted. The hub limits the tray to its own origin by default, and the token also permits selected shared operations. Pair only desktops the owner trusts with hub access.

## Windows tray

The [Windows installer](https://hearwire.com/#apps) includes the tray and a Python Software Foundation–signed Python runtime. Pass `-NoApp` to the downloaded `Install-Hearwire.ps1` wrapper or `--no-app` to Core’s `install.ps1` if you only need speech.

After a packaged install, open **Hearwire Tray** from Start.

### Build the tray launcher manually

For a manual launcher build, check that this checkout's Python can load its GUI library. This command does not open a window.

```powershell
.\.venv\Scripts\python.exe -c "import tkinter; print(tkinter.TkVersion)"
```

If Windows reports **An Application Control policy has blocked this file** while loading `_tkinter`, show the user that error and stop the optional tray setup. Continue the speech check with `.\.venv\Scripts\python.exe hearwire.py test`. A per-agent reply can still be heard with the tray closed. On a managed PC, the administrator can identify an approved Python/Tk distribution.

Use the installed interpreter to build the launcher ZIP and its hash list:

```powershell
.\.venv\Scripts\python.exe desktop/windows/build_release.py --output .\dist
Get-FileHash .\dist\hearwire-tray-0.1.0-windows.zip -Algorithm SHA256
```

Verify the ZIP against `SHA256SUMS.txt` and extract it. Ask before adding the current user's launcher and Start menu shortcut. From the extracted folder run:

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\Install.ps1 -HearwireRoot "C:\path\to\hearwire"
```

### Use the tray

The launcher needs no administrator rights and starts no service. **Start with Windows** is off by default. Ask before enabling it.

Choose **Use local Hearwire** for a standalone PC. To pair, use a private terminal on the hub and substitute the Windows relay's registered device ID:

```text
hearwire hub pair --name "Windows tray" --form laptop --device YOUR_RELAY_ID --show-token
```

Paste the private link into the tray and check the displayed host before allowing the connection. Only loopback accepts HTTP. Live threads and thread actions are scoped to this PC unless the hub owner explicitly allows cross-machine access. Listen and Read aloud also require the hub to advertise those controls.

Use the menu to select a speaker, mute or unmute, skip, copy the last reply, check **Health**, or open live threads and send a typed message. With permission for microphone access, tap **Tap to talk**, speak, then tap **Stop and review** (or hold the button and release it) to review the transcript and recipient. Local voice waits for **Send**. Paired voice also waits by default. An eligible unflagged, unambiguous draft can count down to send only when the hub owner has enabled auto-send. Escape cancels capture or the draft. The tray shows counts for pending phone approvals or secret requests.

On a test Windows PC, the paired tray measured under 0.003% of one logical CPU and about 19–23 MiB of private memory at idle over ten minutes with a loopback test hub. Real microphones, Bluetooth, the background talk key, starting at login, sleep and resume, and screen readers are still untested. See the [Windows tray checklist](docs/windows-app-checklist.md).

To remove the launcher, quit the tray and run:

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File "$env:LOCALAPPDATA\Programs\Hearwire Tray\Uninstall.ps1"
```

Add `-ForgetConnection` to remove the saved URL, local token and preferences. On the hub, `hearwire hub revoke "Windows tray"` revokes the credential and leaves the relay speaker registered.

Use `hearwire devices`, `hearwire switch my laptop`, `hearwire switch --here`, `hearwire mute` and `hearwire unmute`. Use `hearwire device rename ID "New name"`, `hearwire device alias ID desk` or `hearwire device alias ID -- -desk`. To retire a desktop, stop its relay before `hearwire device forget ID`.

## Uninstall

Run the same installer with `--uninstall`, and keep the custom agent settings variables set to the same values as at install time. Include `--hub-serve` for a Windows-hosted WSL hub. Uninstall removes owned service and agent hook integrations and cleans up the [global agent note](#global-agent-note). It also removes the hub's delivery receipt ledger in `~/.hearwire-receipts-<hash>` for the default spool, or beside a configured spool. Leave this short-lived ledger out of backups. Uninstall retains the checkout, virtual environment, cached models, configuration, and backups so you can recover them or reinstall. A Windows-hosted hub uninstall can start the recorded distro to remove its units. Ask before proceeding.

If you started the hub by hand, stop it before uninstalling. Uninstall keeps the receipt ledger and its quarantine if it cannot confirm the hub is idle.

## Final step after a successful setup

After the first agent reply has played and the user confirms hearing it, run `hearwire doctor` once and pass on its star line if it prints one, offering to star the repository for the user. Doctor prints that line only the first time it runs healthy on this checkout, so the request is made at most once. If it prints none, say nothing about stars.

Star only on an explicit yes, and only if an authenticated GitHub CLI login already exists (check with `gh auth status --hostname github.com` after consent), using `gh api -X PUT user/starred/writtenonwater99/hearwire-public`. If they say yes but there is no login or the request fails, give the link from the star line instead. A no ends the exchange. Never star automatically, log in, ask again, or ask during repair or after a reply the user did not hear.

Offering only the [GitHub link](https://github.com/writtenonwater99/hearwire-public) is always an acceptable way to complete this step.
