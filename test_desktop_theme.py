"""Portable coverage of theme preferences and the rendered colours."""
from colorsys import rgb_to_hls
from io import BytesIO

import pytest
from PIL import Image

from desktop.windows.captions import caption_ground
from desktop.windows.design import (DEFAULT_THEME, GLOW_COLOURS, MAX_BRIGHTNESS, MIN_BRIGHTNESS,
                                    control_colours, eye_swatch, glow_ink, hair_swatch, mark_swatch,
                                    saved_theme, theme_positions, variations, wheel_colour)
from desktop.windows.icon import silhouette_image, silhouette_png


def rgb(colour):
    return tuple(channel / 255 for channel in bytes.fromhex(colour[1:]))


def contrast(first, second):
    def luminance(value):
        return sum(weight * (channel / 12.92 if channel <= .04045 else ((channel + .055) / 1.055) ** 2.4)
                   for channel, weight in zip(rgb(value), (.2126, .7152, .0722)))

    low, high = sorted(map(luminance, (first, second)))
    return (high + .05) / (low + .05)


@pytest.mark.parametrize("bad", [None, "", [], 500, "#abc", "#12GG34", "#12345678", " #123456"])
def test_invalid_theme_colour_uses_neon_default_and_ignores_saved_hair(bad):
    settings = {"theme_colour": bad, "hair_tint": "Mint"}
    assert saved_theme(settings) == ""
    assert variations(settings) == (DEFAULT_THEME, DEFAULT_THEME)


@pytest.mark.parametrize("preset", GLOW_COLOURS)
def test_saved_glow_presets_migrate_to_the_whole_theme(preset):
    swatch = GLOW_COLOURS[preset][0]
    settings = {"glow_colour": preset, "hair_tint": "Rose"}
    assert saved_theme(settings) == ("" if preset == "Lime" else swatch)
    assert variations(settings) == (swatch, swatch)
    assert variations(dict(settings, theme_colour="#50f1b7")) == ("#50F1B7", "#50F1B7")


@pytest.mark.parametrize("hue", [0, 17, 33, 50, 67, 83, 99])
def test_wheel_spans_the_hues_with_a_light_hair_tint(hue):
    for brightness in (MIN_BRIGHTNESS, 60, MAX_BRIGHTNESS):
        choice = wheel_colour(hue, brightness)
        assert theme_positions(choice) == (hue, brightness)
        hair_hue, hair_lightness, hair_saturation = rgb_to_hls(*rgb(hair_swatch(choice)))
        assert min(abs(hair_hue - hue / 100), 1 - abs(hair_hue - hue / 100)) < .01
        assert .77 <= hair_lightness <= .85
        assert hair_saturation < .47


@pytest.mark.parametrize("theme", ["#000000", "#411075", "#A4F4D6", "#FFFFFF", DEFAULT_THEME])
@pytest.mark.parametrize(("mode", "card", "ink", "glass"), [
    ("dark", "#181C23", "#F3F4F6", "#424448"),
    ("light", "#F4F5F7", "#0D1420", "#A6A6A6"),
])
def test_theme_inks_keep_contrast_for_default_dark_and_pale_choices(theme, mode, card, ink, glass):
    controls = control_colours(theme, mode, card)
    for state in ("accent", "accent_pressed"):
        assert contrast(controls[state], controls["on_accent"]) >= 4.5
    assert contrast(glow_ink(theme, mode), glass) >= 4.5
    assert contrast(controls["focus"], card) >= 3
    assert contrast(caption_ground(card, theme), ink) >= 4.5
    assert contrast(eye_swatch(theme), "#13151C") >= 4.5
    if theme == DEFAULT_THEME:
        assert controls["accent"] == DEFAULT_THEME == "#E1FF42"
        assert controls["on_accent"] == "#000000"


@pytest.mark.parametrize("theme", ["#411075", "#A4F4D6", DEFAULT_THEME])
def test_themed_mark_retains_its_white_face_and_silhouette(theme):
    source = silhouette_image(25)
    with Image.open(BytesIO(silhouette_png(25, colour=mark_swatch(theme)))) as mark:
        assert mark.getchannel("A").tobytes() == source.getchannel("A").tobytes()
        swatch = bytes.fromhex(mark_swatch(theme)[1:])
        pixels = {pixel for _, pixel in mark.getcolors(25 * 25)}
        assert (*swatch, 255) in pixels
        assert (255, 255, 255, 255) in pixels
        assert contrast(mark_swatch(theme), "#FFFFFF") >= 3
