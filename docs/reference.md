# Hearwire reference

## Commands

Use the CLI from the checkout’s virtual environment.

| Command | Purpose |
| --- | --- |
| `hearwire test` | Play one line on this machine and wait until the speaker reports it played |
| `hearwire doctor` | Check models, the speaker service, the output device and hub settings |
| `hearwire say "Build complete" --project Dashboard --agent build` | Speak from any tool or script |
| `hearwire event` | Speak one JSON event from stdin |
| `hearwire key-updates status` | Show the saved focus and up to 40 recently reported thread IDs |
| `hearwire key-updates follow ORIGIN THREAD` | Save one exact thread for Key updates on a compatible hub |
| `hearwire key-updates off` | Return to Results only |
| `hearwire voice preview Bella` | Render Bella to M4A with FFmpeg or WAV otherwise. |
| `hearwire voice use Bella --agent codex` | Select Bella for Codex replies. |
| `hearwire voice list` | Show installed states for Bella, Diana, Sarah and Heart. Hearwire defaults to tuned Bella and falls back to standard Kokoro Bella when Pocket playback is unavailable. |

## How it works

Key updates is a private hub feature. The default is Results only. After updating the hub and participating relays, use the owner CLI to find the origin and thread IDs with `hearwire key-updates status`, then copy that pair into `hearwire key-updates follow ORIGIN THREAD`. The saved choice applies to one thread across your shared speaker setup. Available progress depends on what its agent reports.

Automatic progress needs the Key updates versions of the origin publisher, hub and selected desktop relay/speaker. Older relays ignore progress. When an iPhone is the selected speaker, it continues receiving ordinary replies. Saving a focus is possible before all components are updated.

To hear the first public sentence on a new request, add the exact thread ID to `"spoken_opening_threads": ["THREAD-ID"]` in the origin’s `config.local.json` and restart its relay. Follow the same origin and thread on the hub. The relay can use the agent’s public opening commentary from a supported T3 projection or a registered standalone Codex session. An adapter that only publishes a final reply speaks when the reply is ready.

A registered terminal integration can run `hearwire progress --thread ID` to get the current working revision, then `hearwire progress --opening --thread ID --turn REVISION "I’ll check why the audio stopped."` to publish its own user-visible opening. Set the same local opt-in for that thread.

One fresh opening can play during the first 30 seconds of a request. A quick final answer retires a queued opening. Routine edits stay quiet. When a thread genuinely needs input, Hearwire can give a short cue after five seconds. Mute, quiet hours and the selected speaker apply.

In global Talk on an updated hub, ask “What’s everyone working on?” for up to three recent thread updates. This requested report uses ordinary v1 speech on the manually selected speaker, including older desktop relays, or the configured routing rules when speech policy is active. A desktop limited to its own origin hears activity from that machine. The summary uses thread names and lifecycle reports and honors mute and quiet hours. In an open thread, the same words go to that thread through its normal composer.

Agents submit events to a local spool. One resident speaker cleans Markdown, prioritizes alerts and streams audio to your output device. An optional hub holds a JSON-lines queue. Each event follows the device selected on the hub. The selected device handles its own events directly. Run `hearwire devices` to see the selected speaker and availability. Move speech with `hearwire switch mac` or `hearwire switch --here`. For one local line use `hearwire say --here "Build complete"`. Agent hooks follow the hub.

The hub can render clips for the Hearwire iPhone app on Linux and WSL2, and on macOS and native Windows when installed with a local speaker. Get [Hearwire for iPhone on the App Store](https://apps.apple.com/us/app/hearwire/id6839353049). On Windows, Hearwire can duck other apps and can add its optional background effect with VB-Cable. On macOS 14.2+, the optional hearwire-tap helper handles both effects. Linux playback has no music ducking.

The installer wires Claude Code’s Stop, Notification, UserPromptSubmit, SessionStart, subagent and elicitation events. Claude Code PermissionRequest is enabled only with phone approvals. Codex uses Stop, PermissionRequest, SessionStart and UserPromptSubmit.

Run `hearwire agents setup gemini`, `hearwire agents setup opencode` or `hearwire agents setup aider` to review and approve settings changes in an interactive terminal. These adapters have automated tests with synthetic settings. With approval, `hearwire mcp install cursor` edits Cursor’s MCP configuration to add a `speak` tool. Cursor speaks when its agent calls the tool. Tools with a post-response callback can pipe text into `hearwire say --agent local --project Notes`. Use `--kind notify` for alerts.

Typed `hearwire tell` can deliver a reply to a T3 Code thread, a tmux pane or a terminal started with `hearwire run`. The classifier is an advisory tripwire that adds a confirmation step for messages it flags. The agent’s own permission system and the owner’s confirmation are the safety boundary.

The installer merges the native Stop hook on reruns. Each callback can queue an agent reply. Two turns can legitimately have identical final text, so replaying a callback can repeat speech. Claude Code's documented Stop payload has no per-turn identifier. Codex supplies a turn ID and can continue a turn after Stop. [Claude Stop input](https://code.claude.com/docs/en/hooks#stop-input) · [Codex Stop fields](https://developers.openai.com/codex/hooks#stop)

For an unattended one-shot `hearwire run`, a Claude Code or Codex hook that receives a final reply takes care of speech. A qualifying command with plain output can otherwise read its last line on exit. When the wrapper sees a native session start, or wraps the Claude executable directly, it waits up to one second for an asynchronous final hook. The coordination flag lives in the wrapper's temporary mailbox and contains no reply text. A hook arriving after that window, or unable to update a busy mailbox, can repeat the line. Ctrl-^ still reads a line when you ask.

### Standalone Codex and Claude conversations

To send a turn directly from the phone, host a project on its enrolled machine. From that project, choose either native provider, for example:

```text
hearwire mcp host codex --title "Budget on laptop" --artifacts "/absolute/path/to/shared-images"
```

Leave the host terminal open. On the phone, open its title under **Agents**. Sending the first message starts the native conversation. Later messages, including a caption and up to four photos, continue that same native session. A completed reply appears in the phone timeline and goes to the selected speaker when voice is on. The native agent can request an ordinary choice or share an image or preview through the bound tools where its own tool permissions allow. The managed session uses a read-only provider configuration.

The terminal prints a **host ID**. After closing the host, run `hearwire mcp host --continue HOST_ID` on the same machine to restore its project, phone thread and native conversation. An open host runs up to eight hours per invocation. After an interruption with uncertain delivery, check that turn in the provider. To retire it without sending it again, run `hearwire mcp host --continue HOST_ID --acknowledge-uncertain TURN_ID` using the exact ID printed by the host. An uncertain first turn requires starting a new host because the provider might already have created a different conversation.

#### Enroll an origin for conversations

Run the issuer on your private hub. Supply the hub's actual spool and the HTTPS tailnet URL used by the origin. Use a new, absolute output path. This grant covers ordinary text, photos, questions, shared previews and speech in conversations the grant creates. Typed approvals, secrets and phone controls require separate credentials.

```sh
hearwire mcp enrollment issue --hub-spool "$HOME/.voice-spool" --hub-url https://hub.example.ts.net --origin laptop --output "$HOME/laptop-conversation.json"
```

The issuer prints a non-secret grant ID. Transfer the owner-only file to the origin through your private SSH connection. Keep your copy private and install it on the origin using its absolute path.

```sh
hearwire mcp enrollment install --file /absolute/private/path/laptop-conversation.json
```

The origin stores the credential in `~/.hearwire/mcp-conversation.json`. New hosted and launched conversations prefer this credential. Existing sessions stay bound to the enrollment they started with. You can revoke one grant from the hub using `hearwire mcp enrollment revoke --hub-spool "$HOME/.voice-spool" --id GRANT_ID`.

#### Other clients that support MCP

Run `hearwire mcp bind --conversation-only --title "Design review" --agent "My editor" --artifacts /absolute/path/to/shared-images` on the enrolled origin. It prints a private binding file path. Configure that one client session to start the stdio server with `hearwire mcp serve --binding <printed-path>`. It can pull phone messages with `inbox`, receive ordered images with `receive_photo`, ask an ordinary question, share a preview, and speak a reply. Its own MCP tool approvals still apply.

With a conversation-only enrollment, add `--allow-thread-cards` when starting or continuing a managed host to let its agent ask ordinary questions, publish HTML previews, and share images from the selected artifacts folder. This option lasts for the current host run. Answers appear inside the phone thread.

#### Working in the provider terminal

On a machine already enrolled as a Hearwire MCP origin, launch the native CLI from the project you want to work on.

```text
hearwire mcp launch codex --title "Budget on laptop" --artifacts "/absolute/path/to/shared-images"
hearwire mcp launch claude --title "Budget on Mac" --artifacts "/absolute/path/to/shared-images"
```

Use a local absolute directory on Windows, such as `C:\Users\me\shared-images`. Add `--resume <native-session-uuid>` to continue a specific saved Codex or Claude conversation. Each invocation creates a new Hearwire conversation and supplies its tools through that provider process's MCP configuration. Open its title on the matching machine under **Agents** on the phone after the provider connects. The binding lasts up to eight hours. The launcher removes its binding file when the provider exits.

Ask the agent to check its Hearwire `inbox` for text or call `receive_photo` to accept pictures. That call opens a ten-minute photo window. A later call collects the queued pictures in their original order with the caption. The agent can also call `ask` for an ordinary choice, `share_preview` for a self-contained mockup, `show_image` for an image under the selected directory, or `speak` for the selected speaker. Provider tool approval still applies. Phone sends wait for the agent to collect them. Existing bare terminals continue to advertise their own supported actions.

## Event format

Send this object to `hearwire event` on stdin, or append it as one UTF-8 line to the hub’s `events.jsonl`. End every record with a newline. Use a single append operation per record. The relay follows new lines while connected. The queue is for live notifications and does not replay a disconnected device’s backlog.

```json
{"version":1,"kind":"speak","text":"Tests passed.","agent":"build","project":"Dashboard"}
```

Version and nonblank text (up to 16,384 characters) are required. Kind defaults to `speak` and also accepts `notify`. Agent defaults to `generic`, project to an empty string, both up to 120 characters. Optional `_spooled_at` is Unix time in seconds. Relays discard timestamped events older than 90 seconds.

## Configuration and troubleshooting

Edit `config.local.json` beside [config.json](../config.json) and restart the Hearwire services. Set `hub` to an SSH alias or user@host, `hub_directory` to a POSIX path relative to the remote home or an absolute path, and `device` to a unique name (defaults to the hostname). Leave hub unset for one machine. An unusable value disables the hub and is reported by `hearwire doctor`; speech then stays local. Configure SSH ports and identities using your existing SSH client.

| Setting | Purpose |
| --- | --- |
| engine, pocket_voice, voice | The default install uses Pocket with tuned Bella. If the Pocket state or model is unavailable, Kokoro speaks with af_bella. |
| duck_factor, duck_release_ms | Other Windows apps’ volume fraction during speech and restoration time |
| sound-mix.json | Written by the tray’s Settings > Sound mix: Bella volume, background level while she speaks and muffle. Once present it replaces duck_factor, bgfx_gain_db and bgfx_cutoff_hz; the speaker and bgfx follow it without a restart, and the background is lowered once (by bgfx while its filter is live, by ducking otherwise). Delete it to return to the config values. Preview plays a stock Kokoro af_bella line over a synthesized bed on the physical output Bella uses (never through the cable, so it is not filtered or lowered twice) and stops when she speaks, that output changes or the device is lost. |
| output_device | Output device name substring, otherwise system default |
| switch_cue, switch_name, switch_cue_style | Chime and project announcements |
| switch_name_agent_voice | Use the announced agent’s voice for the project name. Set to false to use Bella. |
| github_star_prompt | Set to false to stop `hearwire doctor` printing its one-time GitHub star line. |
| spoken_log | Opt in to the local transcript in hearwire-spoken.log |
| bgfx, bgfx_out | Enable background effects on Windows or macOS, and select the physical Windows output |

Kokoro-derived Pocket voice entries can record a `prompt_speed` multiplier in [the voice catalog](../voices/catalog.json). The export pipeline uses it when synthesizing the reference WAV. Retuning a voice requires exporting a new state and updating its checksum and size. Pocket plays the resulting voice at its native pace.

Run `hearwire test` to prove playback and `hearwire doctor` for model, heartbeat, output-device and hub checks. Inspect `hearwire-speaker.log` after a silent test. Restart agent sessions after installing hooks. Approve Codex hooks in its hooks interface. See [SETUP.md](../SETUP.md) for the repair workflow.

To silence this machine’s hooks and `hearwire say`, create the empty file `~/.hearwire/tts-off` and delete it to resume. Use `hearwire mute` to mute ordinary shared playback. In Claude Code, sending `voice off` or `voice on` as a whole message mutes or unmutes that one session, and `voice name Some Name` sets its spoken name.

## Privacy

Desktop speakers synthesize locally. For phone playback the hub synthesizes the audio and the paired app downloads it over HTTPS.

- With a hub, event text travels over your own SSH connection to the hub and on to the selected device.
- `spoken_log` and `keep_audio` default to false. Enabling them keeps spoken text in `hearwire-spoken.log` or microphone WAVs in `inbox/audio/`. Doctor reports retained WAVs. `hearwire privacy purge` removes retained WAVs and logs idle over seven days after confirmation.
- Summaries default to off. For long agent replies, Hearwire speaks a first portion and uses a short local extract for the rest. With `"summary": "cloud"`, the Claude CLI summarizes eligible Claude reply excerpts with tools disabled and sends the excerpt to Anthropic under your account. `"summary": "local"` uses a loopback model. Events from `hearwire say` are never summarized. See [setup](../SETUP.md) for cross-vendor consent and upgrade behavior.
- Local chats live in `~/.hearwire/localchat.sqlite` and have retention limits. Use `hearwire agent --list`, `hearwire agent --delete THREAD`, or `hearwire agent --clear` to manage them.

## License FAQ

Hearwire is source-available under the Functional Source License, Version 1.1, ALv2 Future License (FSL-1.1-ALv2). This summary is a convenience; the [LICENSE](../LICENSE) text governs.

- **Can I use it for free and adapt it?** Yes. You may use and adapt Hearwire under the license’s Permitted Purpose terms. Personal use, internal business use, non-commercial education and research, and professional services for other licensees are all permitted.
- **Can I offer a competing product?** No. Making Hearwire available to others in a commercial product or service that substitutes for it, or offers the same or substantially similar functionality, is a Competing Use. That restriction ends for each version two years after its release, when the version also becomes available under the Apache License 2.0.
- **Can I fork or redistribute it?** Yes, under the same terms. Include the license or a link to it and keep the copyright notices. The license grants no right to the Hearwire name or logo, so a fork must use its own name; see [TRADEMARKS.md](../TRADEMARKS.md).
- **What about the models and libraries?** They are not part of Hearwire and keep their own licenses. The installer downloads its dependencies to your machine. This repository includes small synthetic test and preview WAVs. See [THIRD_PARTY.md](../THIRD_PARTY.md).
