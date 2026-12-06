"""Windows Build 9 design and motion: anti-aliased glass surfaces, calm eased motion, the
hover-only Pin and the debloated pinned panel.

Tk-free checks run everywhere; canvas and widget checks run under any Tk display (xvfb on Linux)."""
import os
import tkinter as tk
from types import SimpleNamespace

import pytest

from desktop.windows import skin, surfaces


@pytest.fixture
def tk_host():
    if os.name != "nt" and not os.environ.get("DISPLAY"):
        pytest.skip("Tk needs a display")
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk unavailable: {exc}")
    root.withdraw()
    try:
        yield root
    finally:
        root.destroy()


def _palette(key="dark", **extra):
    return dict(skin.skin_palette(key, skin.SKINS[key].mode, {"bg": "#000000", "fg": "#000000",
                                                              "card_line": "#333333"}), **extra)


# ------------------------------------------------------------------ surfaces

def test_rounded_surfaces_are_supersampled_with_soft_partial_edges():
    image = surfaces.rounded_rgba(60, 30, 15, "#D9BCFA")
    alpha = [image.getpixel((x, 0))[3] for x in range(15)]
    # A 4x supersampled pill: its top edge ramps through partial coverage, never a hard step.
    assert alpha[0] == 0 and alpha[-1] == 255
    assert len({value for value in alpha if 0 < value < 255}) >= 3
    assert image.getpixel((30, 15)) == (0xD9, 0xBC, 0xFA, 255)


def test_flat_panels_blend_edges_over_the_ground_and_keep_clear_corners():
    flat = surfaces.surface(40, 30, 15, "#FBF7FF", "#1E1828")
    assert flat.getpixel((0, 0))[3] == 0                          # Untouched corner: transparent.
    edge = next(flat.getpixel((x, 0)) for x in range(15) if flat.getpixel((x, 0))[3])
    assert edge[3] == 255 and edge[:3] not in ((0xFB, 0xF7, 0xFF), (0x1E, 0x18, 0x28))   # A true blend.


def test_glass_panels_keep_the_colour_key_in_the_corners_and_blend_edges_over_the_tint():
    from desktop.windows.backdrop import KEYS

    key = KEYS["dark"]
    palette = _palette(bg=key)
    ground, keyed = surfaces.grounds(palette)
    assert (ground, keyed) == ("#1E1828", key)
    glass = surfaces.surface(40, 30, 15, "#FBF7FF", ground, key=keyed)
    assert glass.getpixel((0, 0)) == tuple(bytes.fromhex(key[1:])) + (255,)   # The acrylic shows here.
    colours = {glass.getpixel((x, 1))[:3] for x in range(15)}
    assert len(colours) >= 3                                      # Soft edge, no single-colour stair-step.
    assert surfaces.grounds(_palette()) == ("#1E1828", None)      # Flat Frosted dark: plain ground.


def test_glass_tokens_are_soft_ink_over_the_surface_and_high_contrast_maps_to_system_colours():
    dark = skin.hero_palette("dark", "dark", _palette())
    assert dark["glass_fill"] == skin.mix("#FBF7FF", "#1E1828", .07)
    assert dark["glass_hover"] != dark["glass_fill"] and dark["hairline"] != dark["surface"]
    contrast = skin.hero_palette("dark", "contrast", {"bg": "#000000", "fg": "#FFFFFF", "muted": "#FFFFFF",
                                                     "card": "#000000"})
    assert contrast["glass_line"] == "#FFFFFF" and contrast["glass_fill"] == "#000000"


# ------------------------------------------------------------------ motion

def test_cubic_ease_out_is_monotonic_and_lands_exactly():
    values = [skin.ease_out_cubic(step / 20) for step in range(21)]
    assert values[0] == 0 and values[-1] == 1 and values == sorted(values)
    assert values[5] > .5                                          # Responsive start, soft landing.
    assert skin.eased(2, 4, 10, .4) == 4 and skin.eased(2, 4, 0, 0) == 4
    assert .35 <= skin.RIBBON_FADE <= .45 and 0 < skin.RIBBON_IDLE_OPACITY < 1
    assert skin.ribbon_opacity(0) == skin.RIBBON_IDLE_OPACITY and skin.ribbon_opacity(1) == 1


def test_rhythm_reserves_fixed_rows():
    assert skin.PANEL_MARGIN == 16 and skin.RHYTHM == 8
    assert skin.CONTROL_ROW == 2 * skin.PILL_RADIUS                # Mute / Skip are fully rounded pills.
    assert skin.WAVE_ROW >= 22


def test_segmented_selection_glides_with_motion_and_snaps_without(tk_host):
    from desktop.windows.hero import Segmented

    options = [(key, label) for key, label in skin.LAYOUTS.items()]
    choice = tk.StringVar(master=tk_host, value="portrait")
    moving = Segmented(tk_host, skin.hero_palette("dark", "dark", _palette()), options, choice,
                       motion=lambda: True, name="Layout")
    assert moving.thumb == 0 and moving.canvas.find_withtag("thumb")
    assert "#D9BCFA" in {tag[5:] for item in moving.canvas.find_withtag("thumb")
                         for tag in moving.canvas.gettags(item) if tag.startswith("fill:")}
    choice.set("pill")
    assert 0 <= moving.thumb < 2 and moving.slide_job is not None   # On its way, not teleported.
    moving.slide_since -= 1
    moving.slide()
    assert moving.thumb == 2 and moving.slide_job is None
    moving.set_hovered("text")
    assert moving.canvas.find_withtag("hover")                     # A faint glass fill under the pointer.

    still_choice = tk.StringVar(master=tk_host, value="portrait")
    still = Segmented(tk_host, _palette(), options, still_choice, name="Layout")   # Reduced motion.
    still_choice.set("text")
    assert still.thumb == 1 and still.slide_job is None


def test_inbox_rows_sit_on_rounded_cards_and_hover_brightens_the_card(tk_host):
    from desktop.windows.hero import InboxPreview

    palette = _palette()
    rows = [dict(origin="pc", thread="a", name="Budget app", phase="working"),
            dict(origin="pc", thread="b", name="Docs", phase="working")]
    preview = InboxPreview(tk_host, palette, rows, width=320, on_open=lambda _row: None, row_height=30, gap=4)
    cards = preview.canvas.find_withtag("card")
    assert len(cards) == 2
    tones = [next(tag[5:] for tag in preview.canvas.gettags(card) if tag.startswith("fill:")) for card in cards]
    assert tones == [palette["card_fill"]] * 2
    (top_a, bottom_a, _), (top_b, _bottom_b, _) = preview.hits
    assert bottom_a - top_a == 30 and top_b - bottom_a == 4          # Even cards with a calm gap.
    preview.set_hover(rows[1])                                     # No motion: the hover fill is immediate.
    tones = [next(tag[5:] for tag in preview.canvas.gettags(card) if tag.startswith("fill:"))
             for card in preview.canvas.find_withtag("card")]
    assert tones == [palette["card_fill"], palette["card_hover"]]


# ------------------------------------------------------------------ hover-only pin + pinned debloat

class _Theme:
    def __init__(self, root):
        self.root = root

    @staticmethod
    def px(value):
        return value

    @staticmethod
    def icon(*_args, **_kwargs):
        return None


def _tray(root, *, pinned):
    calls = []
    layer = SimpleNamespace(inside=None, hovered=lambda: False, queue_hotspot=lambda: calls.append("hotspot"))
    return SimpleNamespace(root=SimpleNamespace(theme=_Theme(root)), pinned=pinned, pin_layer=layer,
                           toggle_pin=lambda: None, close_panel=lambda: None, set_compact=lambda _c: None,
                           tooltip=lambda *_a: None, pin_hint_active=lambda: False, keyboard_focus=False,
                           focus_in_panel=lambda: False, calls=calls)


@pytest.mark.parametrize("pinned,compact", [(False, False), (True, False), (False, True), (True, True)])
def test_pin_shows_only_while_the_pointer_is_over_the_panel(tk_host, pinned, compact):
    from desktop.windows.panel import window_tools

    tray = _tray(tk_host, pinned=pinned)
    content = tk.Frame(tk_host)
    slot = tk.Frame(content)
    slot.pack()
    revealed = []
    content.hover_reveal = revealed.append
    window_tools(tray, content, slot, compact=compact)
    bar = content.window_tools
    size = int(slot.cget("width")), int(slot.cget("height"))
    assert not bar.winfo_manager() and revealed[-1] is False      # Resting: no Pin anywhere.
    bar.pointer(True)
    assert bar.winfo_manager() == "place" and bar.revealed and revealed[-1] is True
    assert (int(slot.cget("width")), int(slot.cget("height"))) == size   # Reserved: nothing moves.
    bar.pointer(False)
    assert not bar.winfo_manager() and revealed[-1] is False
    tray.pin_hint_active = lambda: True                            # Just pinned: the hint keeps it shown.
    bar.pointer(False)
    assert bar.winfo_manager() == "place"


def test_pinned_rest_hides_the_brand_and_controls_without_moving_anything(tk_host):
    from desktop.windows.panel import pinned_debloat

    content = tk.Frame(tk_host)
    brand = tk.Label(content, text="Hearwire")
    brand.pack()
    content.header_brand = brand
    content.window_tools = SimpleNamespace(revealed=False)
    actions = []
    playback = SimpleNamespace(hover_reveal=actions.append)
    tray = SimpleNamespace(pinned=True)
    hook = pinned_debloat(tray, content, playback)
    assert content.hover_reveal is hook
    assert brand.cget("text") == "" and actions == [False]        # Calm companion view at rest.
    hook(True)
    assert brand.cget("text") == "Hearwire" and actions[-1] is True
    hook(False)
    assert brand.cget("text") == "" and actions[-1] is False
    assert pinned_debloat(SimpleNamespace(pinned=False), content, playback) is None   # Unpinned: untouched.


def test_unpinned_panel_keeps_switcher_and_pinned_panel_drops_it():
    import inspect

    from desktop.windows import panel

    source = inspect.getsource(panel.layout_switcher)
    assert 'getattr(tray, "pinned", False)' in source and "motion=hero_motion(theme)" in source
    assert "IconSegmented(" in source and "tooltip=tray.tooltip" in source
    heading = inspect.getsource(panel.PlaybackHeading.__init__)
    assert "pack_propagate(False)" in heading and "CONTROL_ROW" in heading and "WAVE_ROW" in heading


def test_custom_theme_colour_drives_the_wave_and_default_lime_keeps_lavender():
    dark = skin.tokens("dark")
    wave = skin.accent_wave("#F150BA", "dark", dark)
    assert wave["wave"] == "#F150BA" and wave["wave_low"] == skin.mix("#F150BA", dark["surface"], .45)
    light = skin.accent_wave("#F150BA", "light", skin.tokens("light"))
    assert light["wave"] != "#F150BA" and light["wave_low"] != light["wave"]
    assert dark["wave"] == skin.LAVENDER


def test_soft_rule_is_quieter_than_the_hairline():
    for key in skin.SKIN_ORDER:
        t = skin.tokens(key)
        assert t["soft_rule"] not in (t["hairline"], t["surface"])


def test_clear_glass_text_shadow_is_soft_not_a_dark_emboss():
    from PIL import Image

    from desktop.windows.glass_text import SHADOW_ALPHA, shadow_image

    assert SHADOW_ALPHA <= .4
    glyph = Image.new("RGBA", (6, 6), (255, 255, 255, 0))
    glyph.putpixel((3, 3), (255, 255, 255, 255))
    halo = shadow_image(glyph, "#080808", 1)
    assert max(halo.getpixel((x, y))[3] for x in range(halo.width) for y in range(halo.height)
               if (x, y) != (4, 4)) <= round(255 * SHADOW_ALPHA)
