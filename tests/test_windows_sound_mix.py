"""Settings > Sound mix in the real tray window: keyboard, live preview, Save and Cancel, fallbacks."""
from concurrent.futures import Future
import json
import os

import pytest

if os.name != "nt":
    pytest.skip("Windows tray fixtures require Windows", allow_module_level=True)

import sound_mix
from test_windows_backdrop_opacity import _labels, _settings_app


class FakePreview:
    def __init__(self):
        self.plays, self.stops = [], 0
        self.future = None

    def play(self, render, suffix=".m4a"):
        self.plays.append((render, suffix))
        self.future = Future()
        return self.future

    def run(self, task):
        self.plays.append((task, None))
        self.future = Future()
        return self.future

    def stop(self):
        self.stops += 1
        self.future = None

    def close(self):
        pass


def _sliders(page):
    pending, found = [page], {}
    while pending:
        widget = pending.pop()
        pending.extend(widget.winfo_children())
        if getattr(widget, "accessible_kind", None) == "Slider":
            found[widget.accessible_name] = widget
    return found


def _open(app, tk_root):
    app.open_settings()
    tk_root.update()
    return app.windows["settings"]


@pytest.fixture
def mix_app(tk_root, tmp_path, monkeypatch):
    made = []

    def make(config=None, saved_mix=None, local=True, live=False):
        root = tmp_path / "speaker"
        root.mkdir(exist_ok=True)
        if live:                                  # bgfx running: ready flag and a fresh heartbeat
            (root / "bgfx-ready").write_text("1", encoding="utf-8")
            (root / "bgfx-heartbeat").write_text("1", encoding="utf-8")
        (root / "config.json").write_text(json.dumps(config or {"duck_factor": 0.35}), encoding="utf-8")
        if saved_mix:
            sound_mix.save(root, saved_mix)
        app, loop, styles, tray_config = _settings_app(tk_root, tmp_path, monkeypatch, {})
        app.sound_mix_root = lambda: root if local else None
        app.preview = FakePreview()
        made.append((app, styles))
        return app, root, tray_config

    yield make
    for app, styles in made:
        app.tray.popup = None
        app.quit()
        styles.close()


def _run(task, monkeypatch):
    """Run a queued mix preview task against a recording player instead of a device."""
    from threading import Event
    from desktop.windows import mix_route

    played = {}

    def play(samples, rate, root, stop, **options):
        played.update(samples=samples, rate=rate, root=root, **options)

    monkeypatch.setattr(mix_route, "play", play)
    task(Event())
    return played


def test_keyboard_changes_preview_live_and_cancel_writes_nothing(mix_app, tk_root, monkeypatch):
    from tools.perf.windows_tray_evidence import find_control

    app, root, _ = mix_app({"duck_factor": 0.35, "bgfx": True, "bgfx_gain_db": -2.0, "bgfx_cutoff_hz": 600},
                           live=True)
    page = _open(app, tk_root)
    sliders = _sliders(page)
    voice, level, muffle = (sliders[n] for n in ("Bella volume", "Background while speaking", "Muffle"))
    assert voice.accessible_value == "100% (default)"
    assert level.accessible_value == "28% of normal" and muffle.accessible_value == "80%"   # this PC's old mix
    assert all(int(s.cget("takefocus")) == 1 for s in (voice, level, muffle))
    assert voice.tk_focusNext() is level and level.tk_focusNext() is muffle          # Tab walks the sliders

    voice.focus_force()
    for key in ("Next", "Next", "Home"):
        voice.event_generate(f"<KeyPress-{key}>")
    tk_root.update()
    assert voice.accessible_value == "10%"                     # the floor: a slider never silences Bella
    level.focus_force()
    level.event_generate("<KeyPress-Home>")
    tk_root.update()
    assert level.accessible_value == "Silent"
    assert str(find_control(page, "TButton", text="Save").cget("state")) != "disabled"

    preview = find_control(page, "TButton", text="Preview mix")
    assert muffle.tk_focusNext() is preview                    # then Preview, by keyboard
    preview.focus_force()
    preview.event_generate("<KeyPress-Return>")
    tk_root.update()
    task, _ = app.preview.plays[-1]
    assert preview.cget("text") == "Stop preview"
    played = _run(task, monkeypatch)                          # rendered with the unsaved values
    assert played["root"] == root and played["rate"] == 24000 and len(played["samples"]) > 24000
    muffle.focus_force()
    muffle.event_generate("<KeyPress-Home>")
    tk_root.update()
    assert len(app.preview.plays) == 1
    tk_root.after(400, lambda: None)
    for _ in range(40):
        tk_root.update()
        if len(app.preview.plays) == 2:
            break
        tk_root.after(20)
    assert len(app.preview.plays) == 2                        # restarted with the new muffle

    find_control(page, "TButton", text="Cancel").invoke()
    tk_root.update()
    assert not (root / sound_mix.FILE).exists()               # nothing customised: the old behaviour stays
    assert app.preview_id is None and app.preview.stops >= 1  # leaving Settings stops the preview


def test_save_writes_the_mix_the_speaker_follows(mix_app, tk_root):
    from tools.perf.windows_tray_evidence import find_control

    app, root, tray_config = mix_app({"duck_factor": 0.35, "bgfx": True}, sound_mix.Mix(80, 30, 60))
    page = _open(app, tk_root)
    sliders = _sliders(page)
    assert sliders["Bella volume"].accessible_value == "80%"
    sliders["Background while speaking"].focus_force()
    sliders["Background while speaking"].event_generate("<KeyPress-Right>")
    tk_root.update()
    watch = sound_mix.Watcher(str(root), {}, every=0)
    before = watch.current()
    find_control(page, "TButton", text="Save").invoke()
    tk_root.update()
    assert "settings" not in app.windows
    assert sound_mix.load(root) == sound_mix.Mix(80, 35, 60)
    assert watch.current() is not before and watch.current().background_level == 35
    assert "voice_volume" not in json.loads(tray_config.read_text(encoding="utf-8"))   # not a tray preference


def test_save_failure_keeps_settings_open(mix_app, tk_root, monkeypatch):
    from tools.perf.windows_tray_evidence import find_control

    app, root, _ = mix_app()
    page = _open(app, tk_root)
    _sliders(page)["Bella volume"].focus_force()
    _sliders(page)["Bella volume"].event_generate("<KeyPress-Left>")
    tk_root.update()
    notices = []
    monkeypatch.setattr(app, "notice", lambda message, **_: notices.append(message))
    monkeypatch.setattr(sound_mix, "save", lambda *_: (_ for _ in ()).throw(OSError("locked")))
    find_control(page, "TButton", text="Save").invoke()
    tk_root.update()
    assert "settings" in app.windows and notices and "sound mix" in notices[0]


def test_builtin_win_tap_enables_muffle_without_cable(mix_app, tk_root, monkeypatch):
    from tools.perf.windows_tray_evidence import find_control
    from desktop.windows import mix_preview

    monkeypatch.setattr(sound_mix, "win_tap_available", lambda _cfg=None: True)
    app, _root, _ = mix_app({"duck_factor": 0.35, "bgfx": False}, sound_mix.Mix(100, 15, 87))
    page = _open(app, tk_root)
    sliders = _sliders(page)
    assert "Muffle" in sliders
    assert sliders["Muffle"].accessible_value == "87%"
    assert not any("filter isn't running" in label for label in _labels(page))
    renders = []
    real = mix_preview.render
    monkeypatch.setattr(mix_preview, "render", lambda mix, **kw: renders.append((mix, kw)) or real(mix, **kw))
    find_control(page, "TButton", text="Preview mix").invoke()
    tk_root.update()
    _run(app.preview.plays[-1][0], monkeypatch)
    mix, options = renders[-1]
    assert options["filtered"] is True and mix.muffle == 87


def test_no_filter_hides_muffle_and_remote_trays_explain(mix_app, tk_root):
    app, _root, _ = mix_app({"duck_factor": 0.35, "win_tap": False})
    page = _open(app, tk_root)
    assert set(_sliders(page)) >= {"Bella volume", "Background while speaking"}
    assert "Muffle" not in _sliders(page)
    assert any("Muffle needs the background filter" in label for label in _labels(page))
    app.dismiss("settings")
    tk_root.update()

    app.sound_mix_root = lambda: None
    page = _open(app, tk_root)
    assert "Bella volume" not in _sliders(page)
    assert any("computer that speaks" in label for label in _labels(page))


def test_filter_configured_but_stopped_previews_the_old_per_app_duck(mix_app, tk_root, monkeypatch):
    from tools.perf.windows_tray_evidence import find_control

    app, root, _ = mix_app({"duck_factor": 0.35, "bgfx": True, "bgfx_gain_db": -2.0, "bgfx_cutoff_hz": 600})
    page = _open(app, tk_root)
    sliders = _sliders(page)
    assert sliders["Background while speaking"].accessible_value == "35% of normal"   # duck only, not 28%
    assert "Muffle" in sliders
    assert any("filter isn't running now" in label for label in _labels(page))
    renders = []
    from desktop.windows import mix_preview
    real = mix_preview.render
    monkeypatch.setattr(mix_preview, "render", lambda mix, **kw: renders.append((mix, kw)) or real(mix, **kw))
    find_control(page, "TButton", text="Preview mix").invoke()
    tk_root.update()
    _run(app.preview.plays[-1][0], monkeypatch)
    mix, options = renders[-1]
    assert options["filtered"] is False and mix.background_level == 35     # what Bella does today
    assert not (root / sound_mix.FILE).exists()
    find_control(page, "TButton", text="Cancel").invoke()
    tk_root.update()
    assert not (root / sound_mix.FILE).exists()


def test_route_and_stop_reasons_are_shown(mix_app, tk_root):
    from tools.perf.windows_tray_evidence import find_control
    from desktop.windows.mix_route import PreviewStopped, Route

    app, _root, _ = mix_app()
    page = _open(app, tk_root)
    labels = lambda: _labels(page)
    assert any("not through the background filter" in label for label in labels())
    find_control(page, "TButton", text="Preview mix").invoke()
    tk_root.update()
    page.mix.route_shown(Route(3, "Speakers", "USB Headset"))
    tk_root.update()
    assert any(label.startswith("USB Headset isn't available") for label in labels())
    app.root.call_soon.reset_mock()
    app.preview.future.set_exception(PreviewStopped("Stopped so you can hear Bella.", quiet=True))
    done, = (call.args[0] for call in app.root.call_soon.call_args_list)   # the tray loop's hop
    done()
    tk_root.update()
    assert any(label == "Stopped so you can hear Bella." for label in labels())
    assert app.preview_id is None and find_control(page, "TButton", text="Preview mix")


@pytest.mark.parametrize("config, pocket, expected", [
    ({}, True, "not your Pocket voice"),
    ({}, False, None),                                      # fresh install: Kokoro af_bella itself
    ({"engine": "kokoro", "voice": "af_heart"}, False, "not af_heart"),
    ({"engine": "kokoro"}, True, None),
])
def test_sample_voice_is_named_when_bella_sounds_different(tmp_path, config, pocket, expected):
    from desktop.windows.sound_mix_settings import sample_note

    if pocket:
        (tmp_path / "voices").mkdir(exist_ok=True)
        (tmp_path / "voices" / "bella.safetensors").write_bytes(b"x")
    note = sample_note(tmp_path, config)
    assert note is None if expected is None else (expected in note and "stock Kokoro Bella" in note)
