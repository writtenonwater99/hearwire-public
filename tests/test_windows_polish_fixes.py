"""Audit fixes for the Windows panel polish: image lifetimes, OS names, the EQ curve, layout saves."""
from types import SimpleNamespace

import pytest


# ---------------------------------------------------------------- surfaces: live refs vs lookup cache

def test_canvas_surface_cache_clear_keeps_drawn_images_alive(monkeypatch):
    from desktop.windows import surfaces

    class Canvas:
        def __init__(self):
            self.next = 0

        def create_image(self, *args, **kwargs):
            self.next += 1
            return self.next

        def find_withtag(self, item):
            return (item,)

    class Img:
        pass

    monkeypatch.setattr(surfaces, "surface", lambda *a, **k: object())
    monkeypatch.setattr(surfaces, "photo", lambda master, image: Img())
    canvas, palette = Canvas(), {"bg": "#101010"}
    items = [surfaces.canvas_surface(canvas, 0, 0, 10 + n, 10, 4, "#abcdef", palette) for n in range(60)]
    assert len(canvas._surface_photos) <= 49            # the lookup cache was cleared mid-pass
    assert set(canvas._surface_live) == set(items)      # every drawn image is still referenced
    assert len(set(map(id, canvas._surface_live.values()))) == 60


def test_surface_lru_caches_are_capped():
    from desktop.windows import surfaces

    assert surfaces.rounded_rgba.cache_info().maxsize == 64
    assert surfaces.surface.cache_info().maxsize == 64


# ---------------------------------------------------------------- glass ink signature

def test_glass_ink_keeps_signature_images_alive():
    import inspect

    from desktop.windows import glass_ink

    assert "_sig_images" in inspect.getsource(glass_ink.GlassInk.__init__)
    source = inspect.getsource(glass_ink.GlassInk.flush)
    # The images whose id()s sit in the signature are stored right beside it.
    assert source.index("self._sig_images = [") > source.index("self.signature = signature")


# ---------------------------------------------------------------- brand icons + skin

@pytest.mark.parametrize("name,expected", [
    ("Windows Server 2022", "windows"), ("WIN-SERVER", "windows"), ("Ubuntu Server", "linux"),
    ("build server", "linux"), ("Mac Server", "mac"), ("", ""),
])
def test_resolve_os_prefers_explicit_names_over_server(name, expected):
    from desktop.windows.brand_icons import resolve_os

    assert resolve_os(name=name) == expected


def test_private_repo_names_are_not_in_comments():
    from pathlib import Path

    import desktop.windows.brand_icons as brand_icons
    import desktop.windows.skin as skin

    for module in (brand_icons, skin):
        text = Path(module.__file__).read_text(encoding="utf-8")
        assert "hearwire-mac" not in text and "hearwire-site" not in text


@pytest.mark.parametrize("cutoff", [0.0, 0.07, 0.5, 0.9, 0.96, 0.97, 1.0])
def test_lowpass_curve_stays_inside_the_plot(cutoff):
    from desktop.windows.skin import lowpass_curve

    points = lowpass_curve(.5, cutoff, 240, 72)
    assert all(0 <= px <= 240 for px, _ in points), points


# ---------------------------------------------------------------- app: layout and skin handling

def _layout_host(show=True, compact=False, save=None):
    from desktop.windows.app import App

    events = []

    class Tray:
        popup, rendered = object(), "home"

        def set_compact(self, value):
            events.append(("compact", value))
            self.compact = value

        def refresh_top(self):
            events.append(("refresh",))

        def fit_panel(self):
            events.append(("fit",))

    tray = Tray()
    tray.compact = compact
    host = SimpleNamespace(root=SimpleNamespace(show_portrait=show), tray=tray, talk_press=None)
    host.panel_layout = lambda: App.panel_layout(host)

    def save_preferences(**changes):
        events.append(("save", changes))
        return save

    host.save_panel_preferences = save_preferences
    return App, host, events


def test_pill_layout_from_text_keeps_portrait_off_and_saves_tray_compact():
    App, host, events = _layout_host(show=False)
    assert App.set_panel_layout(host, "pill") is True
    assert events[0] == ("save", {"show_portrait": False, "tray_compact": True, "panel_layout": "pill"})
    assert host.root.show_portrait is False


def test_layout_saves_tray_compact_with_panel_layout():
    App, host, events = _layout_host()
    App.set_panel_layout(host, "text")
    assert events[0] == ("save", {"show_portrait": False, "tray_compact": False, "panel_layout": "text"})


def test_failed_layout_save_leaves_live_layout_alone():
    App, host, events = _layout_host(save=False)
    assert App.set_panel_layout(host, "text") is False
    assert host.root.show_portrait is True and host.tray.compact is False
    assert [event[0] for event in events] == ["save"]


def test_save_panel_preferences_reports_failure_and_keeps_smoke_mode():
    from desktop.windows import app as app_module

    host = SimpleNamespace(smoke=True, settings={}, config="c", failure=lambda exc: failures.append(exc))
    failures = []
    assert app_module.App.save_panel_preferences(host, panel_layout="pill") is True
    assert host.settings == {}
    host.smoke = False

    def boom(config, preferences):
        raise OSError("disk")

    original = app_module.save_settings
    app_module.save_settings = boom
    try:
        assert app_module.App.save_panel_preferences(host, panel_layout="pill") is False
    finally:
        app_module.save_settings = original
    assert host.settings == {} and len(failures) == 1


def test_settings_save_and_reselect_source_contracts():
    import inspect

    from desktop.windows.app import App

    source = inspect.getsource(App)
    assert 'preferences["tray_compact"] = values["panel_layout"] == "pill"' in source
    assert "if not reselected:" in source


# ---------------------------------------------------------------- theme: selected glass pill ink

@pytest.mark.parametrize("skin_key,expect_fg", [("dark", True), ("light", True), ("clear", True), ("system", False)])
def test_selected_output_action_ink(tk_root, skin_key, expect_fg):
    from desktop.windows.theme import DARK, Theme

    theme = Theme(tk_root, read=lambda: ("dark", DARK), skin=skin_key)
    mapped = dict((state, value) for state, value in
                  [(m[0], m[-1]) for m in theme.style.map("OutputAction.TCheckbutton", "foreground")])
    selected = str(mapped["selected"])
    palette = theme.colors
    assert selected == str(palette["fg" if expect_fg else "recording_ink"])


# ---------------------------------------------------------------- sound mix settings

def test_eq_graph_muffle_uses_filter_live_and_seeds_accessible_value():
    import inspect

    from desktop.windows import sound_mix_settings

    source = inspect.getsource(sound_mix_settings.SoundMix.__init__)
    assert 'self.vars["muffle"].get() if self.filter_live() and "muffle" in self.vars else 0' in source
    assert "self.eq.canvas.accessible_value = self.eq.readout" in source


# ---------------------------------------------------------------- installer startup opt-out

def test_startup_opt_out_detection(tmp_path):
    from core import desktop_install

    config = tmp_path / "tray.json"
    assert desktop_install._startup_opted_out(config) is False        # missing file
    config.write_text("{not json", encoding="utf-8")
    assert desktop_install._startup_opted_out(config) is False
    config.write_text('{"start_with_windows": true}', encoding="utf-8")
    assert desktop_install._startup_opted_out(config) is False
    config.write_text('{"start_with_windows": false}', encoding="utf-8")
    assert desktop_install._startup_opted_out(config) is True


def test_reinstall_passes_opt_out_to_run_key_script(tmp_path, monkeypatch):
    import subprocess
    import sys
    import types

    from core import desktop_install

    local, roaming = tmp_path / "Local", tmp_path / "Roaming"
    (local / "Hearwire").mkdir(parents=True)
    roaming.mkdir()
    (local / "Hearwire" / "tray.json").write_text('{"start_with_windows": false}', encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.setenv("HEARWIRE_NO_LAUNCH_APP", "1")
    monkeypatch.setattr(desktop_install.sys, "platform", "win32")
    monkeypatch.setattr(desktop_install, "_stop_windows_tray", lambda checkout: None)
    monkeypatch.setitem(sys.modules, "windows_acl", types.SimpleNamespace(harden_path=lambda p: None))
    monkeypatch.setitem(sys.modules, "verified_download", types.SimpleNamespace(download=lambda *a, **k: None))
    monkeypatch.setattr(desktop_install, "verify_psf_authenticode", lambda *targets: True)
    runtime = local / "Programs" / "Hearwire Tray" / f"Python-{desktop_install.PSF_PYTHON_VERSION}"
    (runtime / "DLLs").mkdir(parents=True)
    for rel in ("python.exe", "pythonw.exe", "DLLs/_tkinter.pyd"):
        (runtime / rel).write_bytes(b"x")
    monkeypatch.setattr(desktop_install, "_project_version", lambda checkout: "1.0")
    checkout = tmp_path / "checkout"
    (checkout / "desktop/windows/release").mkdir(parents=True)
    for rel in ("desktop/windows/Hearwire.ico", "desktop/windows/release/Uninstall.ps1"):
        (checkout / rel).write_bytes(b"x")
    seen = []

    def run(cmd, **kwargs):
        seen.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(desktop_install.subprocess, "run", run)
    desktop_install.install_windows_tray(checkout, say=lambda _m: None)
    script_calls = [kw for cmd, kw in seen if "-Command" in cmd]
    assert script_calls and script_calls[0]["env"]["HW_NO_STARTUP"] == "1"
    assert "-not $env:HW_NO_STARTUP" in [cmd for cmd, _ in seen if "-Command" in cmd][0][-1]


def test_selected_glass_pill_ink_follows_the_pill_surface_not_acrylic_only():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "desktop/windows/theme.py").read_text(encoding="utf-8")
    assert '("selected", p["fg"] if glass_pills else p["recording_ink"])' in source
    assert '("selected", p["fg"] if is_glass(self.mode, p) else p["recording_ink"])' not in source
