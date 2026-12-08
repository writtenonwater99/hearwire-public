# Release feed contract v1

Hearwire learns about newer releases from one small public document:

```
https://hearwire.com/releases/v1.json
```

```json
{
  "schema": 1,
  "releases": {
    "windows": {"version": "0.1.0", "build": 1},
    "linux":   {"version": "0.1.0", "build": 1},
    "macos":   {"version": "1.0.0", "build": 6},
    "ios":     {"version": "1.0.0", "build": 17}
  }
}
```

## Rules

- `schema` is the integer `1`. A larger integer means a newer contract. Clients report it as "uses a newer format" and point to the download page.
- `releases` maps a platform to its newest **downloadable** release. The platforms are `windows`, `linux`, `macos` and `ios`. An omitted platform has no published release yet.
- Each release has two required fields:
  - `version` is `MAJOR.MINOR.PATCH`. Each part is plain decimal digits with no leading zeros, so `1.0.0-beta` and `v1.0.0` are both invalid.
  - `build` is an integer from 1 to 2147483647. Builds only increase within a platform.
- A release may also name its Core package with all three of these fields, never only some of them:
  - `url` is a `.zip` under `https://hearwire.com/downloads/` (no port, user, query, fragment or `..`).
  - `sha256` is the package's SHA-256 as 64 lowercase hex digits.
  - `size` is its exact length in bytes, from 1 to 100 MiB.
- Version 1 is closed. Any other key at any level makes the whole document unreadable. So do a package field that breaks the rules above, a duplicate key, a non-JSON constant such as `NaN`, a body over 64 KiB, or a response that is not `200`. The feed can never name a command, and a package address can only point into hearwire.com downloads.
- Releases compare by the numeric `(major, minor, patch)` triple, then by `build`. So `0.10.0` is newer than `0.9.9`, and `0.1.0` build 3 is newer than `0.1.0` build 2.

## Client behaviour

- **Request:** each check sends one anonymous `GET` with the fixed header `User-Agent: Hearwire-update-check`. It never sends cookies, credentials, pairing secrets or device identifiers.
- **Limits:** the request has a 10-second limit and reads at most 64 KiB. It follows at most three redirects, and only within `https://hearwire.com`. Any other redirect is refused.
- **Download page:** the user's own action opens a fixed download page. Windows uses `https://hearwire.com/#apps`. Other platforms use `https://hearwire.com/downloads/<platform>/`. Nothing is downloaded, installed or restarted automatically.
- **404 or 410:** the client reports "No releases are published yet".
- **Other failures:** a failed connection or timeout reads as offline. Any other error or unreadable content is reported as unavailable. A failed check never changes what is installed.

### Windows tray

Settings has an **About and updates** section. It shows the installed version and build, the result of the last check and a **Check now** button.

- **Automatic check:** when the panel opens, the tray checks in the background at most once a day. Turning off **Check for updates automatically** stops this check and hides the badge.
- **Update available:** a newer build shows a quiet footer badge, with no sound, popup or notification balloon. **Later** hides that build until a newer one is published.
- **Update & Restart:** when the newer release names a Core package, the badge and Settings offer **Update & Restart**. Only after the owner selects it, a background worker downloads the package (redirects may not leave `hearwire.com`), checks its exact size and SHA-256 before writing anything, rejects any ZIP entry with `..`, an absolute or drive path, a link or a device name, and checks that the package declares the published build. It then stages the code (`core/`, `hook/`, `desktop/`, `agent_adapters/`, `locales/`, `pyproject.toml` and the root `.py` launchers) in `.hearwire-update/`, backs up every file it replaces to `.hearwire-update/backup-<time>/` (the newest three are kept) and swaps the files in. Any failure restores the backed-up files. `.venv`, `models/`, `voices/`, `config.local.json`, `sound-mix.json`, the spool and other local state are never written. Progress reads **Downloading update…**, **Verifying…**, **Installing…** and **Restarting Hearwire…**. A detached helper then waits for the tray to exit, restarts the `Hearwire speaker` task if this install runs it, and reopens the tray. A Git checkout is not updated in place; use `hearwire update`.
- **Open download page:** without a package, or when installing failed (the current version is kept), the offer opens the fixed download page instead.
- **Saved state:** the results and choices are stored in `tray.json` as `update_checks`, `update_checked_at`, `update_ok_at`, `update_state`, `update_latest`, `update_artifact` and `update_later`. Older trays ignore these keys.

### Command line

`hearwire update --check` reports the installed release, the published release and the result. It is read-only: it never runs Git or writes files. It exits with `0` when the feed was read and `1` when it could not be read. Plain `hearwire update` still fast-forwards the checkout from its Git upstream.

On a Mac, the feed's `macos` entry describes the menu-bar app, which reports its own updates. A Python checkout on a Mac has no channel of its own, so `--check` explains this instead of comparing.

## Installed builds in this checkout

`app_updates.VERSION` must match `pyproject.toml`. `app_updates.BUILDS` declares this checkout's build for each platform.

Windows 0.1.0 shipped before builds were numbered and counts as build 1. The first notice-capable Windows build is **0.1.0 build 2**.

Against a feed that still lists Windows 0.1.0 build 1, this build reports that it is newer than the published release and shows no badge.
