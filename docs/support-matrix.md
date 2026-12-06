# Hearwire support matrix

The public install path uses CPython 3.12 and the committed wheels in `uv.lock`. A test marked **Automatic** exercised the behavior shown in that row. A **Hand** result means the owner reported using it on their equipment. **Expected** is a supported target or documented path still awaiting an acceptance run. **Known failure** means a reproducible blocker or a dependency missing from the lock. **Out of scope** means Hearwire does not provide that product or install mode.

## Operating systems and CPU

| Setup | Status | Evidence and limits |
| --- | --- | --- |
| Windows 11, Intel or AMD x64 | Automatic, Hand | Windows 11 x64, CPython 3.12.16, uv 0.13.9, unprivileged token and throwaway profile. Real dependency install, Kokoro synthesis, CLI and hooks with a captured output stream and foreground speaker. The owner reports desktop use. |
| Windows 10 x64 | Expected | The native installer targets Windows 10 and 11. The wrapped terminal needs ConPTY on Windows 10 1809 or later. Windows 10 audio, task startup and Smart App Control behavior need separate checks. |
| Windows ARM64 or 32-bit x86 | Known failure | The native lock has no matching Torch build. Windows x64 emulation is unverified and the installer checks the host architecture. |
| macOS 14 or later, Apple silicon | Automatic on macOS 15, Hand | The clean macOS 15 ARM64 hosted installer passed the captured playback harness. The locked wheels target macOS 14 and ARM64. macOS 14 and the native LaunchAgent and audio paths still need separate acceptance. |
| Intel Mac, macOS 13 or older, Apple-silicon shell under Rosetta | Known failure | Locked inference wheels require macOS 14+ and ARM64. On an Apple-silicon Mac open a native shell before installing. |
| glibc 2.28+ Linux x86-64 | Automatic, Hand | Ubuntu 24.04 passed the clean hosted install and captured playback harness. Ubuntu 24.04 and Fedora 45 also passed in disposable WSL2 guests. Native Linux desktop audio, user-session services and the exact glibc 2.28 floor still need acceptance. |
| glibc 2.28+ Linux AArch64 | Expected | The lock contains CPython 3.12 wheels for both Torch CPU and ONNX Runtime. End-to-end resolution and playback still need a clean ARM64 run. |
| Linux with glibc older than 2.28, musl such as Alpine, or other CPU families | Known failure | The documented runtime is built around the locked x86-64/AArch64 glibc wheels. Other ABIs require a different build. |
| WSL2 x64 Ubuntu 24.04 alongside Windows | Automatic, Expected | Fresh guest, non-root install, captured audio, hooks and uninstall passed. Native Windows speaker reuse and WSLg physical output need dedicated acceptance runs. A WSL relay can reuse an already-installed Windows speaker with Python 3 and no Linux inference packages. |
| Fedora 45 x86-64 WSL2 base image | Automatic | The base image ships Python 3.15 and omits Git. A signature-verified Git RPM and uv-managed CPython 3.12 were staged without admin, then the captured install, playback and uninstall passed. |
| WSL on Windows ARM, WSL1 | Expected / Out of scope | An ARM64 glibc WSL2 Linux runtime is a candidate for a Linux hub. Native Windows ARM playback and WSL1 are outside the tested release matrix. |

For an unsupported desktop, a supported machine can play events. A generic tool can pipe replies into a Hearwire CLI running on that supported machine. The documented `--no-speaker --hub HOST` still resolves the full dependency lock. Windows-native ARM and Intel macOS have no documented native relay-only installer.

## Python, tools and install conditions

| Setup | Status | Evidence and limits |
| --- | --- | --- |
| CPython 3.12 and uv 0.13.9 available | Automatic | Locked install path and offline reinstall checked on the Windows profile. The project uses CPython 3.12 as its installer and CI target. |
| No Python but uv available | Automatic (failure injection), Expected (bootstrap) | The Windows bootstrap was driven through a failed Python lookup and download and reports `uv python install 3.12`. Successful managed Python download on a machine with no installed interpreter is still a manual check. |
| CPython 3.11 or older for runtime | Known failure | The package requires 3.12+. An older system Python can coexist with the 3.12 runtime. |
| CPython 3.13 and newer as a custom runtime | Expected | Some lock entries include wheels for later CPython versions. The installer creates a 3.12 environment and the matrix makes no compatibility claim for a hand-built environment on a later version. |
| uv missing | Automatic | Doctor prints the per-platform package-manager command. The installer stops and gives a user-level prerequisite. Bootstrap for Homebrew, winget terms or pipx may require a person. |
| Non-admin account | Automatic on Windows | The test processes ran without an elevated token. The native Scheduled Task path is still a clean-machine check. Linux PortAudio or WSL provisioning can require admin. |
| Home and checkout paths with spaces | Automatic | Windows temp home and checkout both contained spaces. PowerShell and Git Bash executed the written hook commands. |
| Non-ASCII Windows home, ASCII checkout | Automatic | The Windows profile was `Home café` with HOME, USERPROFILE, APPDATA and LOCALAPPDATA redirected. |
| Non-ASCII Windows checkout or its parent path | Known failure | With `Hearwire café` the locked eSpeak DLL failed to open its phoneme data. Use a permanent user-writable checkout with an ASCII-only absolute path, including any parent folders. |
| Corporate proxy or private TLS CA | Expected | Simulated model denial produced an actionable doctor report. Actual corporate proxy authentication, certificates, mirror rules and blocked release hosts need a test on that network. |
| Already installed, network goes away | Automatic | Local synthesis and both hooks ran with runtime Python network access disabled. Locked packages and verified model files supported reinstall offline on Windows. A cold install needs downloads or preseeded files. |
| Windows Smart App Control or antivirus blocking binaries | Expected / Known failure when blocked | Windows service registration uses the console Python path. No security setting was changed. A blocked executable is a blocker for that machine. Validate the package with the owner and capture the exact security product error. |
| Other hooks already present and custom Claude/Codex directories | Automatic | Existing entries and note text were used as sentinels. The harness checks merge, duplicate prevention, explicit instruction opt-out and restoration. Actual agents may still require restart and hook approval. |
| Symlinked Claude/Codex dotfiles | Automatic (path checks) | The installer accepts a linked settings or instructions file with an existing target inside the home directory. It can create a missing file if its linked parent already resolves inside the home. Create the target directory first if the override points to a missing subdirectory. Dangling file links and targets outside the home are refused. |
| Windows checkout through a OneDrive reparse point or junction | Refused | The installer requires real directories and files along the checkout path. Use a permanent local, user-writable checkout without reparse points. A local NTFS junction was tested. |
| Older Hearwire checkout or service with the same name | Automatic (ownership regressions), Expected (live upgrade) | Tests cover same-checkout migration and refusal to replace another checkout's service. Reinstall of the current code is covered. Real upgrade with historical settings remains a separate check. |

## Audio and agent integrations

| Setup | Status | Evidence and limits |
| --- | --- | --- |
| Captured output device | Automatic | The full production synthesis and playback loop emits PCM to the harness. The CLI waits for the speaker's completed record, and the harness requires nonzero samples. |
| Physical output device and audible speech | Hand | The owner reports using the voice on several machines. No independent listening test was part of the disposable-profile run. |
| No audio output device | Automatic | Failure injection checks the diagnostic. A local speaker needs an endpoint. A supported agent-only machine can use `--no-speaker --hub HOST`. |
| Bluetooth, USB, changing the default output | Expected | Route and reopen behavior have unit tests. Real devices, handoff and reconnection need a person. |
| Remote desktop, SSH-only login, containers | Expected | Output may vanish or be redirected. A single machine with no audio has no listening path. A supported relay or Linux hub has separate prerequisites. |
| Claude Code | Automatic | Synthetic Stop JSON via the exact installed command. Run a real agent, restart it after install and verify the hook it loaded. |
| Codex CLI | Automatic | Synthetic Stop JSON with a turn ID via the installed command. The user must approve the new hooks in Codex with `/hooks`. |
| T3 Code | Automatic (adapter/unit tests), Expected (fresh install) | Existing integration tests cover discovery and routing. Fresh-install playback and phone-to-T3 controls need acceptance with a live T3 session. |
| Gemini CLI, OpenCode, Aider | Automatic (adapter/unit tests), Expected (real agent) | Run `hearwire agents` to review supported setup. Aider's notification adapter announces readiness. Actual agent versions and hook approval were outside the captured run. |
| Cursor CLI | Expected | Try `hearwire run cursor-agent` or invoke `hearwire say` from a tool that provides a post-reply command. Native Cursor hooks are outside this matrix. |
| Generic command-line tool | Automatic (CLI/unit tests), Expected (live integration) | Pipe reply text to `hearwire say --project NAME --agent NAME` or use `hearwire event`. The tool must provide a reliable response event. |

### Hook command execution

| Integration | Windows | macOS, Linux and WSL |
| --- | --- | --- |
| Claude Code | Git Bash. Hearwire selects Bash explicitly for its Windows hooks. Install Git for Windows with Git Bash for this adapter. [Claude Code hook reference](https://code.claude.com/docs/en/hooks#command-hook-fields) | Bash. [Claude Code hook reference](https://code.claude.com/docs/en/hooks#command-hook-fields) |
| Codex CLI | PowerShell is preferred, with Command Prompt as a fallback. Hearwire uses a PowerShell invocation that either outer shell can pass through when the paths need quoting. PowerShell must be available for that invocation. Changed commands may need approval again in `/hooks`. [Codex shell selection](https://github.com/openai/codex/blob/main/codex-rs/shell-command/src/shell_detect.rs), [Codex hook launcher](https://github.com/openai/codex/blob/main/codex-rs/hooks/src/engine/command_runner.rs) | Codex's selected POSIX shell, typically Zsh on macOS and Bash on Linux, with `sh` as a fallback. [Codex shell selection](https://github.com/openai/codex/blob/main/codex-rs/shell-command/src/shell_detect.rs) |
| Gemini CLI | PowerShell. Setup refuses paths containing Gemini's hook placeholders, which the hook runner expands before passing the command to the shell. [Gemini hook runner](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/hooks/hookRunner.ts) | Bash, with the same placeholder rule. [Gemini hook runner](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/hooks/hookRunner.ts) |
| OpenCode V2 | Plugin launches an executable with an argument list and shell disabled. | Same argument-list launch. |
| Aider notification | Command Prompt. Setup refuses `%` and `!` in the checkout or Python path because cmd.exe can expand them inside quotes. Existing notification settings stay under the user's control. [Aider notification runner](https://github.com/Aider-AI/aider/blob/main/aider/io.py) | The system `/bin/sh` through Python's notification runner. [Aider notification runner](https://github.com/Aider-AI/aider/blob/main/aider/io.py) |
| Generic command-line tool | Pass the executable and arguments separately when the tool supports that. For a command string, quote for the caller's configured shell. | Same argument-list preference. The caller chooses the shell for a command string. |

## Layouts and continuing verification

| Setup | Status | Evidence and limits |
| --- | --- | --- |
| One machine with a speaker, no hub | Automatic | This is the captured install path on Windows. |
| Several supported machines with a Linux/WSL2 hub | Automatic (local hub and relay tests), Expected (full setup) | Separate user-service, SSH enrollment, pinned host key and network acceptance required. The matrix uses synthetic unreachable-hub output without SSH. |
| Phone as only output with a Linux hub | Expected | Requires a working hub, reachability and an installed paired app. Public app availability and push-to-talk need a human check. |
| macOS hub with a local speaker | Automatic (foreground routing and service fakes) | Apple silicon with macOS 14 or later and an active user session. Phone clips require FFmpeg. Physical playback, LaunchAgent activation and pairing with a real phone need a hand check. |
| Native Windows hub with a local speaker | Automatic (foreground routing and service fakes) | Windows 10 or 11 x64 with per-user Scheduled Tasks and private ACLs. Phone clips require FFmpeg. Physical playback, logon activation and pairing with a real phone need a hand check. |
| Phone alone, Android native app, headless macOS hub | Out of scope | The phone needs a hub, Android has no shipped client, and the macOS installer requires a local speaker for hub hosting. |

### Reproduce

From a committed checkout with Git, CPython 3.12 and uv, use:

```text
python tools/scripts/install_matrix.py --report install-matrix.json
```

The harness uses a bundle generated from committed `HEAD`. Pass `--bundle PATH` to use an existing local bundle. It starts with a fresh home and fresh dependency and model caches. Use `--uv-cache`, `--model-cache` and `--offline` for a repeat with seeded caches. `--unicode-checkout` also puts non-ASCII characters in the checkout path. The JSON report includes per-step times, model file bytes, compressed wheel payload sizes where the lock records them, unpacked cache footprint, captured PCM size and doctor reports. Protocol overhead and failed/retried transfers are excluded from the wheel payload sum.

The harness substitutes device enumeration, the output stream and desktop service lifecycle to avoid host audio and real task or service changes. It exercises installed executables, hook stdin, real models and the production speaker. Uninstall is checked for removal of active wiring and the appended instruction. Backups, configuration, models and the checkout are retained by the product. The harness removes its disposable tree.

The hosted matrix uses Windows Server 2025 x64 (a Windows installer/CLI test), macOS 15 ARM64, macOS 15 Intel (early platform rejection only), and Ubuntu 24.04 x64. On a cold Actions cache, dispatch with `populate_dependency_cache` to allow pinned package downloads. Routine runs use the uv cache offline and download verified Kokoro models only on a model-cache miss, in addition to Actions infrastructure. Native service registration, physical audio, Bluetooth, phone pairing and real agent trust prompts need separate acceptance.

### First hosted run

The first hosted run was an independent clean-machine run. The installer harness passed on macOS 15 ARM64 and Ubuntu 24.04 x64. Intel macOS passed the early refusal check. Windows Server 2025 failed before playback when ACL repair could not verify its own output on the elevated runner. The original suite results were:

| Runner | Original suite result | Findings |
| --- | --- | --- |
| Ubuntu 24.04 x64 | 1,485 passed, 1 failed, 22 skipped, 2 xfailed | The Windows service fixture reached Windows-only ACL repair on POSIX. |
| Windows Server 2025 x64 | 1,337 passed, 152 failed, 10 errors, 9 skipped, 2 xfailed | The elevated ACL verifier failure cascaded into bearer token, binding, speaker verification and installer tests. |
| macOS 15 ARM64 | 1,479 passed, 7 failed, 22 skipped, 2 xfailed | Four consent tests matched `private` in the temp path. The Windows service fixture, loopback privacy audit and partial-header close test also failed. The original timeout log did not identify the stalled operation. |
| macOS 15 Intel | Suite setup failed | The lock lacked a compatible cryptography wheel. This row now runs only the early installer refusal. |

Windows private storage requires a grant to the installing user's SID. SYSTEM and BUILTIN Administrators are the only other permitted grants. Files created by the current user have an explicit user owner. Existing files owned by BUILTIN Administrators can be checked and repaired when the current token has that group enabled. Repair sets the installing user as owner and verifies a protected DACL. Owner-only secret files require the current user's ownership and sole grant. Other users, Authenticated Users, Users, Everyone and app-container or sandbox groups fail the check on both elevated and standard accounts.

A follow-up run confirmed the elevated Windows install fix, the complete Ubuntu job, and the Intel macOS refusal. The Windows suite had 1,522 passes and three failures from tests comparing textual SID aliases; the delivery cases reported the built-in Administrator as owner (`LA`). The assertions now compare decoded SIDs and require the delivered file and its directory to have protected DACLs with only that account granted access. On Apple silicon the verifier traced the remaining timeout to the HTTP server's reverse lookup during bind. The hub now binds its numeric loopback socket without that lookup. The next hosted run will verify both changes.

The first run reported skip totals without per-test reasons. These counts follow the suite's platform and optional dependency checks. Subsequent hosted runs print the actual reasons with `pytest -rs`.

| Runner | Skipped checks and reasons |
| --- | --- |
| Ubuntu 24.04 x64 (22) | **19 Windows-only checks.** `test_install_ownership.py` (5) covers NTFS repair and PowerShell bootstrap/uninstall. `test_security_review2.py` (4), `test_relay_hardening.py` (4), and `test_speaker_verification.py` (2) cover NTFS ACL enforcement. `test_speaker_mutex.py` (1) checks a named Windows mutex, `test_t3_start_fallback.py` (2) checks the Windows desktop launcher and CLI overrides, and `test_windows_backend.py` (1) checks DPAPI. **3 optional checks.** The rich-card image encoder needs Pillow, the Chinese no-disk-cache test needs jieba, and the offline Pocket model test needs a seeded checkpoint. |
| Windows Server 2025 x64 (9) | **6 POSIX-only checks.** `test_privacy_audit.py`, `test_relay_clients.py` and `test_product.py` check POSIX ownership or mode bits, `test_relay_broker.py` replaces an open spool file, `test_terminal_wrapper.py` needs POSIX line discipline, and `test_speaker_machine.py` needs `fcntl`. **3 optional checks.** The Pillow, jieba and cached Pocket cases listed above. |
