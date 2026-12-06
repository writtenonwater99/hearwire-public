"""The "Make it yours" panel: three glass themes, three layouts, the clean portrait, the smooth wave
ribbon, soft caption highlight, the on-panel layout switcher and the Sound mix EQ.

Tk-free logic runs everywhere; the canvas pieces run under any Tk display (xvfb on Linux)."""
import os
import tkinter as tk

import pytest

from desktop.windows import backdrop, skin


def _luminance(colour):
    def linear(value):
        value /= 255
        return value / 12.92 if value <= .03928 else ((value + .055) / 1.055) ** 2.4
    red, green, blue = map(linear, bytes.fromhex(colour[1:]) if isinstance(colour, str) else colour)
    return .2126 * red + .7152 * green + .0722 * blue


def _contrast(a, b):
    a, b = _luminance(a), _luminance(b)
    return (max(a, b) + .05) / (min(a, b) + .05)


# ------------------------------------------------------------------ themes

def test_three_themes_carry_the_site_tokens_and_defaults():
    assert skin.SKIN_ORDER == ("dark", "light", "clear")
    dark, light, clear = (skin.SKINS[key] for key in skin.SKIN_ORDER)
    assert (dark.label, dark.mode, dark.opacity, dark.surface) == ("Frosted dark", "dark", 70, "#1E1828")
    assert (dark.fg, dark.muted, dark.wave, dark.active, dark.need) == (
        "#FBF7FF", "#C9BED2", "#D9BCFA", "#6BE38B", "#FF9D5C")
    assert (light.label, light.mode, light.opacity, light.surface) == ("Frosted light", "light", 78, "#FAF7FD")
    assert (light.fg, light.muted, light.wave, light.active, light.need) == (
        "#211B29", "#5E556A", "#73459C", "#1D8A46", "#B9500F")
    assert (clear.label, clear.mode, clear.opacity, clear.surface) == ("Clear glass", "dark", 12, "#14101C")
    assert (skin.LIME, skin.LIME_INK, skin.LAVENDER) == ("#EEFF75", "#211B29", "#D9BCFA")
    assert not hasattr(skin, "VOICE_RINGS")             # No ring around the face any more.


@pytest.mark.parametrize("key", skin.SKIN_ORDER)
def test_flat_theme_inks_read_at_four_and_a_half_to_one(key):
    s = skin.SKINS[key]
    for ink in (s.fg, s.muted, s.dim, s.need):
        assert _contrast(ink, s.surface) >= 4.5, (key, ink)
    # The site's emerald is a status tone beside its text label; light's #1D8A46 measures 4.1:1.
    assert _contrast(s.active, s.surface) >= 4
    assert _contrast(skin.LIME_INK, skin.LIME) >= 4.5
    # The lavender segment keeps its plum ink readable on every theme.
    assert _contrast(skin.LIME_INK, skin.LAVENDER) >= 4.5


@pytest.mark.parametrize("key", skin.SKIN_ORDER)
def test_glass_theme_inks_stay_readable_over_the_clearest_acrylic(key):
    """The same worst-case acrylic fixtures as test_windows_backdrop_opacity (Windows 11 build 26300)."""
    mode = skin.SKINS[key].mode
    clearest = {"light": [(218, 218, 218), (243, 243, 243), (252, 214, 214), (205, 252, 205), (217, 217, 252)],
                "dark": [(18, 18, 18), (68, 68, 68), (104, 2, 2), (2, 78, 2), (2, 2, 193)]}[mode]
    base = backdrop.glass_palette(mode, {"bg": "#000000", "fg": "#000000", "muted": "#000000", "dim": "#000000"},
                                  lambda: True)
    dressed = skin.skin_palette(key, mode, base, glass=True)
    assert dressed["bg"] == backdrop.KEYS[mode]          # Only empty surface turns to glass.
    assert dressed["dim"] == backdrop.INKS[mode]["dim"]  # The tuned glass dim ink is kept.
    for ink in ("fg", "muted", "dim"):
        for glass in clearest:
            assert _contrast(dressed[ink], glass) >= 4.5, (key, ink, glass)


def test_skin_palette_dresses_flat_panels_and_leaves_contrast_and_unchosen_alone():
    base = {"bg": "#FFFFFF", "fg": "#000000", "card": "#EEEEEE", "dim": "#666666"}
    dark = skin.skin_palette("dark", "dark", base)
    assert (dark["bg"], dark["fg"], dark["card"], dark["dim"]) == ("#1E1828", "#FBF7FF", "#221D2B", "#A996B8")
    assert dark["lime"] == "#EEFF75" and dark["wave"] == "#D9BCFA" and dark["work_fg"] == "#6BE38B"
    assert skin.skin_palette("light", "light", base)["wave"] == "#73459C"
    assert skin.skin_palette("clear", "dark", base)["bg"] == "#14101C"
    assert skin.skin_palette("dark", "contrast", base) is base     # High Contrast always wins.
    assert skin.skin_palette(None, "dark", base) is base           # Unchosen keeps the classic look.


def test_hero_accents_follow_windows_when_unchosen_and_map_to_system_colours_in_high_contrast():
    colours = {"bg": "#101010", "fg": "#FAFAFA", "muted": "#AAAAAA", "card": "#202020"}
    assert skin.hero_palette(None, "dark", colours)["wave"] == "#D9BCFA"
    assert skin.hero_palette(None, "light", colours)["wave"] == "#73459C"
    contrast = dict(colours, accent="#00FFFF", on_accent="#000000")
    hc = skin.hero_palette("dark", "contrast", contrast)
    assert (hc["lime"], hc["lime_ink"], hc["wave"], hc["active"], hc["need"]) == (
        "#00FFFF", "#000000", "#FAFAFA", "#FAFAFA", "#FAFAFA")
    assert hc["seg_fill"] == "#00FFFF" and hc["seg_ink"] == "#000000"


def test_fresh_installs_open_in_frosted_dark_and_classic_is_an_explicit_choice():
    assert skin.DEFAULT_SKIN == "dark" and skin.SKINS[skin.DEFAULT_SKIN].surface == "#1E1828"
    assert skin.saved_skin({}) == "dark"                                  # Out of the box: Frosted dark.
    assert skin.saved_skin({"appearance": "system"}) == "dark"
    assert skin.saved_skin({"appearance": "light"}) == "light"
    assert skin.saved_skin({"appearance": "dark", "skin": "clear"}) == "clear"
    assert skin.saved_skin({"skin": skin.CLASSIC_SKIN, "appearance": "light"}) is None   # Classic, kept.
    assert skin.saved_skin({"skin": "neon"}) is None
    assert skin.resolve_skin(None, "light") == "light" and skin.resolve_skin("clear", "contrast") is None
    assert skin.skin_mode("clear") == "dark" and skin.skin_mode(None) is None
    assert [skin.default_opacity(key, 50) for key in (*skin.SKIN_ORDER, None)] == [70, 78, 12, 50]


@pytest.mark.parametrize("key", skin.SKIN_ORDER)
def test_each_theme_tints_the_acrylic_with_its_own_glass(key):
    s = skin.SKINS[key]
    assert backdrop.tint_colour(s.mode, key) == s.surface
    # A theme for the other appearance never tints this one; unchosen keeps the original frost.
    other = "light" if s.mode == "dark" else "dark"
    assert backdrop.tint_colour(other, key) == backdrop.TINTS[other][0]
    assert backdrop.tint_colour(s.mode, None) == backdrop.TINTS[s.mode][0]


def test_clear_glass_in_the_solid_fallback_keeps_its_ground_and_a_readable_alpha():
    """Transparency effects off (EnableTransparency=0): no acrylic, the flat panel takes -alpha."""
    flat = backdrop.glass_palette("dark", {"bg": "#0F1217", "fg": "#F3F4F6"}, lambda: False)
    dressed = skin.skin_palette("clear", "dark", flat, glass=False)
    assert dressed["bg"] == "#14101C" and not backdrop.is_glass("dark", dressed)
    assert backdrop.solid_alpha(skin.SKINS["clear"].opacity) == .56
    assert backdrop.solid_alpha(skin.SKINS["dark"].opacity) == .85
    assert backdrop.solid_alpha(skin.SKINS["light"].opacity) == .89
    surface = backdrop.Backdrop(12)
    assert surface.set_skin("clear") is False and surface.skin == "clear"  # Kept for the next attach.
    assert backdrop.Backdrop(0).apply(object(), "dark", dressed) is False   # Stays flat, never raises.


def test_clear_glass_with_acrylic_uses_the_clear_layer_below_the_default():
    layers = backdrop.opacity_layers("dark", skin.SKINS["clear"].opacity)
    assert layers.glass > backdrop.CLEAR_ALPHA["dark"] and layers.shade == 0 and not layers.panel_acrylic
    assert backdrop.opacity_layers("dark", skin.SKINS["dark"].opacity).panel_acrylic


# ------------------------------------------------------------------ layouts

def test_three_layouts_map_onto_the_panel_flags_and_older_settings():
    assert skin.LAYOUT_ORDER == ("portrait", "text", "pill")
    assert [skin.LAYOUTS[key] for key in skin.LAYOUT_ORDER] == ["Portrait", "Text only", "Pill strip"]
    assert skin.saved_layout({}) == "portrait"
    assert skin.saved_layout({"show_portrait": False}) == "text"
    assert skin.saved_layout({"tray_compact": True, "show_portrait": False}) == "pill"
    assert skin.saved_layout({"panel_layout": "text", "tray_compact": True}) == "text"
    assert skin.layout_preferences("pill") == {"panel_layout": "pill", "tray_compact": True, "show_portrait": True}
    assert skin.layout_preferences("text")["show_portrait"] is False
    assert skin.layout_preferences("bogus")["panel_layout"] == "portrait"
    assert [skin.layout_after_resize(c, p) for c, p in ((True, True), (False, True), (False, False))] == [
        "pill", "portrait", "text"]


# ------------------------------------------------------------------ captions

def test_captions_keep_the_soft_whole_line_highlight_and_span_the_panel():
    """No per-word lime chip: the live caption line is lit as a whole by one soft highlight."""
    import inspect

    from desktop.windows import captions, hero

    assert not hasattr(hero, "draw_caption_runs") and not hasattr(hero, "WordCaption")
    assert not hasattr(skin, "caption_runs") and not hasattr(skin, "word_cursor")
    source = inspect.getsource(captions.Captions)
    assert "_diffused_highlight_rgba(canvas_w" in source           # One plate across the canvas width.
    assert "word_row" not in source and "lime" not in source
    assert captions.CAPTION_INSET_DIP <= 8                          # Text starts at the left edge.
    assert 'fill="x"' in inspect.getsource(captions.Captions.__init__)


# ------------------------------------------------------------------ motion + sound mix

def test_wave_ribbon_is_smooth_tapered_and_still_without_motion():
    assert not hasattr(skin, "ring_pulse") and not hasattr(skin, "wave_heights")
    n = skin.RIBBON_SAMPLES
    assert skin.ribbon_envelope(0) == 0 and skin.ribbon_envelope(1) == pytest.approx(0, abs=1e-9)
    assert skin.ribbon_envelope(.5) == pytest.approx(1)
    assert skin.ribbon_amplitude(speaking=False) == skin.RIBBON_IDLE
    assert skin.ribbon_amplitude(speaking=True, motion=False) == skin.RIBBON_STILL
    assert skin.ribbon_amplitude(speaking=True, level=0) < skin.ribbon_amplitude(speaking=True, level=1)
    frames = [skin.wave_ribbon(t / 10, n, amplitude=1) for t in range(20)]
    for frame in frames:
        assert len(frame) == n and all(-1 <= v <= 1 for v in frame)
        assert abs(frame[0]) < .01 and abs(frame[-1]) < .01          # Soft taper: no hard ends.
        # Smooth: neighbouring samples never jump (no blocky bars or noise).
        assert max(abs(b - a) for a, b in zip(frame, frame[1:])) < .25
    assert len({tuple(frame) for frame in frames}) > 15              # It flows over time.
    assert skin.wave_ribbon(0, n, amplitude=.5) == skin.wave_ribbon(0, n, amplitude=.5)
    eased = skin.ribbon_ease(0, 1, 1 / 25)
    assert 0 < eased < .5 and skin.ribbon_ease(0, 1, 10) == pytest.approx(1)


def test_sound_mix_targets_follow_background_level_and_muffle():
    assert skin.mix_targets(False, 20, 100) == (1, 1)                    # Music is untouched between lines.
    assert skin.mix_targets(True, 35, 100) == (.35, pytest.approx(.28))
    assert skin.mix_targets(True, 35, 0) == (.35, 1)
    assert skin.mix_targets(True, 100, 50)[1] == pytest.approx(.64)
    level, cutoff = 1., 1.
    for _ in range(200):
        level, cutoff = skin.mix_step(level, cutoff, (.35, .28), .05)
    assert level == pytest.approx(.35, abs=1e-3) and cutoff == pytest.approx(.28, abs=1e-3)
    assert [skin.mix_speaking(t) for t in (0, 1.7, 4.7, 4.9, 6.4 + 2)] == [False, True, True, False, True]


def test_lowpass_curve_is_flat_when_open_and_rolls_off_at_the_cutoff():
    open_line = skin.lowpass_curve(1, 1, 240, 72)
    assert open_line == [(0, 8), (240, 8)]
    lowered = skin.lowpass_curve(.35, 1, 240, 72)
    assert lowered[0][1] == pytest.approx(8 + .65 * 30)
    muffled = skin.lowpass_curve(.35, .28, 240, 72)
    knee = .28 * 240
    assert muffled[1] == (pytest.approx(knee - 14), pytest.approx(8 + .65 * 30))
    assert muffled[-1] == (240, 64)
    assert all(b[0] >= a[0] for a, b in zip(muffled, muffled[1:]))      # Left to right, no loops.
    half = skin.lowpass_curve(.35, .64, 480, 144)                        # Scales with the canvas.
    assert half[1][0] == pytest.approx((.64 * 240 - 14) * 2)
    assert skin.cutoff_text(1) == "20 kHz" and skin.cutoff_text(.28) == "0.9 kHz"
    bars = skin.mix_bars(1.3, .35, .28)
    assert len(bars) == skin.MIX_BARS and all(.04 <= bar <= 1 for bar in bars)
    assert sum(bars[-8:]) < sum(skin.mix_bars(1.3, .35, 1)[-8:])        # The highs are cut.


def test_inbox_sections_group_pinned_working_and_needs_you():
    rows = [dict(origin="pc", thread="a", name="Budget app", pinned=True, phase="working", agent="claude"),
            dict(origin="pc", thread="b", name="Landing page", phase="working"),
            dict(origin="pc", thread="c", name="Mobile app", phase="needs"),
            dict(origin="pc", thread="d", name="Docs", status="new_reply"),
            dict(origin="pc", thread="e", name="Idle"),
            dict(origin="pc", thread="f", name="Child", phase="needs", subagent=True),
            dict(origin="pc", thread="g", name="Old", phase="needs", archived=True)]
    sections = skin.inbox_sections(rows)
    assert [(name, [row["thread"] for row in items]) for name, items in sections] == [
        ("PINNED & ACTIVE", ["a"]), ("WORKING", ["b"]), ("NEEDS YOU", ["c", "d"])]
    assert [skin.inbox_status(row) for row in rows[:5]] == ["Working", "Working", "Needs you", "Needs you", "Idle"]
    assert sum(len(items) for _name, items in skin.inbox_sections(rows * 3)) == skin.INBOX_LIMIT
    assert skin.inbox_sections(None) == []


# ------------------------------------------------------------------ canvas pieces (any Tk display)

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


def _palette(key="dark"):
    return skin.skin_palette(key, skin.SKINS[key].mode, {"bg": "#000000", "fg": "#000000", "card_line": "#333333"})


def _fills(canvas):
    """Every ink on a canvas: item fills plus the tone of each anti-aliased surface image."""
    fills = {canvas.itemcget(item, "fill").upper() for item in canvas.find_all()
             if canvas.type(item) in ("polygon", "rectangle", "line", "text")}
    return fills | {tag[5:].upper() for item in canvas.find_all() for tag in canvas.gettags(item)
                    if tag.startswith("fill:")}


@pytest.mark.parametrize("voice", ["Bella", "Diana"])
def test_voice_face_is_a_clean_circle_without_ring_or_badge(tk_host, voice):
    from desktop.windows.hero import VoiceFace

    face = VoiceFace(tk_host, _palette(), size=86, voice=voice, motion=lambda: True)
    portrait = tk.Label(tk_host, text="face")
    face.host(portrait)
    face.host(portrait)                       # Idempotent: a rebuild never doubles the window item.
    assert len(face.canvas.find_withtag("face")) == 1
    face.set_speaking(True)
    face.set_voice("Diana")
    assert face.canvas.find_withtag("ring") == () and face.canvas.find_withtag("badge") == ()
    assert [face.canvas.type(item) for item in face.canvas.find_all()] == ["window"]
    assert face.width == 86 + 2 * face.margin and face.margin <= 4


def _contrast_palette():
    colours = {"bg": "#000000", "fg": "#FFFFFF", "muted": "#FFFFFF", "card": "#000000",
               "accent": "#00FFFF", "on_accent": "#000000"}
    return skin.hero_palette(None, "contrast", colours)


@pytest.mark.parametrize("key,ink", [("dark", "#D9BCFA"), ("light", "#73459C"), ("clear", "#D9BCFA"),
                                     ("contrast", "#FFFFFF")])
def test_wave_ribbon_draws_smooth_strands_in_the_theme_colour(tk_host, key, ink):
    from desktop.windows.hero import WaveRibbon

    palette = _contrast_palette() if key == "contrast" else _palette(key)
    wave = WaveRibbon(tk_host, palette, width=124, height=26, motion=lambda: True)
    lines = wave.canvas.find_withtag("wave")
    assert [wave.canvas.type(item) for item in lines] == ["line", "line"]
    assert all(wave.canvas.itemcget(item, "smooth") in ("1", "true", "bezier") for item in lines)
    from desktop.windows.surfaces import grounds

    ground = grounds(palette)[0]
    # At rest the front strand is the theme's wave at a soft idle opacity.
    resting = skin.mix(ink, ground, skin.RIBBON_IDLE_OPACITY)
    assert wave.canvas.itemcget(lines[-1], "fill").upper() == resting
    assert not [item for item in wave.canvas.find_all() if wave.canvas.type(item) in ("rectangle", "polygon")]
    assert wave.amplitude == skin.RIBBON_IDLE and wave.presence == 0
    wave.set_speaking(True)
    shapes, amplitudes = set(), []
    for t in range(12):
        wave.last = None if t == 0 else wave.last - .04
        wave.frame(t / 7, True)
        shapes.add(tuple(wave.points))
        amplitudes.append(wave.amplitude)
    # A ~400 ms cubic ease-out: it swells steadily, never overshoots, and lands at full ink.
    assert len(shapes) > 4 and wave.amplitude > skin.RIBBON_IDLE
    assert amplitudes == sorted(amplitudes) and amplitudes[0] == skin.RIBBON_IDLE
    assert wave.presence > .99 and wave.canvas.itemcget(wave.canvas.find_withtag("wave")[-1], "fill").upper() == ink
    wave.set_speaking(False)                                                # Settles out the same way.
    settling = []
    for t in range(12):
        wave.last = None if t == 0 else wave.last - .04
        wave.frame(t / 7, True)
        settling.append(wave.presence)
    assert settling == sorted(settling, reverse=True) and settling[-1] < .01 and not wave.wants_motion()
    wave.set_speaking(True)
    wave.frame(0, False)                                                    # Reduce Motion: one still curve.
    assert wave.amplitude == skin.RIBBON_STILL
    assert wave.points == skin.wave_ribbon(0, wave.samples, amplitude=skin.RIBBON_STILL)


def test_header_has_no_online_dot_or_agent_pill():
    import inspect

    from desktop.windows import panel

    source = inspect.getsource(panel.render_header)
    assert "●" not in source and "Pill" not in source and "agent_pill" not in source
    assert not hasattr(panel, "agent_name")


def test_mute_and_skip_stay_icon_only_with_tooltips():
    import inspect

    from desktop.windows import panel

    source = inspect.getsource(panel.output_controls)
    assert "text_image(theme, name" not in source                  # No "Mute"/"Skip" words drawn.
    assert source.count("tray.tooltip(control, name)") == 2         # Both paths keep the tooltip.


class _Theme:
    def __init__(self, root):
        self.root, self.hero_colors = root, skin.hero_palette("dark", "dark", _palette())

    @staticmethod
    def px(value):
        return value

    @staticmethod
    def text_font(size, strong=False):
        return ("TkDefaultFont", size, "bold") if strong else ("TkDefaultFont", size)


def test_layout_switcher_is_a_compact_icon_pill_in_the_header(tk_host):
    from types import SimpleNamespace

    from desktop.windows import panel

    picked, queued, tips = [], [], []
    app = SimpleNamespace(panel_layout=lambda: "portrait", set_panel_layout=picked.append)
    tray = SimpleNamespace(controller=app, root=SimpleNamespace(theme=_Theme(tk_host)), pinned=False,
                           tooltip=lambda widget, text: tips.append(text), _select=queued.append)
    bar = tk.Frame(tk_host)
    frame = panel.layout_switcher(tray, bar)
    switcher = frame.switcher
    assert [label for _key, label, _glyph in switcher.options] == ["Portrait", "Text only", "Pill strip"]
    assert switcher.accessible_value == "Portrait" and frame.accessible_name == "Layout"
    assert frame.focus_key == "panel-layout" and str(frame.cget("takefocus")) in ("1", "True")
    # Icon-only: no canvas text anywhere, one image slice per option, each with its own tooltip.
    assert len(switcher.canvases) == 3
    assert all(canvas.find_withtag("all") and all(canvas.type(item) == "image" for item in canvas.find_all())
               for canvas in switcher.canvases)
    assert tips == ["Portrait", "Text only", "Pill strip"]
    # Compact: far narrower than the old full-width text bar and only header height.
    assert switcher.width <= 3 * 24 + 4 * 2 and switcher.height == 22
    art = switcher.art()
    assert art.size == (switcher.width, switcher.height) and art.mode == "RGBA"
    switcher.pick("portrait")
    assert queued == []                                            # Re-picking the current one does nothing.
    switcher.move(1)
    switcher.click("pill")
    for action in queued:
        action()
    assert picked == ["text", "pill"]
    tray.pinned = True
    assert panel.layout_switcher(tray, bar) is None                # A pinned panel keeps only its pin.


def test_layout_glyphs_are_distinct_supersampled_icons():
    from desktop.windows.hero import layout_glyph

    glyphs = {kind: layout_glyph(kind, 14, "#FFFFFF") for kind in ("portrait", "text", "pill")}
    assert all(image.size == (14, 14) and image.mode == "RGBA" for image in glyphs.values())
    alphas = {kind: image.getchannel("A").tobytes() for kind, image in glyphs.items()}
    assert len(set(alphas.values())) == 3
    # Anti-aliased edges, not hard 0/255 pixels.
    assert any(0 < value < 255 for value in alphas["portrait"])


def test_layout_switcher_sits_in_the_header_left_of_the_pin_not_between_wave_and_captions():
    import inspect

    from desktop.windows import panel

    tools = inspect.getsource(panel.window_tools)
    assert "layout_switcher(tray, bar)" in tools
    assert tools.index("bar.layouts") < tools.index("bar.pin = pin_button")
    assert "layout_switcher(" not in inspect.getsource(panel.output_controls)
    assert "import IconSegmented" in inspect.getsource(panel.layout_switcher)
    assert "import Segmented" not in inspect.getsource(panel.layout_switcher)


def test_set_panel_layout_saves_the_flags_and_rebuilds_once():
    from types import SimpleNamespace

    from desktop.windows.app import App

    events = []

    class Tray:
        compact, popup, rendered = False, object(), "home"

        def set_compact(self, compact):
            events.append(("compact", compact))
            self.compact = compact

        def refresh_top(self):
            events.append(("refresh",))

        def fit_panel(self):
            events.append(("fit",))

    host = SimpleNamespace(root=SimpleNamespace(show_portrait=True), tray=Tray(), talk_press=None)
    host.panel_layout = lambda: App.panel_layout(host)
    host.save_panel_preferences = lambda **changes: events.append(("save", changes))
    assert App.set_panel_layout(host, "portrait") is False and events == []
    assert App.set_panel_layout(host, "text") is True
    assert events == [("save", {"show_portrait": False, "tray_compact": False, "panel_layout": "text"}), ("refresh",), ("fit",)]
    assert host.root.show_portrait is False and host.tray.rendered is None
    events.clear()
    assert App.set_panel_layout(host, "pill") is True
    assert events == [("save", {"show_portrait": False, "tray_compact": True, "panel_layout": "pill"}), ("compact", True)]
    events.clear()
    assert App.set_panel_layout(host, "portrait") is True
    assert events == [("save", {"show_portrait": None, "tray_compact": False, "panel_layout": None}), ("compact", False)]
    assert App.set_panel_layout(host, "bogus") is False


def test_inbox_preview_rows_open_their_thread(tk_host):
    from desktop.windows.hero import InboxPreview

    opened = []
    rows = [dict(origin="pc", thread="a", name="Budget app", pinned=True, phase="working"),
            dict(origin="pc", thread="c", name="Mobile app", phase="needs")]
    preview = InboxPreview(tk_host, _palette(), rows, width=320, on_open=opened.append)
    texts = [preview.canvas.itemcget(item, "text") for item in preview.canvas.find_all()
             if preview.canvas.type(item) == "text"]
    assert texts == ["PINNED & ACTIVE", "Budget app", "Working", "NEEDS YOU", "Mobile app", "Needs you"]
    status = {preview.canvas.itemcget(item, "text"): preview.canvas.itemcget(item, "fill").upper()
              for item in preview.canvas.find_all() if preview.canvas.type(item) == "text"}
    assert status["Working"] == "#6BE38B" and status["Needs you"] == "#FF9D5C"
    top, bottom, _row = preview.hits[1]
    preview.click(type("Event", (), {"y": (top + bottom) // 2})())
    assert opened == [rows[1]]
    assert preview.update([]) is False and preview.hits == []


def test_pill_and_segmented_controls(tk_host):
    from desktop.windows.hero import Pill, Segmented

    pill = Pill(tk_host, _palette(), "Claude Code", fill="chip", ink="muted")
    assert {"#352F3E", "#C9BED2"} <= _fills(pill.canvas)
    choice = tk.StringVar(master=tk_host, value="dark")
    picked = []
    seg = Segmented(tk_host, skin.hero_palette("dark", "dark", _palette()),
                    [(key, skin.SKINS[key].label) for key in skin.SKIN_ORDER], choice, on_pick=picked.append,
                    name="Theme")
    assert seg.accessible_value == "Frosted dark" and "#D9BCFA" in _fills(seg.canvas)
    seg.move(1)
    seg.move(1)
    seg.move(1)
    assert choice.get() == "clear" and picked == ["light", "clear", "clear"]
    x1, x2, key = seg.hits[1]
    seg.click(type("Event", (), {"x": (x1 + x2) / 2})())
    assert choice.get() == "light" and seg.accessible_value == "Frosted light"


def test_mix_eq_canvas_follows_the_sliders_live(tk_host):
    from desktop.windows.hero import MixEQ

    level, muffle = tk.IntVar(master=tk_host, value=35), tk.IntVar(master=tk_host, value=100)
    eq = MixEQ(tk_host, _palette(), level=level.get, muffle=muffle.get, width=280, height=72,
               motion=lambda: False)
    bars = [item for item in eq.canvas.find_all() if eq.canvas.type(item) == "rectangle"]
    assert len(bars) == skin.MIX_BARS
    line = eq.canvas.find_withtag("lowpass")
    assert len(line) == 1 and eq.canvas.itemcget(line[0], "fill").upper() == "#EEFF75"
    assert (eq.level, eq.cutoff) == (pytest.approx(.35), pytest.approx(.28))
    assert eq.readout.startswith("Music 35%") and "0.9 kHz" in eq.readout and eq.readout.endswith("Speaking")
    knee = eq.curve[1][0]
    muffle.set(0)
    eq.settle()
    assert eq.cutoff == 1 and len(eq.curve) == 2 and "20 kHz" in eq.readout   # Highs open: flat line.
    level.set(80)
    muffle.set(50)
    eq.settle()
    assert eq.readout.startswith("Music 80%") and eq.curve[1][0] > knee      # The knee moves right.
    # Animated: music eases down only while Bella speaks in the 6.4 s cycle.
    moving = MixEQ(tk_host, _palette(), level=lambda: 20, muffle=lambda: 100, motion=lambda: True)
    moving.t, moving.level, moving.cutoff = 0., 1., 1.
    moving.last = None
    moving.frame(0, True)
    assert not moving.speaking and moving.level == 1
    moving.t = 2.0
    for _ in range(40):
        moving.last -= .05
        moving.frame(0, True)
    assert moving.speaking and moving.level < .4 and moving.cutoff < .4


def test_mix_eq_hands_its_readout_to_a_host_label(tk_host):
    from desktop.windows.hero import MixEQ

    shown = []
    eq = MixEQ(tk_host, _palette(), level=lambda: 50, muffle=lambda: 0, height=72, motion=lambda: False,
               on_readout=shown.append)
    assert int(eq.canvas.cget("height")) == 72                     # No text drawn on the canvas.
    assert not [item for item in eq.canvas.find_all() if eq.canvas.type(item) == "text"]
    assert shown == ["Music 50%  ·  Cutoff 20 kHz  ·  Speaking"]
    eq.settle()
    assert len(shown) == 1                                         # Unchanged text is not re-sent.


@pytest.mark.parametrize("key", ["dark", "light", "clear"])
def test_idle_wave_is_one_clean_strand_with_no_dark_back_blob(tk_host, key):
    from desktop.windows.hero import WaveRibbon

    wave = WaveRibbon(tk_host, _palette(key), width=80, height=26, motion=lambda: True)
    back, front = wave.canvas.find_withtag("wave")
    assert wave.canvas.itemcget(back, "state") == "hidden" and wave.canvas.itemcget(front, "state") == "normal"
    wave.set_speaking(True)
    wave.frame(0, False)
    back, front = wave.canvas.find_withtag("wave")
    assert wave.canvas.itemcget(back, "state") == "normal"
    if key == "clear":
        # Clear glass never mixes the back strand toward the opaque dark ground.
        assert wave.canvas.itemcget(back, "fill").upper() == skin.SKINS["clear"].wave_low.upper()


def test_wave_ribbon_stretches_to_its_column(tk_host):
    from desktop.windows.hero import WaveRibbon

    tk_host.deiconify()
    tk_host.geometry("400x60")
    wave = WaveRibbon(tk_host, _palette("dark"), width=80, height=26, motion=lambda: False)
    wave.canvas.pack(fill="x", expand=True)
    tk_host.update()
    assert wave.ribbon_w == wave.canvas.winfo_width() > 80
    coords = wave.canvas.coords(wave.canvas.find_withtag("wave")[-1])
    assert max(coords[0::2]) > wave.canvas.winfo_width() - 4
    from types import SimpleNamespace

    wave.resize(SimpleNamespace(width=20))
    assert wave.ribbon_w == 80                     # Never narrower than its minimum.
    tk_host.withdraw()


def test_panel_copy_never_names_the_voice_and_pinned_note_is_quiet():
    import inspect

    from desktop.windows import captions, panel

    heading = inspect.getsource(panel.PlaybackHeading)
    for loud in ('"Ready"', "speaks on", "Tap {", 'playback_voice_name"], selected'):
        assert loud not in heading
    assert '"Tap to stop and review"' in heading and '"Tap to stop"' in heading
    assert captions.PLACEHOLDER_TEXT == "Captions appear here" and captions.PLACEHOLDER_SIZE == 12
    # Build 11: the PINNED note lives in the pinned bottom bar, never in the hero icon row.
    assert '"PINNED"' not in inspect.getsource(panel.output_controls)
    note = inspect.getsource(panel.pinned_note)
    assert '"PINNED"' in note and "theme.text_font(10)" in note and "mono_font" not in note
    # A pinned heading ends without a closing rule; the rule itself is one physical pixel.
    assert 'if not getattr(tray, "pinned", False):' in heading
    from pathlib import Path

    theme_source = (Path(captions.__file__).with_name("theme.py")).read_text(encoding="utf-8")
    assert 'ttk.Frame(parent, height=1, style="Rule.TFrame")' in theme_source


def test_build11_hero_keeps_thread_title_and_puts_the_wave_beneath_it():
    import inspect

    from desktop.windows import panel

    assert panel.thread_title("  Read Hearwire Project Handoff ") == "Read Hearwire Project Handoff"
    assert panel.thread_title("Ready") == panel.thread_title(" ready ") == panel.thread_title(None) == ""
    heading = inspect.getsource(panel.PlaybackHeading)
    # Idle keeps the last routed thread named beside the portrait.
    assert '("Last routed", routed)' in heading and "hero_title_font" in heading
    # The wave is a full-width body row right after the hero row, not inside the text column.
    assert "WaveRibbon(body," in heading and "after=self.surface" in heading
    assert "WaveRibbon(text," not in heading
    # Build 12: nothing sits between the wave and the captions; the inbox anchors on the hero itself.
    assert "layout_switcher(" not in inspect.getsource(panel.output_controls)
    assert "heading=playback.anchor" in inspect.getsource(panel.render)
    # A compact top bar so the portrait starts near the top.
    header = inspect.getsource(panel.render_header)
    assert "px(10)" not in header and "text_font(15" not in header


def test_glass_ink_flush_survives_a_destroyed_widget_and_hides_every_live_native_copy(tk_host):
    """Build 12: a widget torn down mid-rebuild used to raise TclError out of the flush, leaving the
    native "Captions appear here" / "PINNED" ink visible under its layered copy (doubled text)."""
    from types import SimpleNamespace

    from PIL import Image

    from desktop.windows.glass_ink import GlassInk

    tk_host.deiconify()
    tk_host.geometry("200x120+0+0")
    theme = SimpleNamespace(root=tk_host, glass_text_active=lambda: True, defer=None,
                            backdrop=SimpleNamespace(hwnd=1))
    ink = GlassInk(theme)
    ink.layer = SimpleNamespace(paint=lambda *_args: True, close=lambda: None)
    dead = tk.Canvas(tk_host, width=40, height=20)
    live = tk.Canvas(tk_host, width=80, height=20)
    dead.pack()
    live.pack()
    tk_host.update()
    states = {}
    art = Image.new("RGBA", (10, 10), (255, 255, 255, 255))

    def present(name):
        def show(layered):
            widget = dead if name == "dead" else live
            widget.configure(background="#000000")       # A Tk call: raises once the widget is gone.
            states[name] = layered
        return show

    ink.set(dead, "a", art, lambda image: (dead.winfo_rootx(), dead.winfo_rooty()), present("dead"))
    ink.set(live, "b", art, lambda image: (live.winfo_rootx(), live.winfo_rooty()), present("live"))
    # Simulate the rebuild race: the widget is gone but its <Destroy> cleanup never ran.
    dead.unbind("<Destroy>")
    dead.destroy()
    ink.pending = False
    ink.flush()                                                 # Must not raise TclError.
    assert states == {"live": True}                            # The live label shows exactly one copy.
    assert all(key[0] is live for key in ink.entries) and ink.shown == {(live, "b")}
    ink.close()
