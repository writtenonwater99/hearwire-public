# How to verify Hearwire's privacy

Hearwire runs on your own machines and your own network. Hearwire has no accounts, analytics or crash reporting, and nothing you say or type is sent to Hearwire. hearwire.com only serves the public voice files at install time and a small release list for the optional update check.

Standard playback uses local files and local synthesis. The tables below distinguish the explicit download and update actions from the connections used by configured features.

---

## 1. Ports and network interfaces Hearwire opens

| Component | Interface and port | Who can reach it | When it runs |
| --- | --- | --- | --- |
| Desktop speaker (`speaker.py`) | **None** | Local filesystem spool only | Standalone or hub client |
| Agent hooks (`hook/speak.py`, `hook/codex.py`) | **None** | Local filesystem spool (or outbound SSH to your hub) | On agent reply / prompt |
| Hub API (`hearwire hub serve`) | **`127.0.0.1:3790`** (IPv4 loopback only; port configurable via `--port`) | Processes on the same machine only | Only when you run `--hub-serve` or `hearwire hub serve` |
| Phone / tablet access (optional) | **Tailscale Serve** (for example `https://<your-machine>.<your-tailnet>.ts.net:8443` → `http://127.0.0.1:3790`) | Only devices on your own tailnet with a valid per-device Bearer token | Only if you explicitly run `tailscale serve` |

Hearwire never binds `0.0.0.0` or `::`, never opens UPnP ports, and never enables Tailscale Funnel.

---

## 2. Network destinations

### A. Explicit downloads and updates

| Action | Destination | What it fetches | Verification |
| --- | --- | --- | --- |
| **Install** (`install.ps1` or `install.sh`) | `pypi.org` and `files.pythonhosted.org`, `download.pytorch.org/whl/cpu` on Linux, and uv's Python distribution source if Python 3.12 is missing. Speaker and phone-renderer installs also use the `thewh1teagle/kokoro-onnx` GitHub release and its CDN. | Missing Python 3.12, locked dependencies, and the Kokoro model (326 MB) and voice bank (28 MB) for playback. | uv installs from the committed lock. Hearwire checks the model and voice bank by **exact size and SHA-256** before saving them in `models/`. |
| **Update** (`hearwire update`) | The checkout branch's configured Git upstream. The original clone normally points to GitHub. A local Git remote can be used offline. | Git objects for the tracked branch. | Git fetches the tracked ref, and Hearwire applies a fast-forward update to a clean checkout. |
| **Check for a newer release** (`hearwire update --check`, or Windows tray Settings > About and updates) | `https://hearwire.com/releases/v1.json` only. Redirects are followed only within `hearwire.com`. | One anonymous GET of a small public list of version and build numbers (at most 64 KiB, 10-second limit). No cookies, tokens, pairing details or device identifiers are sent. The tray checks at most once a day when its panel opens, unless **Check for updates automatically** is off. | Checking downloads, installs and restarts nothing, and Git is not run. Anything outside [release feed contract v1](release-feed.md) is ignored as unreadable. **Update & Restart** (only when you select it) downloads the published Core ZIP from `https://hearwire.com/downloads/` with the same anonymous request, verifies its size and SHA-256, and replaces only Hearwire's code files, with a rollback backup. **Open download page** opens the fixed `https://hearwire.com/#apps` page in your browser. |
| **Add a language** (`hearwire lang add en\|es\|ja\|zh`) | Pinned Hugging Face revisions and the Kokoro ONNX GitHub release for Japanese. Japanese and Mandarin text frontends may also use PyPI through uv or pip. | Offline Whisper and language TTS assets in `~/.hearwire/packs/`, and the relevant text frontend packages. | Model assets are checked by **exact size and SHA-256**. Frontend installs use pinned, hash-checked requirements. |
| **Enroll a voiceprint** (`POST /v1/voiceprint`) | The pinned `csukuangfj/speaker-embedding-models` revision on Hugging Face. | The 26.5 MB WeSpeaker ONNX model when missing. The enrollment recording goes to your own hub for processing. The model download does not upload the recording to Hugging Face. | **Exact size and SHA-256** before saving, with verification on load. |
| **Switch on the wake name** (`hearwire wake on` or the tray toggle) | The sherpa-onnx keyword-spotting GitHub release and its CDN. | The pinned 17,626,723-byte Zipformer archive on explicit local enable if the verified files are missing. Later enables reuse the verified files. | **Exact size and SHA-256** for the archive and each extracted model file and vocabulary. |
| **Install the public voice states** | The installer requests missing states by SHA-256 from `https://hearwire.com/downloads/voices/`. With `--voices-from DIR` it reads local state files instead. It can fetch the pinned ungated English playback model from Kyutai on Hugging Face. | The states go into `~/.hearwire/voices/` and the model and tokenizer into the checkout's `models/` directory. | State requests carry no credentials, name their client only as `Hearwire-voice-download`, and follow only same-origin redirects. The installer checks exact size and SHA-256 before publishing each file locally. |

Cloning the repository or separately provisioning uv, Python, or OS packages uses the destinations of Git or the selected package manager. Package and asset servers may redirect or serve files through their CDNs.

> **Pocket TTS English weights:** The speaker verifies the pinned cache assets and default Bella voice before use. Pocket loads local files with Hugging Face offline mode enabled. Missing or mismatched assets produce a diagnostic and let ordinary playback fall back to installed Kokoro.

### B. Runtime hosts (after installation)

| Feature | Destination | When it happens | How to turn it off |
| --- | --- | --- | --- |
| **Cloud summary (opt-in)** | Your own **`claude` CLI** → Anthropic under your own account | Eligible Claude reply excerpts and away digests after you set `"summary": "cloud"`. `"summary_cross_vendor": true` or explicit legacy mode `"claude"` allows other sources. | `"summary": "off"` is the default. `"summary": "local"` uses a loopback model. |
| **Hub and relay (optional)** | Your own SSH host (`hub` in `config.local.json`) and your own configured HTTPS hub for paired clients. | Relays connect over SSH to exchange events and device state. Paired clients can fetch rendered audio and, when using talk-back, send audio or text to your hub. Remote desktop wake sends command text and routing metadata, while recognition stays on the desktop. Doctor can probe a configured SSH connection. | Leave `hub` unset for standalone use and omit pairing and tailnet publication. |
| **Local AI / Ollama (optional)** | **`http://127.0.0.1:11434`** (loopback only, proxies bypassed) | Local chat (`hearwire agent`), `summary: "local"`, and machine catalog discovery (`GET /api/tags`). | Set `"catalog_probe_ollama": false` to omit periodic local model discovery. Set `"summary": "off"` to disable summaries. |
| **Talk-back delivery and T3 controls (optional)** | Local T3 CLI or loopback T3 service, local `tmux`, or an agent terminal. | When enabled controls or a `hearwire tell` action deliver to an agent. The agent and its provider have their own network behavior. | Leave voice input and remote controls disabled if you only need playback. |
| **Hearwire MCP relay (optional)** | The owner's configured hub over tailnet HTTPS or a numeric loopback address on the same machine. | The configured MCP backend makes scoped requests for enabled tools. | Leave the Hearwire MCP integration unconfigured. |
| **MCP preview links** | Link validation performs no network request or DNS lookup. Approved external links are display-only. | The optional plain-text preview helper can read an approved port on the same machine via a direct loopback request. A normal installation sets up no preview listener or browser tunnel. | Leave previews unconfigured. |

---

## 3. How to watch Hearwire yourself

### Check listening sockets

- **Windows (PowerShell):**
  ```powershell
  Get-NetTCPConnection -State Listen | Where-Object { $_.LocalPort -eq 3790 }
  ```
- **macOS:**
  ```sh
  lsof -nP -iTCP -sTCP:LISTEN | grep -iE 'python|hearwire'
  ```
- **Linux / WSL:**
  ```sh
  ss -tlnp | grep -E '3790|python|hearwire'
  ```

Expected result:
- Desktop speaker / relay / hooks: **no listening TCP or UDP ports**.
- Hub (`hearwire hub serve`): **one listener on `127.0.0.1:3790`** (never `0.0.0.0` or `::`).

### Watch outbound connections with a local proxy trap or firewall

1. **Test suite + temporary hub (zero changes to your real setup):**
   Run the included verification script from the checkout:
   ```sh
   .venv/bin/python tools/scripts/verify_fresh_install.py          # macOS / Linux / WSL
   .venv\Scripts\python.exe scripts\verify_fresh_install.py  # Windows
   ```
   It runs a live temporary hub inside a disposable folder with `HTTP_PROXY`/`HTTPS_PROXY` pointed at a local trap socket and a Python `sys.addaudithook` monitor, and fails if any non-loopback DNS lookup, socket connect, or proxy hit occurs.

2. **Watch live processes from the OS:**
   - **Windows:** Open **Resource Monitor → Network** and filter by `python.exe`. Sysinternals TCPView is optional and requires approval to download if missing.
   - **macOS:** With approval for admin access, run `sudo lsof -nP -i -a -p <speaker_or_hub_pid>`. If declined, use the non-elevated listening socket check above.
   - **Linux:** Run `ss -tupn` or launch a test hub inside an isolated network namespace (`unshare -rn` on kernels allowing unprivileged user namespaces) with loopback only:
     ```sh
     unshare -rn sh -c 'ip link set lo up && .venv/bin/python hearwire.py hub serve --port 3790'
     ```

---

## 4. Running standalone without internet

For standalone offline use, install dependencies and models first. The verification script checks an isolated hub for external traffic. Use the network checks above to verify the running speaker and hooks on your setup.

1. **Disable cloud summaries** in `config.local.json` (on every machine that runs hooks, and on the hub if it renders phone audio):
   ```json
   {
     "summary": "off"
   }
   ```
   *(Or use a local Ollama model with `"summary": "local"`, `"summary_url": "http://127.0.0.1:11434/v1"`, `"summary_model": "llama3.2:3b"`.)*
2. **Use locally installed models:**
   - Pocket English and Kokoro synthesis need no network at runtime once verified assets are installed.
   - For English hub dictation without a Hugging Face cache, install the verified offline pack once while online: `hearwire lang add en` (stored in `~/.hearwire/packs/small.en/`).
   - For experimental wake listening, approve its model download when enabling it locally. Later runs can use the verified local model and installed speech pack offline in standalone mode.
3. **Check local retention:** Spoken transcripts and microphone WAV retention both default to off. Run `hearwire doctor` to count retained WAVs and `hearwire privacy purge` to remove them and logs idle over seven days after confirmation.

---

## 5. What Hearwire stores locally (and how to clear it)

| Location | Contents | Retention |
| --- | --- | --- |
| `<checkout>/hearwire-spoken.log` | Cleaned spoken text when `"spoken_log": true` | Capped at ~2 MB (keeps newest half) |
| `<checkout>/hearwire-{speaker,hook,relay,listener,input,bgfx,tap}.log` | Operational logs (audio device names, timings, errors) | Bounded per log. Listener, injector, and relay logs retain up to 1 MiB each plus one rotated segment. |
| `<hub>/talkback.jsonl` | Talk-back audit log: transcripts, routing verdicts, targets (text only, never audio) | Capped at 1 MB (keeps newest half) |
| `<hub>/events.jsonl` | Hub event spool (text only) | Hub rotates the live spool at its 256 KiB or 10-second threshold. |
| `<hub>/audio/*.m4a` | Rendered phone playback clips | Expire after five minutes. |
| `<hub>/tokens.json` | SHA-256 hashes of paired phone/tablet tokens (never raw tokens) | Until `hearwire hub revoke <name>` |
| `~/.hearwire/verification/voiceprint.json` | Optional 256-float speaker embeddings (never raw enrollment WAVs; owner-only `0600`) | Until `DELETE /v1/voiceprint` |
| `~/.hearwire/backups/`, or a `hearwire-backups` folder inside the folder named by `HEARWIRE_BACKUP_DIR` | Owner-only copies of agent settings, the files that hold the global agent note, and `config.local.json`, taken before Hearwire changes them. They can contain credentials already stored in those files. Hearwire makes only this folder private and never changes the folder `HEARWIRE_BACKUP_DIR` names. | Newest three per file. Kept on uninstall and by `hearwire privacy purge`; delete the folder by hand when you no longer need it. Older versions wrote `<file>.hearwire-<stamp>.bak` beside the file itself; the installer names any it finds and leaves them for you to delete. |
| `~/.hearwire/localchat.sqlite` | Local Ollama chat history (`hearwire agent`) | 100 threads and 2,048 total turns. Use `hearwire agent --delete THREAD` or `hearwire agent --clear`. |
| `<checkout>/inbox/audio/*.wav` | Raw WAVs from the desktop listener when `"keep_audio": true` | Pruned at 14 days / 500 MB while retention is enabled. Existing clips can be removed with `hearwire privacy purge`. |
| `~/.hearwire-receipts-<hash>/delivery.sqlite3` by default, or a sibling directory beside a custom hub spool | Opt-in delivery receipts keep pairing/key and body digests, route, outcome, IDs and time. They contain no message text, audio, signature, or secret. Hub doctor reports whether the ledger exists and its mode (`0600` or an owner-only Windows ACL). | Readable for 15 minutes. Hub housekeeping clears expired rows about every 10 seconds while running. Inspect with `hearwire privacy` or clear with `hearwire privacy purge`. Hub uninstall removes the ledger. Leave it out of backups. |

A corrupt ledger stays unavailable until its database and journal have been unchanged for more than 15 minutes. The hub then sets it aside in one owner-only, timestamped sibling directory and can accept new keyed requests. Doctor reports the quarantine. Privacy review counts an unreadable ledger as one artifact, and a confirmed purge or hub uninstall clears the archived files. Leave the archive out of backups as well.

### Purge retained data from a paired phone or tablet

A paired phone or tablet can preview and confirm a purge on the hub or on a registered relay. Choose one machine and the categories to clear, then review the preview before confirming. Desktop and relay credentials cannot use this API.

The eligible categories are kept microphone audio and rendered clips, spoken logs, event and session spools, inbox snapshots, local chat records, quiet digests, delivery receipts, and recognized operational logs idle for over seven days. A relay reports delivery receipts as unsupported because only the hub stores them. Older relays can still review and purge their other selected categories. The purge keeps the audit log, credentials and pairing records, voiceprints, voices and models, settings, and active delivery jobs. Source conversations in T3 or other agents remain in those tools and can repopulate inbox snapshots.

A leaked phone or tablet token can purge spoken logs, retained session text, and kept audio across all registered machines. It cannot purge the audit log, credentials, pairing, voiceprints, models, or settings. A remote purge can report a timeout after 15 seconds and still finish on the other machine. Preview again to see what remains.

To silence all hooks and `hearwire say` immediately without uninstalling, create an empty file at `~/.hearwire/tts-off` and delete it when you want speech back.
