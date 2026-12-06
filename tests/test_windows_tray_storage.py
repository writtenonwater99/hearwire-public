"""Tray profile reads, earlier unbound pairings and the release installer's own paths.

Defensive fixtures only: synthetic tokens, temporary profiles, a throwaway venv and test
registry keys. Nothing reads the owner's profile, Start menu or Run key.
"""
import base64
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from unittest.mock import Mock
import uuid

import pytest

import hub_store
from desktop.windows import app, backend

CODE = "q" * 43
OTHER = "r" * 43
ROOT = Path(__file__).resolve().parents[1]
RELEASE = ROOT / "desktop" / "windows" / "release"
windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI, DACLs and junctions")


@pytest.fixture
def plain_dpapi(monkeypatch):
    # Logic tests: the envelope format, not the Windows key, is under test.
    monkeypatch.setattr(backend, "_dpapi", lambda data, _encrypt: data)


def write_legacy(config, token=CODE):
    """The envelope an older tray wrote: the bare token, bound to no address."""
    path = backend._token_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    hub_store.write(path, base64.b64encode(backend._dpapi(token.encode(), True)).decode("ascii"), private=True)
    return path


def unprotected(path):
    return backend._dpapi(base64.b64decode(path.read_bytes()), False).decode()


def grant_others(path, rights="M"):
    subprocess.run(["icacls.exe", str(path), "/grant", f"*S-1-5-11:{rights}"],
                   capture_output=True, check=True, timeout=30)


def junction(link, target):
    subprocess.run(["cmd", "/d", "/c", "mklink", "/j", str(link), str(target)], check=True, capture_output=True)


def mentions_token(exc, token=CODE):
    return any(token in str(part) for part in (exc, repr(exc), exc.args, vars(exc)))


# Earlier unbound pairings ------------------------------------------------------------------

def test_an_earlier_unbound_token_is_withheld_until_reviewed(tmp_path, plain_dpapi):
    config = tmp_path / "tray.json"
    backend.save_settings(config, {"mode": "remote", "url": "https://hub.example", "device": "pc-1"})
    envelope = write_legacy(config)
    before = envelope.read_bytes()
    with pytest.raises(backend.LegacyPairing) as err:
        backend.load_token(config)
    assert err.value.url == "https://hub.example"
    assert not mentions_token(err.value)
    assert envelope.read_bytes() == before   # nothing migrated or lost before review


def test_review_binds_the_earlier_token_without_pairing_again(tmp_path, plain_dpapi):
    config = tmp_path / "tray.json"
    saved = {"mode": "remote", "url": "https://hub.example", "device": "pc-1", "tray_pinned": True}
    backend.save_settings(config, saved)
    envelope = write_legacy(config)
    assert backend.confirm_legacy_pairing(config, "https://hub.example") == CODE
    assert unprotected(envelope).startswith(backend.TOKEN_V2)
    assert json.loads(unprotected(envelope).removeprefix(backend.TOKEN_V2)) == {
        "url": "https://hub.example", "token": CODE}
    assert backend.load_settings(config) == saved
    assert backend.load_token(config) == CODE
    assert backend.confirm_legacy_pairing(config, "https://hub.example") == CODE   # repeat is harmless


def test_review_moves_an_old_hub_url_preference_to_the_bound_address(tmp_path, plain_dpapi):
    config = tmp_path / "tray.json"
    backend.save_settings(config, {"mode": "remote", "hub_url": "https://hub.example"})
    write_legacy(config)
    with pytest.raises(backend.LegacyPairing) as err:
        backend.load_token(config)
    assert err.value.url == "https://hub.example"
    backend.confirm_legacy_pairing(config, err.value.url)
    assert backend.load_settings(config) == {"mode": "remote", "url": "https://hub.example"}
    assert backend.load_token(config) == CODE


def test_an_address_edited_after_review_never_receives_the_token(tmp_path, plain_dpapi):
    config = tmp_path / "tray.json"
    backend.save_settings(config, {"mode": "remote", "url": "https://hub.example"})
    envelope = write_legacy(config)
    before = envelope.read_bytes()
    backend.save_settings(config, {"mode": "remote", "url": "https://edited.example"})
    with pytest.raises(backend.BackendError, match="changed during review") as err:
        backend.confirm_legacy_pairing(config, "https://hub.example")
    assert not mentions_token(err.value)
    assert envelope.read_bytes() == before
    with pytest.raises(backend.LegacyPairing):
        backend.load_token(config)


@pytest.mark.parametrize("url", ["http://hub.example", "https://hub.example/path", "file:///settings"])
def test_review_refuses_an_address_the_transport_would_refuse(tmp_path, plain_dpapi, url):
    config = tmp_path / "tray.json"
    backend.save_settings(config, {"mode": "remote", "url": url})
    envelope = write_legacy(config)
    before = envelope.read_bytes()
    with pytest.raises(backend.BackendError) as err:
        backend.confirm_legacy_pairing(config, url)
    assert not mentions_token(err.value)
    assert envelope.read_bytes() == before


def test_a_failed_review_write_keeps_the_earlier_pairing(tmp_path, plain_dpapi, monkeypatch):
    config = tmp_path / "tray.json"
    backend.save_settings(config, {"mode": "remote", "hub_url": "https://hub.example"})
    envelope = write_legacy(config)
    before = envelope.read_bytes()
    monkeypatch.setattr(backend, "save_settings", Mock(side_effect=OSError("blocked")))
    with pytest.raises(OSError, match="blocked"):
        backend.confirm_legacy_pairing(config, "https://hub.example")
    assert envelope.read_bytes() == before
    with pytest.raises(backend.LegacyPairing):
        backend.load_token(config)


def test_an_earlier_pairing_without_any_address_asks_to_pair_again(tmp_path, plain_dpapi):
    config = tmp_path / "tray.json"
    write_legacy(config)
    with pytest.raises(backend.LegacyPairing) as err:
        backend.load_token(config)
    assert err.value.url is None
    with pytest.raises(backend.BackendError):
        backend.confirm_legacy_pairing(config, None)


def test_a_token_is_never_saved_without_its_hub_address(tmp_path, plain_dpapi):
    config = tmp_path / "tray.json"
    with pytest.raises(backend.BackendError, match="hub address"):
        backend.save_token(config, CODE)
    assert not backend._token_path(config).exists()


@windows
def test_real_dpapi_legacy_review_round_trip(tmp_path):
    config = tmp_path / "tray.json"
    backend.save_settings(config, {"mode": "remote", "url": "https://hub.example"})
    write_legacy(config)
    with pytest.raises(backend.LegacyPairing):
        backend.load_token(config)
    backend.confirm_legacy_pairing(config, "https://hub.example")
    assert backend.load_token(config) == CODE


# Startup and the review dialog -------------------------------------------------------------

@windows
def test_startup_with_an_earlier_pairing_connects_nowhere(monkeypatch, tmp_path, plain_dpapi):
    from types import SimpleNamespace

    config = tmp_path / "tray.json"
    backend.save_settings(config, {"mode": "remote", "url": "https://hub.example", "device": "pc-1"})
    write_legacy(config)
    monkeypatch.setenv("HEARWIRE_DISCOVERY_HOME", str(tmp_path))
    monkeypatch.setattr(app, "one_instance", lambda _profile: lambda: None)
    monkeypatch.setattr(app, "register_restart", Mock(return_value=True))
    monkeypatch.setattr(app, "atexit", SimpleNamespace(register=lambda _callback: None))
    monkeypatch.setattr(app, "MessageLoop", Mock)
    monkeypatch.setattr(app, "configure_numeric_threads", lambda: None)
    create_backend = Mock()
    monkeypatch.setattr(app, "make_backend", create_backend)
    created = {}

    def capture(*args, **kwargs):
        created["args"] = args
        created["app"] = Mock()
        return created["app"]

    monkeypatch.setattr(app, "App", capture)
    assert app.main(["--config", str(config)]) == 0
    create_backend.assert_not_called()
    _root, _config, settings, connection, device, status = created["args"]
    assert connection is None and device == "pc-1"
    assert "Review" in status and CODE not in status
    assert created["app"].legacy_review == "https://hub.example"


@windows
def test_startup_reports_an_unsafe_profile_with_its_repair(monkeypatch, tmp_path):
    from types import SimpleNamespace

    config = tmp_path / "tray.json"
    backend.save_settings(config, {"mode": "remote", "url": "https://hub.example"})
    grant_others(config)
    monkeypatch.setenv("HEARWIRE_DISCOVERY_HOME", str(tmp_path))
    monkeypatch.setattr(app, "one_instance", lambda _profile: lambda: None)
    monkeypatch.setattr(app, "register_restart", Mock(return_value=True))
    monkeypatch.setattr(app, "atexit", SimpleNamespace(register=lambda _callback: None))
    monkeypatch.setattr(app, "MessageLoop", Mock)
    monkeypatch.setattr(app, "configure_numeric_threads", lambda: None)
    created = {}
    monkeypatch.setattr(app, "App", lambda *args, **kwargs: created.setdefault("args", args) and Mock())
    assert app.main(["--config", str(config)]) == 0
    assert created["args"][3] is None
    assert "hearwire doctor" in created["args"][5]


def review_client(monkeypatch, tmp_path, legacy_url):
    from types import SimpleNamespace
    from hook import routing

    paste, address = Mock(), Mock()
    monkeypatch.setitem(sys.modules, "tkinter", SimpleNamespace(
        ttk=SimpleNamespace(Entry=Mock(side_effect=[paste, address]))))
    monkeypatch.setattr(routing, "settings", {})
    monkeypatch.setattr(routing, "host", "")
    form = Mock()
    form.px.side_effect = lambda value: value
    form.actions.side_effect = lambda *items, **_kw: {label: Mock() for label, _ in items}
    client = app.App.__new__(app.App)
    client.windows = {}
    client.backend, client.smoke = None, True
    client.settings = {"mode": "remote", "url": legacy_url} if legacy_url else {}
    client.legacy_review = legacy_url
    client.device, client.local_root, client.config = "fixture", tmp_path, tmp_path / "tray.json"
    client.dialog, client.ask, client.submit, client.control = Mock(return_value=form), Mock(), Mock(), Mock()
    client.activate, client.dismiss, client.show_home = Mock(), Mock(), Mock()
    return client, form


def test_keeping_an_earlier_pairing_needs_every_address_confirmation(monkeypatch, tmp_path):
    client, form = review_client(monkeypatch, tmp_path, "https://public.example")
    bind = Mock(return_value=CODE)
    monkeypatch.setattr(app, "confirm_legacy_pairing", bind)
    monkeypatch.setattr(app, "load_settings", lambda _config: {"mode": "remote", "url": "https://public.example"})
    create_backend = Mock()
    monkeypatch.setattr(app, "make_backend", create_backend)
    client.open_pairing()
    labels = [label for label, _ in form.actions.call_args.args]
    assert labels == ["Cancel", "Keep earlier pairing…", "Review hub address…"]
    assert form.actions.call_args.kwargs["primary"] == "Keep earlier pairing…"
    keep = dict(form.actions.call_args.args)["Keep earlier pairing…"]

    keep()
    assert client.ask.call_args.args[1] == "Review hub address"
    assert "https://public.example" in client.ask.call_args.args[2]
    client.ask.call_args.kwargs["yes"]()
    assert client.ask.call_args.args[1] == "Confirm public or unverified host"
    client.ask.call_args.kwargs["no"]()
    bind.assert_not_called()
    create_backend.assert_not_called()

    keep()
    client.ask.call_args.kwargs["yes"]()
    client.ask.call_args.kwargs["yes"]()
    bind.assert_called_once_with(client.config, "https://public.example")
    assert create_backend.call_args.args[1] == CODE
    client.activate.assert_called_once()
    assert client.legacy_review is None


def test_without_an_earlier_pairing_the_dialog_is_unchanged(monkeypatch, tmp_path):
    client, form = review_client(monkeypatch, tmp_path, None)
    client.open_pairing()
    assert [label for label, _ in form.actions.call_args.args] == ["Cancel", "Review hub address…"]
    assert form.actions.call_args.kwargs["primary"] == "Review hub address…"


# Profile file inspection -------------------------------------------------------------------

def test_private_read_is_bounded_and_reports_absence(tmp_path):
    path = tmp_path / "private.json"
    assert hub_store.read_private(path, 8) is None
    hub_store.write(path, "x" * 9, private=True)
    with pytest.raises(ValueError, match="exceeds size limit"):
        hub_store.read_private(path, 8)
    assert hub_store.read_private(path, 9) == b"x" * 9


@windows
def test_profile_files_inheriting_ordinary_permissions_still_load(tmp_path, plain_dpapi):
    # install.ps1 hardens %LOCALAPPDATA%\Hearwire; files an earlier tray wrote there inherit its
    # private DACL instead of carrying a protected one.
    import windows_acl

    folder = tmp_path / "Hearwire"
    folder.mkdir()
    windows_acl.harden_path(folder)
    config = folder / "tray.json"
    config.write_text(json.dumps({"mode": "remote", "url": "https://hub.example"}), encoding="utf-8")
    clear = backend.TOKEN_V2 + json.dumps({"url": "https://hub.example", "token": CODE})
    backend._token_path(config).write_text(base64.b64encode(clear.encode()).decode("ascii"), encoding="ascii")
    assert backend.load_settings(config)["url"] == "https://hub.example"
    assert backend.load_token(config) == CODE


@windows
def test_a_profile_folder_other_accounts_can_write_needs_its_repair(tmp_path, plain_dpapi):
    import windows_acl

    folder = tmp_path / "Hearwire"
    folder.mkdir()
    windows_acl.harden_path(folder)
    grant_others(folder, "(OI)(CI)M")
    config = folder / "tray.json"
    config.write_text(json.dumps({"mode": "remote", "url": "https://hub.example"}), encoding="utf-8")
    with pytest.raises(backend.UnsafeProfile, match="hearwire doctor"):
        backend.load_settings(config)
    windows_acl.harden_path(folder)   # the repair doctor offers (windows.acl.tray)
    assert backend.load_settings(config)["url"] == "https://hub.example"


@windows
def test_saved_preferences_get_a_private_dacl(tmp_path):
    import windows_acl

    config = tmp_path / "tray.json"
    backend.save_settings(config, {"mode": "local"})
    assert windows_acl.check_path(config)


@windows
@pytest.mark.parametrize("target", ["settings", "envelope"])
def test_profile_files_other_accounts_can_change_are_not_read(tmp_path, target):
    config = tmp_path / "tray.json"
    backend.save_pairing(config, {"mode": "remote", "url": "https://hub.example"}, CODE)
    grant_others(config if target == "settings" else backend._token_path(config))
    with pytest.raises(backend.UnsafeProfile, match="hearwire doctor") as err:
        backend.load_token(config)
    assert not mentions_token(err.value)
    if target == "settings":
        with pytest.raises(backend.UnsafeProfile):
            backend.load_settings(config)


@windows
def test_a_linked_profile_folder_is_not_read(tmp_path):
    real = tmp_path / "elsewhere"
    backend.save_pairing(real / "tray.json", {"mode": "remote", "url": "https://hub.example"}, CODE)
    linked = tmp_path / "Hearwire"
    junction(linked, real)
    with pytest.raises(backend.UnsafeProfile):
        backend.load_settings(linked / "tray.json")
    with pytest.raises(backend.UnsafeProfile):
        backend.load_token(linked / "tray.json")


@windows
def test_pairing_again_replaces_an_unsafe_envelope_and_never_restores_it(tmp_path, monkeypatch):
    import windows_acl

    config = tmp_path / "tray.json"
    backend.save_pairing(config, {"mode": "remote", "url": "https://old.example"}, CODE)
    envelope = backend._token_path(config)
    grant_others(envelope)
    backend.save_pairing(config, {"mode": "remote", "url": "https://new.example"}, OTHER)
    assert backend.load_token(config) == OTHER
    assert windows_acl.check_path(envelope)

    grant_others(envelope)
    monkeypatch.setattr(backend, "save_settings", Mock(side_effect=OSError("blocked")))
    with pytest.raises(OSError):
        backend.save_pairing(config, {"mode": "remote", "url": "https://third.example"}, CODE)
    assert not envelope.exists()


# Release installer and uninstaller ---------------------------------------------------------

def assert_function(text):
    match = re.search(r"^function Assert-HearwireInstallPath.*?^}", text, re.M | re.S)
    assert match, "Assert-HearwireInstallPath is missing"
    return match.group(0).replace("\r\n", "\n")


def test_release_scripts_carry_the_shared_path_check_verbatim():
    shared = assert_function((ROOT / "core" / "install-paths.ps1").read_text(encoding="utf-8-sig"))
    for name in ("Install.ps1", "Uninstall.ps1"):
        assert assert_function((RELEASE / name).read_text(encoding="utf-8-sig")) == shared, name


tk_available = (sys.modules.get("tkinter", True) is not None and sys.modules.get("_tkinter", True) is not None
                and importlib.util.find_spec("tkinter") is not None)
installer = pytest.mark.skipif(sys.platform != "win32" or not tk_available,
                               reason="Windows PowerShell installer with a Tk-capable Python")


@pytest.fixture
def release_env(tmp_path):
    import windows_acl

    checkout = tmp_path / "checkout"
    (checkout / "desktop" / "windows").mkdir(parents=True)
    for name in ("launch.py", "loop.py"):
        (checkout / "desktop" / "windows" / name).write_text("# fixture\n", encoding="utf-8")
    (checkout / "core").mkdir()
    for name in ("windows_acl.py", "core/windows_acl.py"):   # the root entry point runs core/windows_acl.py
        (checkout / name).write_bytes((ROOT / name).read_bytes())
    subprocess.run([sys.executable, "-I", "-m", "venv", "--without-pip", str(checkout / ".venv")],
                   check=True, capture_output=True, timeout=120)
    windows_acl.harden_path(checkout)
    package = tmp_path / "package"
    package.mkdir()
    for name in ("Install.ps1", "Uninstall.ps1"):
        (package / name).write_bytes((RELEASE / name).read_bytes())
    (package / "Hearwire.ico").write_bytes(b"\0\0\1\0")
    (package / "VERSION.txt").write_text("Hearwire Tray fixture\n", encoding="utf-8")
    home = tmp_path / "home"
    local, roaming = home / "AppData" / "Local", home / "AppData" / "Roaming"
    local.mkdir(parents=True)
    roaming.mkdir(parents=True)
    env = dict(os.environ, LOCALAPPDATA=str(local), APPDATA=str(roaming))
    run_key = rf"HKCU:\Software\HearwireTrayTest-{uuid.uuid4().hex}"

    def run(script, *args):
        return subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                               "-File", str(script), *args], env=env, capture_output=True, text=True, timeout=180)

    install = local / "Programs" / "Hearwire Tray"
    return dict(checkout=checkout, package=package, local=local, roaming=roaming, run=run, run_key=run_key,
                install=install, profile=local / "Hearwire",
                link=roaming / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Hearwire Tray.lnk")


@installer
def test_release_install_and_uninstall_keep_their_own_paths_private(release_env):
    import windows_acl

    env = release_env
    result = env["run"](env["package"] / "Install.ps1", "-HearwireRoot", str(env["checkout"]))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Open Hearwire Tray from Start." in result.stdout
    for name in ("Hearwire.ico", "VERSION.txt", "Uninstall.ps1", "startup-command.txt"):
        assert (env["install"] / name).is_file()
    assert env["link"].is_file()
    record = (env["install"] / "startup-command.txt").read_text(encoding="utf-8-sig")
    assert str(env["profile"] / "tray.json") in record and record.rstrip().endswith("--sign-in")
    # Protected private DACLs, not merely inherited ones.
    assert windows_acl.check_path(env["install"]) and windows_acl.check_path(env["profile"])
    assert windows_acl.check_path(env["install"] / "startup-command.txt", inherited_ok=True)

    # Reinstalling over an existing installation still works.
    result = env["run"](env["package"] / "Install.ps1", "-HearwireRoot", str(env["checkout"]))
    assert result.returncode == 0, result.stdout + result.stderr

    (env["profile"] / "tray.json").write_text("{}", encoding="utf-8")
    (env["profile"] / "tray.json.dpapi").write_text("AAAA", encoding="ascii")
    result = env["run"](env["install"] / "Uninstall.ps1", "-ForgetConnection", "-RunKeyPath", env["run_key"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert not env["install"].exists() and not env["link"].exists()
    assert not (env["profile"] / "tray.json").exists() and not (env["profile"] / "tray.json.dpapi").exists()


@installer
def test_release_install_refuses_a_linked_checkout(release_env, tmp_path):
    env = release_env
    linked = tmp_path / "linked-checkout"
    junction(linked, env["checkout"])
    result = env["run"](env["package"] / "Install.ps1", "-HearwireRoot", str(linked))
    assert result.returncode != 0
    assert "not a link" in result.stderr
    assert not env["install"].exists() and not env["link"].exists()


@installer
def test_release_install_refuses_a_checkout_other_accounts_can_change(release_env):
    env = release_env
    grant_others(env["checkout"] / "desktop" / "windows" / "launch.py")
    result = env["run"](env["package"] / "Install.ps1", "-HearwireRoot", str(env["checkout"]))
    assert result.returncode != 0
    assert "Other accounts can change this Hearwire checkout" in result.stderr
    assert not env["install"].exists() and not env["link"].exists()


@installer
@pytest.mark.parametrize("linked", ["install", "profile"])
def test_release_install_never_writes_through_a_linked_folder(release_env, tmp_path, linked):
    env = release_env
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    env[linked].parent.mkdir(parents=True, exist_ok=True)
    junction(env[linked], decoy)
    result = env["run"](env["package"] / "Install.ps1", "-HearwireRoot", str(env["checkout"]))
    assert result.returncode != 0
    assert "linked or unexpected Hearwire path" in result.stderr
    assert not list(decoy.iterdir())
    assert not env["link"].exists()


@installer
def test_release_install_refuses_a_shortcut_path_that_is_not_a_file(release_env):
    env = release_env
    env["link"].mkdir(parents=True)
    result = env["run"](env["package"] / "Install.ps1", "-HearwireRoot", str(env["checkout"]))
    assert result.returncode != 0
    assert "linked or unexpected Hearwire path" in result.stderr


@installer
@pytest.mark.parametrize("linked", ["install", "profile"])
def test_release_uninstall_never_deletes_through_a_linked_folder(release_env, tmp_path, linked):
    env = release_env
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    for name in ("VERSION.txt", "Uninstall.ps1", "tray.json", "tray.json.dpapi"):
        (decoy / name).write_text("keep\n", encoding="utf-8")
    env[linked].parent.mkdir(parents=True, exist_ok=True)
    junction(env[linked], decoy)
    result = env["run"](env["package"] / "Uninstall.ps1", "-ForgetConnection", "-RunKeyPath", env["run_key"])
    assert result.returncode != 0
    assert "linked or unexpected Hearwire path" in result.stderr
    assert sorted(p.name for p in decoy.iterdir()) == ["Uninstall.ps1", "VERSION.txt", "tray.json", "tray.json.dpapi"]
