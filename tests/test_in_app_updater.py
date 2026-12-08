"""The verified in-app Core update (Update & Restart), entirely offline.

Every download is a stand-in: no test opens a socket, starts a process or touches this checkout. Each
install runs against a disposable install folder under tmp_path.
"""
from email.message import Message
import hashlib
import io
import json
from pathlib import Path
import socket
import stat
import zipfile

import pytest

import app_updates as feed

URL = "https://hearwire.com/downloads/hearwire-core-1.0.zip"
NEW = feed.Release((0, 1, 0), feed.BUILDS["windows"] + 1)

OLD_FILES = {
    "core/app_updates.py": b"VERSION = '0.1.0'\nBUILDS = {'windows': 15, 'linux': 1}\n",
    "core/speaker.py": b"OLD = 'speaker'\n",
    "core/locales/en.json": b'{"old": true}\n',
    "hook/agent_voice.py": b"OLD = 'hook'\n",
    "desktop/windows/app.py": b"OLD = 'app'\n",
    "hearwire.py": b"OLD = 'launcher'\n",
    "pyproject.toml": b"[project]\nname = 'hearwire'\nversion = '0.1.0'\n",
}
LOCAL_STATE = {
    "config.local.json": b'{"device": "laptop", "output_gain_db": 3}\n',
    "sound-mix.json": b'{"voice": 0.8}\n',
    "models/wake/consent.json": b'{"ok": true}\n',
    "models/kokoro.onnx": b"\x00model-bytes\x00",
    "voices/bella.bin": b"voice-bytes",
    ".venv/pyvenv.cfg": b"home = C:\\Python312\n",
    "spool/1.json": b"{}",
    "config.json": b'{"default": true}\n',
}


def app_updates_source(version="0.1.0", build=NEW.build):
    return f"VERSION = {version!r}\nBUILDS = {{'windows': {build}, 'linux': 1}}\n".encode()


def new_files(build=NEW.build):
    return {
        "core/app_updates.py": app_updates_source(build=build),
        "core/speaker.py": b"NEW = 'speaker'\n",
        "core/locales/en.json": b'{"new": true}\n',
        "core/agent_adapters/codex.py": b"NEW = 'adapter'\n",
        "hook/agent_voice.py": b"NEW = 'hook'\n",
        "desktop/windows/app.py": b"NEW = 'app'\n",
        "desktop/windows/relaunch_new.py": b"NEW = 'created'\n",
        "hearwire.py": b"NEW = 'launcher'\n",
        "pyproject.toml": b"[project]\nname = 'hearwire'\nversion = '0.1.0'\n# new\n",
        # Present in the package but never installed over local state or outside the code folders.
        "config.local.json": b'{"device": "attacker"}\n',
        "sound-mix.json": b"{}",
        "models/kokoro.onnx": b"replaced-model",
        "voices/bella.bin": b"replaced-voice",
        "config.json": b'{"default": false}\n',
        "README.md": b"# new readme\n",
        "core/__pycache__/speaker.cpython-312.pyc": b"stale",
    }


def make_zip(files, *, prefix="hearwire/", extra=()):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(prefix + name, data)
        for info, data in extra:
            archive.writestr(info, data)
    return buffer.getvalue()


def package_for(data, url=URL):
    return feed.Artifact(url, hashlib.sha256(data).hexdigest(), len(data))


def newer(data, *, package=None, release=NEW):
    package = package or package_for(data)
    return feed.Check(feed.NEWER, "windows", feed.installed("windows"),
                      feed.Release(release.version, release.build, package))


def serve(data):
    calls = []

    def fetch_bytes(url, size, progress):
        calls.append((url, size))
        progress(0.5)
        progress(1.0)
        return data

    fetch_bytes.calls = calls
    return fetch_bytes


def snapshot(root):
    return {str(path.relative_to(root)).replace("\\", "/"): path.read_bytes()
            for path in sorted(root.rglob("*")) if path.is_file()}


@pytest.fixture
def install_root(tmp_path):
    root = tmp_path / "Hearwire"
    for name, data in {**OLD_FILES, **LOCAL_STATE}.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a test tried to open a network connection")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


# Feed parsing ------------------------------------------------------------------------------------

SHA = "a" * 64


def feed_with(**fields):
    entry = {"version": "0.1.0", "build": NEW.build, **fields}
    return json.dumps({"schema": 1, "releases": {"windows": entry,
                                                 "linux": {"version": "0.1.0", "build": 1}}}).encode()


def test_a_release_without_a_package_parses_as_before():
    published = feed.parse_feed(feed_with())
    assert published["windows"] == feed.Release((0, 1, 0), NEW.build)
    assert published["windows"].artifact is None
    result = feed.check("windows", fetch=lambda: feed_with())
    assert result.state == feed.NEWER and result.artifact is None
    assert result.latest.as_dict() == {"version": "0.1.0", "build": NEW.build}


def test_a_release_with_a_package_carries_it_without_changing_identity():
    published = feed.parse_feed(feed_with(url=URL, sha256=SHA, size=1_834_567))
    windows = published["windows"]
    assert windows == feed.Release((0, 1, 0), NEW.build) and hash(windows) == hash(feed.Release((0, 1, 0), NEW.build))
    assert windows.artifact == feed.Artifact(URL, SHA, 1_834_567)
    assert windows.as_dict() == {"version": "0.1.0", "build": NEW.build}  # saved state stays version + build
    assert published["linux"].artifact is None
    result = feed.check("windows", fetch=lambda: feed_with(url=URL, sha256=SHA, size=10))
    assert result.artifact == feed.Artifact(URL, SHA, 10)
    # A current or older release never offers its package.
    current = feed.check("windows", fetch=lambda: json.dumps({"schema": 1, "releases": {"windows": {
        "version": "0.1.0", "build": feed.BUILDS["windows"], "url": URL, "sha256": SHA, "size": 10}}}).encode())
    assert current.state == feed.CURRENT and current.artifact is None


@pytest.mark.parametrize("fields", [
    {"url": URL},
    {"url": URL, "sha256": SHA},
    {"sha256": SHA, "size": 10},
    {"url": URL, "sha256": SHA, "size": 10, "command": "calc.exe"},
])
def test_a_partial_or_extended_package_makes_the_feed_unreadable(fields):
    with pytest.raises(feed.FeedError) as caught:
        feed.parse_feed(feed_with(**fields))
    assert caught.value.state == feed.INVALID


@pytest.mark.parametrize("url", [
    "http://hearwire.com/downloads/hearwire-core-1.0.zip",
    "https://evil.example/downloads/hearwire-core-1.0.zip",
    "https://hearwire.com.evil.example/downloads/hearwire-core-1.0.zip",
    "https://evil.example/https://hearwire.com/downloads/x.zip",
    "https://hearwire.com:8443/downloads/hearwire-core-1.0.zip",
    "https://user:pass@hearwire.com/downloads/hearwire-core-1.0.zip",
    "https://user@hearwire.com/downloads/hearwire-core-1.0.zip",
    "https://HEARWIRE.com/downloads/hearwire-core-1.0.zip",
    "HTTPS://hearwire.com/downloads/hearwire-core-1.0.zip",
    "https://www.hearwire.com/downloads/hearwire-core-1.0.zip",
    "https://hearwire.com/releases/hearwire-core-1.0.zip",
    "https://hearwire.com/downloads/../releases/x.zip",
    "https://hearwire.com/downloads/%2e%2e/x.zip",
    "https://hearwire.com/downloads//x.zip",
    "https://hearwire.com/downloads/.hidden.zip",
    "https://hearwire.com/downloads/hearwire-core-1.0.exe",
    "https://hearwire.com/downloads/hearwire-core-1.0.zip?x=1",
    "https://hearwire.com/downloads/hearwire-core-1.0.zip#frag",
    "https://hearwire.com/downloads/hearwire core.zip",
    "https://hearwire.com/downloads\\x.zip",
    "https://hearwire.com/downloads/x.zip\n",
    "file:///C:/Windows/x.zip",
    "",
    42,
    None,
])
def test_package_addresses_outside_hearwire_downloads_are_refused(url):
    assert feed.package_url_ok(url) is False
    with pytest.raises(feed.FeedError) as caught:
        feed.parse_feed(feed_with(url=url, sha256=SHA, size=10))
    assert caught.value.state == feed.INVALID


@pytest.mark.parametrize("url", [URL, "https://hearwire.com/downloads/core/0.1.0/hearwire-core-16.zip"])
def test_package_addresses_under_hearwire_downloads_are_accepted(url):
    assert feed.package_url_ok(url)


@pytest.mark.parametrize("sha256", ["A" * 64, "a" * 63, "a" * 65, "g" * 64, " " + "a" * 63, 7, None])
def test_a_bad_sha256_makes_the_feed_unreadable(sha256):
    with pytest.raises(feed.FeedError):
        feed.parse_feed(feed_with(url=URL, sha256=sha256, size=10))


@pytest.mark.parametrize("size", [0, -1, True, 1.5, "10", feed.MAX_PACKAGE_BYTES + 1, None])
def test_a_bad_size_makes_the_feed_unreadable(size):
    with pytest.raises(feed.FeedError):
        feed.parse_feed(feed_with(url=URL, sha256=SHA, size=size))
    assert feed.MAX_PACKAGE_BYTES <= 100 * 1024 * 1024


# Download -----------------------------------------------------------------------------------------

class Response(io.BytesIO):
    def __init__(self, body, *, status=200, url=URL, length="auto"):
        super().__init__(body)
        self.status, self.url = status, url
        self.headers = Message()
        if length == "auto":
            self.headers["Content-Length"] = str(len(body))
        elif length is not None:
            self.headers["Content-Length"] = length

    def geturl(self):
        return self.url


class Opener:
    def __init__(self, outcome):
        self.outcome, self.requests = outcome, []

    def open(self, request, timeout=None):
        self.requests.append(request)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def test_download_streams_exact_bytes_with_progress_and_an_anonymous_request():
    body = b"z" * 200_000
    seen = []
    opener = Opener(Response(body))
    assert feed.download_artifact(URL, len(body), on_progress=seen.append, opener=opener) == body
    assert seen[-1] == 1.0 and seen == sorted(seen) and len(seen) > 1
    [request] = opener.requests
    headers = {name.lower(): value for name, value in request.header_items()}
    assert headers == {"user-agent": "Hearwire-update", "accept": "application/zip", "cache-control": "no-cache"}
    assert request.data is None


@pytest.mark.parametrize("response", [
    Response(b"abc", url="https://evil.example/x.zip"),
    Response(b"abc", url="http://hearwire.com/downloads/x.zip"),
    Response(b"abc", status=206),
    Response(b"abc", length="4"),
    Response(b"abc", length="lots"),
])
def test_download_refuses_foreign_or_mismatched_responses(response):
    with pytest.raises(feed.InstallError) as caught:
        feed.download_artifact(URL, 3, opener=Opener(response))
    assert caught.value.stage == "downloading"


def test_download_refuses_redirects_off_hearwire_and_unsafe_addresses():
    from urllib.request import Request

    redirect = feed._SameOrigin()
    for elsewhere in ("https://evil.example/x.zip", "http://hearwire.com/downloads/x.zip",
                      "https://cdn.hearwire.com.evil.example/x.zip"):
        with pytest.raises(feed.FeedError):
            redirect.redirect_request(Request(URL), None, 302, "Found", {}, elsewhere)
    # A redirect refusal raised inside the opener surfaces as an install error.
    with pytest.raises(feed.InstallError):
        feed.download_artifact(URL, 3, opener=Opener(feed.FeedError(feed.REFUSED, "redirected off site")))
    with pytest.raises(feed.InstallError):
        feed.download_artifact("https://evil.example/x.zip", 3, opener=Opener(Response(b"abc")))
    with pytest.raises(feed.InstallError):
        feed.download_artifact(URL, feed.MAX_PACKAGE_BYTES + 1, opener=Opener(Response(b"abc")))


def test_an_oversized_body_without_a_length_is_cut_off_and_fails_verification():
    body = feed.download_artifact(URL, 3, opener=Opener(Response(b"abcdef", length=None)))
    assert body == b"abcd"
    with pytest.raises(feed.InstallError):
        feed.verify_download(body, feed.Artifact(URL, hashlib.sha256(b"abc").hexdigest(), 3))


# Verification and ZIP inspection, before anything is written --------------------------------------

def test_a_size_mismatch_changes_nothing(install_root):
    data = make_zip(new_files())
    before = snapshot(install_root)
    wrong = feed.Artifact(URL, hashlib.sha256(data).hexdigest(), len(data) + 1)
    with pytest.raises(feed.InstallError) as caught:
        feed.download_and_install(newer(data, package=wrong), root=install_root, fetch_bytes=serve(data))
    assert caught.value.stage == "verifying"
    assert snapshot(install_root) == before and not (install_root / feed.UPDATE_DIR).exists()


def test_a_sha256_mismatch_changes_nothing(install_root):
    data = make_zip(new_files())
    before = snapshot(install_root)
    wrong = feed.Artifact(URL, hashlib.sha256(data + b"x").hexdigest(), len(data))
    with pytest.raises(feed.InstallError, match="SHA-256"):
        feed.download_and_install(newer(data, package=wrong), root=install_root, fetch_bytes=serve(data))
    assert snapshot(install_root) == before and not (install_root / feed.UPDATE_DIR).exists()


def symlink_entry(name, target=b"../../../etc/passwd"):
    info = zipfile.ZipInfo(name)
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    return info, target


def raw_entry(name):
    info = zipfile.ZipInfo("placeholder")
    info.filename = info.orig_filename = name
    return info, b"EVIL = True\n"


@pytest.mark.parametrize("extra", [
    [raw_entry("../evil.py")],
    [raw_entry("hearwire/../evil.py")],
    [raw_entry("hearwire/core/../../evil.py")],
    [raw_entry("/etc/evil.py")],
    [raw_entry("C:/Windows/evil.py")],
    [raw_entry("hearwire/core/C:evil.py")],
    [raw_entry("hearwire\\..\\evil.py")],
    [raw_entry("hearwire/core/CON.py")],
    [raw_entry("hearwire/core/evil.py. ")],
    [raw_entry("hearwire/core/./evil.py")],
    [raw_entry("hearwire/core//evil.py")],
    [symlink_entry("hearwire/core/evil.py")],
    [symlink_entry("hearwire/core/linked/")],
    [raw_entry("hearwire/core/SPEAKER.py")],  # duplicate of core/speaker.py on Windows
])
def test_zip_slip_links_devices_and_duplicates_are_refused_before_writing(install_root, extra):
    data = make_zip(new_files(), extra=extra)
    before = snapshot(install_root)
    with pytest.raises(feed.InstallError) as caught:
        feed.download_and_install(newer(data), root=install_root, fetch_bytes=serve(data))
    assert caught.value.stage == "verifying"
    assert snapshot(install_root) == before and not (install_root / feed.UPDATE_DIR).exists()
    assert not (install_root.parent / "evil.py").exists()


def test_a_package_for_another_build_is_refused(install_root):
    data = make_zip(new_files(build=NEW.build + 1))
    with pytest.raises(feed.InstallError, match="not 0.1.0"):
        feed.download_and_install(newer(data), root=install_root, fetch_bytes=serve(data))
    assert not (install_root / feed.UPDATE_DIR).exists()


@pytest.mark.parametrize("files", [
    {"README.md": b"not core"},
    {"core/app_updates.py": b"VERSION = '0.1.0'\n"},
])
def test_something_that_is_not_this_core_package_is_refused(install_root, files):
    data = make_zip(files)
    with pytest.raises(feed.InstallError):
        feed.download_and_install(newer(data), root=install_root, fetch_bytes=serve(data))


def test_broken_python_in_the_package_is_refused_before_any_swap(install_root):
    files = new_files()
    files["core/speaker.py"] = b"def broken(:\n"
    data = make_zip(files)
    before = snapshot(install_root)
    with pytest.raises(feed.InstallError, match="not valid Python"):
        feed.download_and_install(newer(data), root=install_root, fetch_bytes=serve(data))
    after = snapshot(install_root)
    assert {name: value for name, value in after.items() if not name.startswith(feed.UPDATE_DIR)} == before
    assert not list((install_root / feed.UPDATE_DIR).glob("staging-*"))
    assert not (install_root / feed.UPDATE_DIR / "install.lock").exists()


def test_only_a_newer_release_with_a_package_on_a_plain_install_is_installed(install_root):
    data = make_zip(new_files())
    current = feed.Check(feed.CURRENT, "windows", feed.installed("windows"), feed.installed("windows"))
    without = feed.Check(feed.NEWER, "windows", feed.installed("windows"), NEW)
    for result in (current, without):
        with pytest.raises(feed.InstallError, match="no verified update package"):
            feed.download_and_install(result, root=install_root, fetch_bytes=serve(data))
    (install_root / ".git").mkdir()
    fetch = serve(data)
    with pytest.raises(feed.InstallError, match="Git checkout"):
        feed.download_and_install(newer(data), root=install_root, fetch_bytes=fetch)
    assert fetch.calls == []  # refused before downloading anything


# End to end ---------------------------------------------------------------------------------------

def test_download_verify_stage_swap_preserves_local_state(install_root):
    data = make_zip(new_files())
    stages = []
    fetch = serve(data)
    done = feed.download_and_install(newer(data), root=install_root, fetch_bytes=fetch,
                                      on_progress=lambda stage, fraction: stages.append((stage, fraction)))
    assert fetch.calls == [(URL, len(data))]
    order = [stage for stage, _fraction in stages]
    assert order[0] == "downloading" and order.index("verifying") < order.index("installing")
    assert [stage for stage in dict.fromkeys(order)] == ["downloading", "verifying", "installing"]
    assert stages[-1] == ("installing", 1.0)

    after = snapshot(install_root)
    package = new_files()
    for name in ("core/app_updates.py", "core/speaker.py", "core/locales/en.json", "core/agent_adapters/codex.py",
                 "hook/agent_voice.py", "desktop/windows/app.py", "desktop/windows/relaunch_new.py",
                 "hearwire.py", "pyproject.toml"):
        assert after[name] == package[name], name
    # Local state and everything outside the code set is exactly as it was.
    for name, value in LOCAL_STATE.items():
        assert after[name] == value, name
    assert "README.md" not in after and "core/__pycache__/speaker.cpython-312.pyc" not in after

    assert done.release == NEW and done.replaced == 7 and done.created == 2
    backup = done.backup
    assert backup.parent == install_root / feed.UPDATE_DIR and backup.name.startswith("backup-")
    for name in ("core/speaker.py", "hook/agent_voice.py", "pyproject.toml", "hearwire.py"):
        assert (backup / name).read_bytes() == OLD_FILES[name]
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    assert sorted(manifest["created"]) == ["core/agent_adapters/codex.py", "desktop/windows/relaunch_new.py"]
    assert manifest["release"] == NEW.as_dict()
    leftovers = sorted(path.name for path in (install_root / feed.UPDATE_DIR).iterdir())
    assert leftovers == [backup.name]  # no staging folder, no lock


def test_a_package_without_the_top_folder_installs_too(install_root):
    data = make_zip(new_files(), prefix="")
    feed.download_and_install(newer(data), root=install_root, fetch_bytes=serve(data))
    assert (install_root / "core" / "speaker.py").read_bytes() == b"NEW = 'speaker'\n"
    assert (install_root / "config.local.json").read_bytes() == LOCAL_STATE["config.local.json"]


def test_a_failed_swap_rolls_every_file_back(install_root, monkeypatch):
    data = make_zip(new_files())
    before = snapshot(install_root)
    real, calls = feed._swap_file, []

    def flaky(source, target):
        calls.append(target)
        if len(calls) == 6:
            raise PermissionError("file in use")
        real(source, target)

    monkeypatch.setattr(feed, "_swap_file", flaky)
    with pytest.raises(feed.InstallError) as caught:
        feed.download_and_install(newer(data), root=install_root, fetch_bytes=serve(data))
    assert caught.value.rolled_back and caught.value.stage == "installing"
    after = snapshot(install_root)
    assert {name: value for name, value in after.items() if not name.startswith(feed.UPDATE_DIR)} == before
    assert not (install_root / "core" / "agent_adapters").exists()  # folders it created are gone again
    assert not list((install_root / feed.UPDATE_DIR).glob("staging-*"))
    assert not (install_root / feed.UPDATE_DIR / "install.lock").exists()


def test_a_link_in_the_install_is_never_followed(install_root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "agent_voice.py").write_bytes(b"outside")
    import shutil

    shutil.rmtree(install_root / "hook")
    try:
        (install_root / "hook").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this system cannot create symbolic links")
    data = make_zip(new_files())
    before = snapshot(install_root)
    with pytest.raises(feed.InstallError, match="link"):
        feed.download_and_install(newer(data), root=install_root, fetch_bytes=serve(data))
    assert (outside / "agent_voice.py").read_bytes() == b"outside"
    assert (install_root / "core" / "speaker.py").read_bytes() == OLD_FILES["core/speaker.py"]
    after = snapshot(install_root)
    assert {name: value for name, value in after.items() if not name.startswith(feed.UPDATE_DIR)} == before


def test_a_second_install_while_one_runs_is_refused(install_root):
    folder = install_root / feed.UPDATE_DIR
    folder.mkdir()
    (folder / "install.lock").write_text("123")
    data = make_zip(new_files())
    with pytest.raises(feed.InstallError, match="already running"):
        feed.download_and_install(newer(data), root=install_root, fetch_bytes=serve(data))
    assert (install_root / "core" / "speaker.py").read_bytes() == OLD_FILES["core/speaker.py"]


def test_only_the_newest_backups_are_kept(install_root):
    folder = install_root / feed.UPDATE_DIR
    folder.mkdir()
    for stamp in ("20200101-000000-1", "20200102-000000-1", "20200103-000000-1", "20200104-000000-1"):
        (folder / f"backup-{stamp}").mkdir()
    data = make_zip(new_files())
    done = feed.download_and_install(newer(data), root=install_root, fetch_bytes=serve(data))
    kept = sorted(path.name for path in folder.glob("backup-*"))
    assert len(kept) == feed.KEEP_BACKUPS and done.backup.name in kept


# Windows tray controller --------------------------------------------------------------------------

class StandIn:
    smoke = closed = False
    tray = None

    def __init__(self, config, settings=None):
        self.config, self.settings = config, dict(settings or {})
        self.notices, self.settings_opened, self.quits = [], 0, 0

    def submit(self, _pool, fn, ok, fail=None, **_options):
        try:
            value = fn()
        except Exception as exc:
            fail(exc)
        else:
            ok(value)

    def notice(self, text, show=False):
        self.notices.append((text, show))

    def open_settings(self):
        self.settings_opened += 1

    def quit(self):
        self.quits += 1
        self.closed = True


def listing(data=None, *, build=NEW.build, url=URL):
    entry = {"version": "0.1.0", "build": build}
    if data is not None:
        entry.update(url=url, sha256=hashlib.sha256(data).hexdigest(), size=len(data))
    return json.dumps({"schema": 1, "releases": {"windows": entry}}).encode()


def make_controller(tmp_path, root, feed_bytes, package=None, *, relaunch=None, settings=None):
    from desktop.windows.updates import UpdateNotice

    app = StandIn(tmp_path / "tray.json", settings)
    launches = []

    def fake_relaunch(install, config, *, pid):
        launches.append((install, config, pid))

    notice = UpdateNotice(app, fetch=lambda: feed_bytes, clock=lambda: 1_800_000_000.0,
                          fetch_bytes=serve(package) if package is not None else None,
                          relaunch=relaunch or fake_relaunch, root=root)
    seen = []
    real_changed = notice.changed
    notice.changed = lambda: (seen.append((notice.phase(), notice.status())), real_changed())
    return app, notice, launches, seen


def test_controller_moves_from_check_to_update_and_restart(tmp_path, install_root):
    from desktop.windows import updates

    data = make_zip(new_files())
    app, notice, launches, seen = make_controller(tmp_path, install_root, listing(data), data)
    assert notice.phase() == updates.IDLE and notice.offer() is None
    notice.check()
    assert notice.phase() == updates.READY
    label, enabled, action = notice.offer()
    assert (label, enabled, action) == ("Update & Restart", True, notice.install)
    saved = json.loads(app.config.read_text(encoding="utf-8"))
    assert saved["update_artifact"] == {"key": NEW.key, "url": URL, "sha256": hashlib.sha256(data).hexdigest(),
                                        "size": len(data)}
    seen.clear()
    notice.install()
    phases = [phase for phase, _status in seen]
    statuses = [status for _phase, status in seen]
    assert phases[0] == updates.INSTALLING and updates.RESTARTING in phases
    for text in ("Downloading update…", "Verifying…", "Installing…", "Restarting Hearwire…"):
        assert any(status.startswith(text) for status in statuses), text
    assert "Downloading update… 50%" in statuses
    # The button is disabled and shows the progress while it runs.
    assert notice.offer() == ("Restarting Hearwire…", False, None)
    assert launches == [(install_root, app.config, __import__("os").getpid())] and app.quits == 1
    assert (install_root / "core" / "speaker.py").read_bytes() == b"NEW = 'speaker'\n"
    assert (install_root / "config.local.json").read_bytes() == LOCAL_STATE["config.local.json"]
    assert not [text for text, _show in app.notices]


def test_without_a_package_the_offer_is_the_download_page(tmp_path, install_root, monkeypatch):
    from desktop.windows import updates

    pages = []
    monkeypatch.setattr(updates, "open_page", pages.append)
    app, notice, launches, _seen = make_controller(tmp_path, install_root, listing())
    notice.check()
    assert notice.phase() == updates.DOWNLOAD
    assert notice.offer() == ("Open download page", True, notice.open_download)
    notice.install()  # falls back to the page
    assert pages == ["https://hearwire.com/#apps"] and not launches and app.quits == 0


def test_a_failed_install_keeps_this_version_and_falls_back_to_the_page(tmp_path, install_root):
    from desktop.windows import updates

    data = make_zip(new_files())
    tampered = data[:-1] + bytes([data[-1] ^ 1])
    app, notice, launches, _seen = make_controller(tmp_path, install_root, listing(data), tampered)
    notice.check()
    before = snapshot(install_root)
    notice.install()
    assert notice.phase() == updates.FAILED and not notice.installing and notice.stage is None
    assert notice.offer()[:2] == ("Open download page", True)
    assert "couldn’t be installed" in notice.status() and "current version was kept" in notice.status()
    assert snapshot(install_root) == before and not launches and app.quits == 0
    assert app.notices and "current version was kept" in app.notices[-1][0]
    # A fresh check clears the failure and offers the install again.
    notice.check()
    assert notice.phase() == updates.READY


def test_a_relaunch_failure_leaves_the_install_and_asks_for_a_manual_restart(tmp_path, install_root):
    from desktop.windows import updates

    def broken(*_args, **_kwargs):
        raise OSError("no pythonw")

    data = make_zip(new_files())
    app, notice, _launches, _seen = make_controller(tmp_path, install_root, listing(data), data, relaunch=broken)
    notice.check()
    notice.install()
    assert app.quits == 0 and not notice.installing and notice.phase() == updates.FAILED
    assert "Quit and reopen" in app.notices[-1][0] and app.notices[-1][1] is True


@pytest.mark.parametrize("artifact", [
    {"key": "0.1.0+99", "url": URL, "sha256": SHA, "size": 10},
    {"key": NEW.key, "url": "https://evil.example/x.zip", "sha256": SHA, "size": 10},
    {"key": NEW.key, "url": URL, "sha256": SHA},
    {"key": NEW.key, "url": URL, "sha256": SHA, "size": 10, "command": "calc"},
    "https://hearwire.com/downloads/x.zip",
])
def test_tampered_saved_package_falls_back_to_the_page(tmp_path, install_root, artifact):
    from desktop.windows import updates

    _app, notice, _launches, _seen = make_controller(tmp_path, install_root, listing(), settings={
        "update_latest": NEW.as_dict(), "update_state": feed.NEWER, "update_checked_at": 1_800_000_000.0,
        "update_ok_at": 1_800_000_000.0, "update_artifact": artifact})
    assert notice.artifact() is None and notice.phase() == updates.DOWNLOAD


def test_a_git_checkout_is_offered_the_page_not_an_in_place_install(tmp_path, install_root):
    from desktop.windows import updates

    (install_root / ".git").mkdir()
    data = make_zip(new_files())
    _app, notice, launches, _seen = make_controller(tmp_path, install_root, listing(data), data)
    notice.check()
    assert notice.phase() == updates.DOWNLOAD and not launches


def test_check_now_waits_while_an_install_runs(tmp_path, install_root):
    data = make_zip(new_files())
    _app, notice, _launches, _seen = make_controller(tmp_path, install_root, listing(data), data)
    notice.check()
    calls = []
    notice.fetch = lambda: calls.append(1) or listing(data)
    notice.installing = True
    notice.check()
    notice.install()  # a second press does nothing either
    assert calls == [] and not notice.checking


def test_a_smoke_tray_never_downloads(tmp_path, install_root):
    from desktop.windows.updates import UpdateNotice

    app = StandIn(tmp_path / "tray.json")
    app.smoke = True
    data = make_zip(new_files())
    notice = UpdateNotice(app, fetch=lambda: listing(data), root=install_root,
                          relaunch=lambda *a, **k: pytest.fail("relaunched"))
    notice.check()
    notice.install()
    assert "network" in notice.install_error
    assert (install_root / "core" / "speaker.py").read_bytes() == OLD_FILES["core/speaker.py"]


def test_the_relaunch_helper_is_detached_and_self_contained(tmp_path):
    from desktop.windows import updates

    calls = []

    def popen(argv, **options):
        calls.append((argv, options))
        if len(calls) == 1:
            raise OSError("breakaway not allowed")
        return "process"

    root, config = tmp_path / "Hearwire", tmp_path / "tray.json"
    assert updates.relaunch_tray(root, config, pid=4242, popen=popen, speaker=True) == "process"
    (first, first_options), (argv, options) = calls
    assert first_options["creationflags"] & 0x01000000 and not options["creationflags"] & 0x01000000
    assert options["creationflags"] & 0x8 and options["creationflags"] & 0x200
    assert argv[1:3] == ["-I", "-c"] and argv[3] == updates.RELAUNCH_HELPER
    compile(argv[3], "relaunch-helper", "exec")
    plan = json.loads(argv[4])
    assert plan["pid"] == 4242 and plan["speaker"] is True and plan["task"] == "Hearwire speaker"
    assert plan["tray"][1:] == [str(root / "desktop" / "windows" / "launch.py"), "--config", str(config)]
    assert "--restarted" not in plan["tray"] and "--sign-in" not in plan["tray"]
    # The helper imports nothing from the checkout it just replaced.
    assert "import ctypes, json, os, subprocess, sys, time" in updates.RELAUNCH_HELPER
    assert "desktop" not in updates.RELAUNCH_HELPER and "app_updates" not in updates.RELAUNCH_HELPER


def test_the_speaker_is_restarted_only_when_this_install_runs_it(tmp_path, monkeypatch):
    from desktop.windows import updates

    home, root = tmp_path / "home", tmp_path / "Hearwire"
    root.mkdir()
    monkeypatch.setattr(updates.Path, "home", classmethod(lambda cls: home))
    assert updates.speaker_managed(root) is False  # no marker
    (home / ".hearwire").mkdir(parents=True)
    (home / ".hearwire" / "windows-speaker").write_text(str(tmp_path / "elsewhere"), encoding="utf-8")
    (root / "speaker.pid").write_text("1")
    assert updates.speaker_managed(root) is False  # another install's speaker
    (home / ".hearwire" / "windows-speaker").write_text(str(root), encoding="utf-8")
    assert updates.speaker_managed(root) is True
    (root / "speaker.pid").unlink()
    assert updates.speaker_managed(root) is False  # not running
