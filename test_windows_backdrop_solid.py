"""Backdrop opacity without acrylic (Windows "Transparency effects" off, EnableTransparency=0).

The panel stays flat, but the opacity slider still fades it through Tk's `-alpha`,
and the fade never stacks on top of live acrylic. Runs on every host.
"""
import types

import pytest

from desktop.windows import backdrop

FLAT = {"bg": "#FFFFFF"}


class Window:
    """A Tk top-level stand-in that records `-alpha`."""

    def __init__(self):
        self.alpha, self.writes, self.alive = 1.0, [], True

    def winfo_exists(self):
        return self.alive

    def attributes(self, name, *value):
        assert name == "-alpha"
        if value:
            self.alpha = float(value[0])
            self.writes.append(self.alpha)
        return self.alpha


def test_solid_alpha_maps_the_slider_into_a_readable_translucent_range():
    assert backdrop.solid_alpha(0) == backdrop.SOLID_ALPHA_FLOOR == .5
    assert backdrop.solid_alpha(None) == backdrop.solid_alpha(backdrop.OPACITY_DEFAULT) == .75
    assert backdrop.solid_alpha(100) == 1.0
    steps = [backdrop.solid_alpha(value) for value in range(0, 101, backdrop.OPACITY_STEP)]
    assert steps == sorted(set(steps))  # Every slider step visibly changes the panel.


def test_transparency_off_fades_the_flat_panel_and_follows_the_slider(monkeypatch):
    monkeypatch.setattr(backdrop, "_API", lambda: pytest.fail("a flat panel needs no native glass"))
    window = Window()
    surface = backdrop.Backdrop()  # Fresh install: the default opacity.
    assert surface.apply(window, "dark", FLAT) is False and not surface.active
    assert window.alpha == .75 < 1  # Starts translucent, not 100% opaque.
    assert surface.set_opacity(20) is True and window.alpha == .6
    assert surface.set_opacity(0) is True and window.alpha == .5
    assert surface.set_opacity(100) is True and window.alpha == 1.0
    # A saved value is shown on the next frame of a new panel too.
    later = Window()
    saved = backdrop.Backdrop(30)
    saved.apply(later, "light", FLAT)
    assert later.alpha == pytest.approx(.65)


def test_high_contrast_stays_fully_opaque(monkeypatch):
    window = Window()
    surface = backdrop.Backdrop(10)
    surface.apply(window, "light", FLAT)
    assert window.alpha == .55
    surface.apply(window, "contrast", {"bg": "#000000"})
    assert window.alpha == 1.0
    assert surface.set_opacity(40) is False and window.alpha == 1.0


def test_live_acrylic_is_never_double_faded(monkeypatch):
    monkeypatch.setattr(backdrop, "os", types.SimpleNamespace(name="nt"))
    attached = []
    monkeypatch.setattr(backdrop.Backdrop, "attach", lambda self, window, mode: attached.append(mode) or True)
    window = Window()
    surface = backdrop.Backdrop()
    surface.apply(window, "dark", FLAT)  # Transparency off first: faded.
    assert window.alpha == .75
    glass = {"bg": backdrop.KEYS["dark"]}
    assert surface.apply(window, "dark", glass) is True and attached == ["dark"]
    assert window.alpha == 1.0  # Acrylic carries the opacity; Tk stays at full alpha.
    surface.set_opacity(20)  # The glass layers handle it (inert here: no catcher).
    assert window.alpha == 1.0 and surface.solid_window is None


def test_native_glass_failure_falls_back_to_the_faded_flat_panel(monkeypatch):
    monkeypatch.setattr(backdrop, "os", types.SimpleNamespace(name="nt"))

    def refuse(self, window, mode):
        raise OSError("DWM refused the accent")

    monkeypatch.setattr(backdrop.Backdrop, "attach", refuse)
    monkeypatch.setattr(backdrop.Backdrop, "detach", lambda self: None)
    window = Window()
    surface = backdrop.Backdrop(60)
    assert surface.apply(window, "light", {"bg": backdrop.KEYS["light"]}) is False
    assert window.alpha == .8
    assert surface.set_opacity(80) is True and window.alpha == .9


def test_fade_ignores_stand_ins_and_closed_windows():
    surface = backdrop.Backdrop()
    assert surface.apply(object(), "light", FLAT) is False and surface.solid_window is None
    window = Window()
    surface.apply(window, "light", FLAT)
    window.alive = False
    assert surface.set_opacity(10) is False and window.writes == [.75]


def test_real_tk_panel_takes_the_alpha(tk_root):
    surface = backdrop.Backdrop()
    try:
        surface.apply(tk_root, "dark", FLAT)
        assert float(tk_root.attributes("-alpha")) == pytest.approx(.75, abs=.01)
        surface.set_opacity(90)
        assert float(tk_root.attributes("-alpha")) == pytest.approx(.95, abs=.01)
    finally:
        tk_root.attributes("-alpha", 1.0)
