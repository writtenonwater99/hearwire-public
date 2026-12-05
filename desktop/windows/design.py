"""Saved appearance defaults shared by the tray and its Settings page."""
from colorsys import hls_to_rgb, rgb_to_hls
from functools import lru_cache
import re

HAIR_TINTS = {
    "Lilac": "#DBCCE8",
    "Rose": "#EDB7C7",
    "Sky": "#B0D5EF",
    "Mint": "#ADDCC9",
    "Silver": "#C7CDD6",
}

# Swatch/perimeter, label on light glass, label on dark glass.
GLOW_COLOURS = {
    "Lime": ("#E1FF42", "#536515", "#DBF67E"),
    "Lilac": ("#D596FF", "#431757", "#F7DEFF"),
    "Cyan": ("#57E6FA", "#003C4C", "#C0F6FF"),
    "Amber": ("#FFBF54", "#532C00", "#FFE5AE"),
    "White": ("#FFFFFF", "#242424", "#FFFFFF"),
}


DEFAULT_THEME = GLOW_COLOURS["Lime"][0]
MIN_BRIGHTNESS = 30
MAX_BRIGHTNESS = 90


def saved_theme(settings):
    value = settings.get("theme_colour")
    if isinstance(value, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        return value.upper()
    preset = settings.get("glow_colour")
    # Older Settings also wrote Lime when the owner never changed the preset.
    if isinstance(preset, str) and preset != "Lime" and preset in GLOW_COLOURS:
        return GLOW_COLOURS[preset][0]
    return ""


def variations(settings):
    colour = saved_theme(settings) or DEFAULT_THEME
    return colour, colour


def _hex(channels):
    return "#" + bytes(round(channel * 255) for channel in channels).hex().upper()


def _rgb(colour):
    return tuple(channel / 255 for channel in bytes.fromhex(colour[1:]))


def wheel_colour(hue, brightness):
    return _hex(hls_to_rgb(hue / 100, brightness / 100, .85))


def theme_positions(colour):
    hue, lightness, _ = rgb_to_hls(*_rgb(colour or DEFAULT_THEME))
    return round(hue * 100), max(MIN_BRIGHTNESS, min(MAX_BRIGHTNESS, round(lightness * 100)))


def glow_swatch(name):
    return GLOW_COLOURS[name][0] if name in GLOW_COLOURS else name


def hair_swatch(name):
    if name in HAIR_TINTS:
        return HAIR_TINTS[name]
    hue, lightness, saturation = rgb_to_hls(*_rgb(name))
    return _hex(hls_to_rgb(hue, .75 + .10 * lightness, min(saturation, .45)))


def _luminance(rgb):
    return sum(weight * (channel / 12.92 if channel <= .04045 else ((channel + .055) / 1.055) ** 2.4)
               for channel, weight in zip(rgb, (.2126, .7152, .0722)))


def _shade(rgb, toward, amount):
    return tuple(channel + (toward - channel) * amount for channel in rgb)


@lru_cache(maxsize=256)
def _tone(colour, limit, toward):
    """Move toward black or white just far enough to reach a luminance limit."""
    rgb = _rgb(colour)
    if (_luminance(rgb) >= limit) == bool(toward):
        return colour
    low, high = 0., 1.
    for _ in range(12):
        middle = (low + high) / 2
        if (_luminance(_shade(rgb, toward, middle)) >= limit) == bool(toward):
            high = middle
        else:
            low = middle
    return _hex(_shade(rgb, toward, high))


def glow_ink(name, mode):
    if name in GLOW_COLOURS:
        return GLOW_COLOURS[name][1 if mode == "light" else 2]
    return _tone(name, .045, 0) if mode == "light" else _tone(name, .91, 1)


def eye_swatch(name):
    return glow_swatch(name) if name in GLOW_COLOURS else _tone(name, .46, 1)


def mark_swatch(colour):
    """Keep the tinted hair distinct from the white face at icon size."""
    return _tone(_tone(colour, .28, 0), .13, 1)


def perimeter_swatch(name, mode):
    if name in GLOW_COLOURS or name == DEFAULT_THEME:
        return glow_swatch(name)
    return _tone(name, .36, 0) if mode == "light" else _tone(name, .26, 1)


def control_colours(colour, mode, ground):
    """Use one ink at 4.5:1 or better on both the fill and its pressed shade."""
    light = mode == "light"
    fill = colour
    if colour != DEFAULT_THEME:
        fill = _tone(colour, .26, 0) if light else _tone(colour, .16, 1)
    rgb = _rgb(fill)
    white_ink = _luminance(rgb) < .179
    # Move away from the ink while pressed to retain the contrast of the fill.
    pressed = _hex(_shade(rgb, 0 if white_ink else 1, .15))
    wash = _hex(a + (b - a) * .15 for a, b in zip(_rgb(ground), rgb))
    return dict(accent=fill, accent_pressed=pressed, accent_outline=_tone(fill, .26, 0) if light else fill,
                on_accent="#FFFFFF" if white_ink else "#000000",
                accent_ink=glow_ink(colour, mode), accent_wash=wash,
                focus=_tone(colour, .21, 0) if light else _tone(colour, .46, 1))


def portrait_preferences(settings):
    return settings.get("greyscale_face") is True, settings.get("accent_colors") is not False


def show_portrait(settings):
    """Whether Home and the compact strip show Bella's portrait. Absent means shown;
    only the owner's "off" is written, so older tray.json files keep the portrait."""
    return settings.get("show_portrait") is not False
