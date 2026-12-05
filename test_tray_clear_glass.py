"""Portable checks for the clear glass compositor and local contrast grounds."""
from types import SimpleNamespace

import pytest

from desktop.windows import backdrop


def test_unspecified_backdrop_opacity_starts_at_fifty():
    from desktop.windows.opacity_slider import opacity_text

    assert backdrop.Backdrop().opacity == backdrop.OPACITY_DEFAULT == 50
    assert opacity_text(None) == "50% (default)"


def test_glass_borders_can_be_disabled_without_disabling_dwm():
    calls = []
    surface = backdrop.Backdrop()
    surface.hwnd = 1
    surface.api = SimpleNamespace(dwm_attribute=lambda hwnd, field, value, _: calls.append(
        (hwnd, field, value._obj.value)))
    surface.update_rim(None)
    assert calls == [(1, 34, 0xFFFFFFFE)]


@pytest.mark.parametrize("settings,expected", [
    ({}, (False, True)),
    ({"accent_colors": False}, (False, False)),
    ({"appearance": "dark", "backdrop_opacity": 0}, (False, True)),
    ({"greyscale_face": True}, (True, True)),
    ({"accent_colors": True}, (False, True)),
    ({"portrait": "original", "accent_colors": False}, (False, False)),
    ({"portrait": "glass", "accent_colors": True}, (False, True)),
])
def test_portrait_is_independent_of_accents_after_migration(settings, expected):
    from desktop.windows.design import portrait_preferences

    assert portrait_preferences(settings) == expected


@pytest.mark.parametrize("theme", ["#E1FF42", "#411075", "#A4F4D6", "#FFFFFF"])
def test_theme_tints_the_light_hair_without_changing_that_themes_eyes(theme):
    from desktop.windows.portrait_player import artwork

    for index in (None, 0, 20):
        source = artwork("Lilac", theme).frame(index, size=100)
        tinted = artwork(theme, theme).frame(index, size=100)
        assert tinted is artwork(theme, theme).frame(index, size=100)
        assert tinted.getpixel((75, 42)) != source.getpixel((75, 42))
        assert tinted.getpixel((43, 24)) == source.getpixel((43, 24))
        assert tinted.getpixel((60, 63)) == source.getpixel((60, 63))


def test_unknown_legacy_variations_use_the_neon_default():
    from desktop.windows.design import variations

    assert variations({"hair_tint": [], "glow_colour": "custom"}) == ("#E1FF42", "#E1FF42")


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_glass_strength_increases_through_each_slider_step(mode):
    tint = backdrop.TINTS[mode][1]
    layers = [backdrop.opacity_layers(mode, pos) for pos in range(101)]
    assert layers[0] == (tint, backdrop.CLEAR_ALPHA[mode], 0)
    assert layers[50] == (tint, 0, 0)
    assert layers[100] == (255, 0, 255)
    assert 255 - layers[49].glass <= 5
    assert all(layer.tint == tint and not layer.shade for layer in layers[:50])
    assert all(not layer.glass for layer in layers[50:])
    assert [pos for pos, layer in enumerate(layers) if layer.panel_acrylic] == list(range(50, 100))
    for channel in ([layer.glass for layer in layers[:50]], [layer.shade for layer in layers[50:]]):
        assert all(0 < high - low <= 6 for low, high in zip(channel, channel[1:]))
    assert [layer.tint for layer in layers[50:]] == sorted(layer.tint for layer in layers[50:])


@pytest.mark.parametrize("mode,glass", [("light", "#A6A6A6"), ("light", "#787878"), ("dark", "#737373")])
def test_clear_glass_primary_ink_has_contrast_on_a_mid_bright_composite(mode, glass):
    def luminance(color):
        def linear(channel):
            value = channel / 255
            return value / 12.92 if value <= .04045 else ((value + .055) / 1.055) ** 2.4
        rgb = map(linear, bytes.fromhex(color[1:]))
        return sum(value * weight for value, weight in zip(rgb, (.2126, .7152, .0722)))

    palette = backdrop.glass_palette(mode, {"bg": "#123456"}, lambda: True)
    lo, hi = sorted((luminance(glass), luminance(palette["fg"])))
    assert (hi + .05) / (lo + .05) >= 4.5


@pytest.mark.parametrize("mode,available", [("contrast", True), ("dark", False), ("light", False)])
def test_flat_fallback_keeps_the_original_ground(mode, available):
    palette = {"bg": "#123456"}
    assert backdrop.glass_palette(mode, palette, lambda: available) is palette
    assert backdrop.Backdrop(0).apply(object(), mode, palette) is False


def test_remote_sessions_disable_glass_before_reading_settings(monkeypatch):
    monkeypatch.setattr(backdrop, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(backdrop, "sys", SimpleNamespace(getwindowsversion=lambda: SimpleNamespace(build=26300)))
    user32 = SimpleNamespace(GetSystemMetrics=lambda metric: metric == 0x1000)
    monkeypatch.setattr(backdrop.c, "windll", SimpleNamespace(user32=user32), raising=False)
    assert not backdrop.transparency_enabled()


def test_compositor_failure_releases_the_key_and_returns_to_flat(monkeypatch):
    monkeypatch.setattr(backdrop, "os", SimpleNamespace(name="nt"))
    surface = backdrop.Backdrop(0)
    keys = []

    class Window:
        def winfo_id(self):
            return 1

        def winfo_exists(self):
            return True

        def attributes(self, _attribute, *value):
            if value:
                keys.extend(value)
            return keys[-1] if keys else ""

    # The panel has been keyed when the glass underlay fails to initialize.
    surface.api = SimpleNamespace(ancestor=lambda *_: 1, style=lambda *_: 0, accent=lambda *_: False,
                                  is_window=lambda _: True, dwm_attribute=lambda *_: 0)
    assert not surface.apply(Window(), "dark", {"bg": backdrop.KEYS["dark"]})
    assert keys == [backdrop.KEYS["dark"], ""]
    assert surface.hwnd is surface.catcher is surface.underlay is None


@pytest.mark.parametrize("glow", ["Lime", "#E1FF42", "#411075", "#A4F4D6", "#FFFFFF"])
def test_greyscale_preserves_alpha_and_eye_pigment(glow):
    import numpy as np
    from desktop.windows.portrait_player import artwork

    for index, pose in ((None, "open"), (0, "closed"), (20, "waiting")):
        base = np.asarray(artwork().frame(index, pose, 100, 1))
        face = np.asarray(artwork("Lilac", glow, True).frame(index, pose, 100, 1))
        colour = np.asarray(artwork("Lilac", glow).frame(index, pose, 100, 1))
        assert np.array_equal(face[:, :, 3], base[:, :, 3])
        assert np.ptp(face[42, 75, :3]) == 0
        eye = np.minimum(base[:, :, 0], base[:, :, 1]).astype(int) - base[:, :, 2] > 48
        if eye.any():
            assert np.array_equal(face[eye], colour[eye])
            assert np.array_equal(base[eye], colour[eye]) == (glow == "Lime")
            if glow == "#FFFFFF":
                assert not np.ptp(colour[eye, :3], axis=1).any()


def test_pin_hotspot_does_not_reposition_for_identical_geometry():
    from unittest.mock import Mock
    from desktop.windows.pin_layer import PinLayer

    position = [10, 20]

    def rect(_hwnd, bounds):
        bounds._obj.left, bounds._obj.top = position
        bounds._obj.right, bounds._obj.bottom = position[0] + 25, position[1] + 30
        return True

    api = SimpleNamespace(rect=rect, style=lambda *_: 0, visible=lambda _: True, captured=lambda: None,
                          set_text=Mock(), setpos=Mock(return_value=True))
    layer = PinLayer(SimpleNamespace(pinned=False), api)
    layer.panel_hwnd = lambda: 1
    layer.pin.hwnd = 2
    widget = SimpleNamespace(winfo_id=lambda: 3)
    layer.place(layer.pin, widget)
    layer.place(layer.pin, widget)
    api.setpos.assert_called_once()
    position[0] += 5
    layer.place(layer.pin, widget)
    assert api.setpos.call_count == 2


def test_low_resource_portrait_draws_a_still_without_scheduling():
    from unittest.mock import Mock
    from desktop.windows import portrait_player

    label = Mock()
    root = label.nametowidget.return_value
    theme = SimpleNamespace(mode="dark", px=int, low_resource=True)
    player = portrait_player.PortraitPlayer(label, theme, 68, {"mic": True})
    player._display = Mock()
    player.started = 0
    player._tick()
    player.update({"pending": ["Review"]}, 12)
    assert [call.args for call in player._display.call_args_list] == [(None, "open", 0), (None, "open", 12)]
    root.after.assert_not_called()


def test_low_resource_speech_uses_state_changes_without_a_meter_timer():
    from unittest.mock import Mock
    from desktop.windows.playback_motion import EdgeLights

    lights = EdgeLights.__new__(EdgeLights)
    lights.theme = SimpleNamespace(low_resource=True)
    lights.outer_host = None
    lights.content = Mock()
    lights.alive = True
    lights.anchor = Mock()
    lights.allowed = None
    lights.timer = lights.fade_started = None
    lights.scheduler = Mock()
    lights.clock = lambda: 0
    frame = SimpleNamespace(bands=(.5,) * 4)
    lights.static_read = Mock(side_effect=(frame, None))
    lights.read = Mock()
    lights.update = Mock()
    lights._stop = Mock()
    lights._notify = Mock()
    lights.refresh()
    lights.refresh()
    lights.update.assert_called_once_with(frame.bands)
    lights._stop.assert_called_once()
    lights.read.assert_not_called()
    lights.scheduler.after.assert_not_called()


@pytest.mark.parametrize("mode,ink", [("dark", "white"), ("light", "black")])
def test_glass_text_has_neutral_edges_within_one_pixel_of_ink(mode, ink):
    from PIL import Image
    from desktop.windows.glass_text import edge_ink, outline_image

    glyph = Image.new("RGBA", (5, 5))
    fill = (255, 255, 255, 255) if ink == "white" else (0, 0, 0, 255)
    glyph.putpixel((2, 2), fill)
    image = outline_image(glyph, edge_ink(mode), 1)
    assert image.getpixel((3, 3)) == fill
    assert 0 < image.getpixel((3, 2))[3] < 255
    assert image.getchannel("A").getbbox() == (2, 2, 5, 5)
    assert all(red == green == blue for red, green, blue, alpha in image.getdata() if alpha)


def test_layered_glass_text_keeps_opaque_ink_and_a_fractional_neutral_shadow():
    from PIL import Image
    from desktop.windows.glass_text import shadow_image

    glyph = Image.new("RGBA", (5, 5))
    glyph.putpixel((2, 2), (255, 255, 255, 255))
    image = shadow_image(glyph, "#080808", 1)
    assert image.getpixel((3, 3)) == (255, 255, 255, 255)
    core = image.getpixel((3, 2))
    fringe = image.getpixel((3, 1))
    assert core[:3] == fringe[:3] == (8, 8, 8)
    assert 0 < fringe[3] < core[3] < 255


def test_glass_ink_uses_widget_anchor_and_intersects_the_scroll_viewport():
    from desktop.windows.glass_ink import anchored, intersection

    assert anchored("center", 100, 30, "w", "e") == 35
    assert anchored("e", 0, 30, "w", "e") == -30
    assert intersection((12, 6, 57, 20), (10, 10, 40, 50)) == (12, 10, 40, 20)
    assert intersection((12, 6, 57, 10), (10, 10, 40, 50)) is None


def test_talk_corners_keep_opaque_interiors_and_antialiased_edges():
    from PIL import Image
    from desktop.windows.glass_ink import rounded_corners

    northwest, northeast, southwest, southeast = rounded_corners(12, ((0, "#D6BFF0"),))
    assert northwest.getpixel((0, 0))[3] == 0
    assert northwest.getpixel((11, 11)) == (214, 191, 240, 255)
    assert any(0 < opacity < 255 for opacity in northwest.getchannel("A").tobytes())
    assert northeast.tobytes() == northwest.transpose(Image.Transpose.FLIP_LEFT_RIGHT).tobytes()
    assert southwest.tobytes() == northwest.transpose(Image.Transpose.FLIP_TOP_BOTTOM).tobytes()
    assert southeast.tobytes() == northwest.transpose(Image.Transpose.ROTATE_180).tobytes()
