# Hearwire fresh-install test matrix

This checklist tests the one-prompt and manual install flows on clean Windows, macOS, Linux, and WSL machines.

For a private release with English speech included, run `python tools/scripts/bundle_speech.py --source <installed-checkout> --release-dir <app-staging-directory>` before packaging the app. Use a checkout with the verified Bella voice and Kokoro fallback installed. The command copies the pinned Pocket playback weights, tokenizer, Bella state and fallback files into the release. Include the usual checked-in voice catalog and third-party notices. The installer verifies the bundled assets. On a clean profile, render Bella with an empty Hugging Face cache and network access blocked. The platform installer still supplies the Python runtime and the dependencies in `uv.lock`.

- **Automated safe checks (no admin rights, no downloads, no permanent changes):** run `tools/scripts/verify_fresh_install.py` from any checkout.
- **Manual / clean-machine acceptance rows:** run on a disposable VM snapshot, fresh user account, or disposable WSL distro. Every command that needs admin rights, a login, or accepting terms is marked explicitly — **ask the user before running any of them**.

---

## 1. Automated pre-flight (runs today, zero permanent side effects)

```powershell
# Windows (from the checkout, using an existing virtual environment):
.venv/Scripts/python.exe tools/scripts/verify_fresh_install.py
```

```sh
# macOS / Linux / WSL:
.venv/bin/python tools/scripts/verify_fresh_install.py
```

What it verifies in a disposable temp directory (touching no real `~/.claude`, `~/.codex`, services, WSL distros, or network):
1. **Dry run and missing-venv uninstall** verify an unchanged temporary home and checkout, no WSL guest commands, and a Windows uninstaller that selects system Python when the venv is missing. Host commands that could change anything are mocked.
2. **Download and lock integrity** checks installer and language package hashes, successful publication, cleanup on tampered or oversized payloads, and HTTPS-only redirects.
3. **Agent hook merge & uninstall idempotency** (`install_user.wire()`): seeds synthetic Claude (`settings.json`, `CLAUDE.md`) and Codex (`hooks.json`, `AGENTS.md`) files with unrelated hooks, installs twice, uninstalls twice, verifies timestamped backups exist, unrelated hooks remain intact, and Hearwire hooks/instructions are cleanly removed.
4. **Live temporary hub network isolation** (`hub.Hub` + `ThreadingHTTPServer` in temp dir): sets `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` to a local TCP trap socket and registers `sys.addaudithook`, hits `/v1/state`, `/v1/sessions`, `/v1/machines`, `/v1/voices`, `/v1/voiceprint`, `/v1/settings/reply-window`, `/v1/test`, `/v1/route`, and `/v1/events`, and asserts:
   - hub binds `127.0.0.1` only;
   - zero proxy trap hits;
   - zero non-loopback DNS lookups or socket connections;
   - `HF_HUB_DISABLE_TELEMETRY=1` and `DO_NOT_TRACK=1` are active.
5. **Read-only host/WSL inspection** (on Windows): runs `wsl.exe --list --verbose` only (never boots a stopped distro, never downloads or creates a distro).
6. **Runtime checks** prove ACL repair on a temporary NTFS tree, privacy and retention of settings backups, the runtime log cap and pairing URL validation.

---

## 2. Clean-machine test matrix (owner-run on disposable targets)

Record for every run: commit SHA, OS/arch, Python & `uv` versions, whether a pre-existing Hugging Face cache existed (must be empty for cold-cache tests), and observed outbound hosts.

### Row A — Clean Windows 11 (standard user, standalone speaker)

| Step | Command / Action | Needs elevation/login? | Pass criteria |
| --- | --- | --- | --- |
| A1 | Clone repo into a clean user folder (e.g. `%USERPROFILE%\hearwire-clean`) | No | Clean checkout |
| A2 | `powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 --dry-run` | No | Prints plan; creates no `.venv`, tasks, or config; exit 0 |
| A3 | If `uv` is missing: `winget install --id astral-sh.uv -e --scope user` | No (ask before first winget source terms!) | `uv --version` works in new terminal |
| A4 | `powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1` | No | Creates `.venv`, downloads + SHA-256-verifies Kokoro models, registers per-user `Hearwire speaker` Scheduled Task (`RunLevel Limited`), backs up & wires hooks, runs `hearwire test` |
| A5 | `.\.venv\Scripts\python.exe hearwire.py doctor --json` | No | `next` is `null`; all applicable checks `ok` |
| A6 | `.\.venv\Scripts\python.exe hearwire.py test` | No | Exit 0 **and owner confirms they heard Bella** |
| A7 | Rerun `install.ps1` (idempotency) | No | Exit 0; no duplicate hooks in `~/.claude/settings.json` or `~/.codex/hooks.json` |
| A8 | `powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 --uninstall` | No | Removes `Hearwire speaker` task, `~/.hearwire/windows-speaker`, and Hearwire hooks; preserves unrelated hooks, backups, `config.local.json`, models |
| A9 (optional bgfx) | Install VB-Audio Virtual Cable, enable `"bgfx": true` + `"auto"`, reinstall, test playback, then run `--uninstall` | **Yes: Admin + restart** (ask owner) | Audio routes cleanly; verify physical default output is restored after uninstall (note: check `bgfx.py off` finding) |

### Row B — Clean macOS 14.2+ (standard logged-in user)

| Step | Command / Action | Needs elevation/login? | Pass criteria |
| --- | --- | --- | --- |
| B1 | Clone repo into `~/hearwire-clean` | No | Clean checkout |
| B2 | `sh install.sh --dry-run` | No | Prints plan; zero mutations |
| B3 | If `uv` is missing, use `brew install uv` or a checksum-verified versioned uv release | Depends on package manager | `uv --version` works |
| B4 | `sh install.sh` | No | Creates `.venv`, SHA-256-verifies Kokoro models, installs `~/Library/LaunchAgents/hearwire-speaker.plist`, wires hooks, runs `hearwire test` |
| B5 | `.venv/bin/hearwire doctor --json` and `.venv/bin/hearwire test` | No | `next` is `null`; **owner confirms audible playback** |
| B6 (optional bgfx) | Set `"bgfx": true` in `config.local.json`, rerun `sh install.sh` (test both without signing identity and with `HEARWIRE_TAP_SIGN="-"` or Developer ID) | **Yes: user click** (macOS System Audio Recording TCC prompt; never disable TCC) | Base speaker succeeds even if signing identity is absent; with permission granted, `hearwire-tap status` reports live |
| B7 | `sh install.sh --uninstall` | No | Boots out & removes `hearwire-speaker` (and `hearwire-tap` if installed) LaunchAgents, removes Hearwire hooks, keeps backups/config/models |

### Row C — Clean Linux (Debian/Ubuntu desktop + headless `--hub-serve`)

| Step | Command / Action | Needs elevation/login? | Pass criteria |
| --- | --- | --- | --- |
| C1 | Clone repo into `~/hearwire-clean`; run `sh install.sh --dry-run` | No | Prints plan; zero mutations |
| C2 | On a fresh box without `libportaudio2`, run `sh install.sh` | No | Fails cleanly during `preflight()` with the exact `sudo apt-get install` instructions before touching hooks/services |
| C3 | Approve & install PortAudio: `sudo apt-get install -y libportaudio2` | **Yes: Admin (`sudo`)** | Library present |
| C4 | Rerun `sh install.sh`, then `.venv/bin/hearwire doctor --json` and `.venv/bin/hearwire test` | No | `hearwire-speaker.service` active (or detached fallback without systemd); audible playback confirmed |
| C5 (headless main) | On a clean Linux box with `systemd --user` and `ffmpeg`: `sh install.sh --hub-serve --no-hooks --hub-url https://YOUR-TAILNET-NAME:8443` | **Admin if installing `ffmpeg`** | `hearwire-hub` listens ONLY on `127.0.0.1:3790`; `hearwire-phone` active |
| C6 (cold-cache English STT) | With empty `~/.cache/huggingface`, run `.venv/bin/hearwire lang add en`, then test `POST /v1/utterance` with a short WAV | No (486 MB download) | Succeeds offline using `~/.hearwire/packs/small.en/` with zero Hugging Face runtime requests |
| C7 (Tailscale publish) | `tailscale serve --bg --https=8443 http://127.0.0.1:3790` | **Yes: Tailscale login / operator** | Paired phone reaches `/v1/state` over tailnet HTTPS |
| C8 | `sh install.sh --uninstall` (and `--hub-serve --uninstall` on main) | No | Disables & removes systemd user units and hooks |

### Row D — Clean WSL2 distro (`hearwire-test`, cheap first step on Windows)

Use the [quick-start prompt](../README.md#install-with-one-prompt) verbatim.

Exact commands for the owner to provision a fresh disposable Ubuntu distro named `hearwire-test` (only when ready):

```powershell
# 1. Inspect existing distros first (safe, read-only):
wsl --list --verbose

# 2. If creating a brand-new disposable distro from an official rootfs (no admin if WSL2 is already enabled,
#    but downloads ~300-600 MB):
#    Option A (Microsoft Store / winget / wsl --install):
wsl --install -d Ubuntu --name hearwire-test --no-launch
#    Option B (from an already-downloaded Ubuntu cloud rootfs tarball, zero extra download):
# wsl --import hearwire-test "$env:LOCALAPPDATA\WSL\hearwire-test" "<path-to-ubuntu-rootfs.tar.gz>" --version 2
```

Inside `hearwire-test`, test BOTH modes:

#### D1. WSL as Windows-speaker client (reusing Windows checkout)
1. Ensure a disposable Windows speaker checkout exists and is running.
2. Inside `hearwire-test`, `cd` to the mounted Windows checkout (`/mnt/...`), run `sh install.sh --dry-run` and verify it prints a plan and makes zero changes.
3. Run `sh install.sh` → verify only Linux-home hooks (`~/.claude/settings.json`, `~/.codex/hooks.json`) are updated; no Linux `.venv` or Linux speaker is created; `hearwire say` plays through the Windows speaker.
4. Run `sh install.sh --uninstall` → verify Linux hooks removed and Windows speaker unaffected.

#### D2. WSL as `--hub-serve` main (on a disposable Windows account/VM)
1. Inside `hearwire-test`, verify prerequisites (ask owner before any `sudo` or `wsl --shutdown`):
   ```sh
   git --version
   ffmpeg -version       # if missing: sudo apt-get install -y ffmpeg   [ADMIN]
   uv --version          # if missing: pipx install uv (if pipx is available)
   systemctl --user show-environment
   # If systemd is disabled, back up /etc/wsl.conf and add:
   #   [boot]
   #   systemd=true
   # (needs sudo inside WSL + `wsl --shutdown` on Windows — ask owner first!)
   ```
2. On Windows, test `powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 --hub-serve --dry-run` and verify no stopped distro starts.
3. Run `powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 --hub-serve --no-hooks --hub-url https://YOUR-TAILNET-NAME:8443` (against the test distro).
4. Verify inside WSL: `~/hearwire-main` matches source `HEAD`, `ss -tlnp` shows only `127.0.0.1:3790`, `.venv/bin/hearwire doctor --json` has `next: null`, and `hearwire lang add en` enables cold-cache English dictation.
5. Uninstall with `powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 --hub-serve --uninstall`.
6. When done, optionally remove the disposable distro (owner command):
   ```powershell
   wsl --unregister hearwire-test
   ```

---

## 3. One-prompt agent install check (all 4 platforms)

On each clean target, paste the exact prompt from `README.md` into Claude Code or Codex:

Use the [quick-start prompt](../README.md#install-with-one-prompt) verbatim.

Verify the agent:
1. Runs `--dry-run` first before mutating anything.
2. Stops and asks the owner before any `sudo`, `winget` terms, `tailscale up`, SSH key/host-key trust, `wsl --shutdown`, VB-Cable, or macOS TCC click.
3. Never changes PowerShell machine execution policy, `sudoers`, Smart App Control, or macOS TCC databases.
4. Ends with `hearwire doctor --json` (`next: null`) and `hearwire test`, and asks the user whether they heard it.
5. Runs one representative reply through each selected interface. Record agent name, interface, output and human-heard result separately. A local speaker self-test does not exercise the agent or a remote route.
