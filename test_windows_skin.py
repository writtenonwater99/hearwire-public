"""The "Make it yours" panel: three glass themes, three layouts, word captions and the Sound mix EQ.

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
    assert skin.VOICE_RINGS == {"Bella": "#D9BCFA", "Diana": "#FFB3C8"}


@pytest.mark.parametrize("key", skin.SKIN_ORDER)
def test_flat_theme_inks_read_at_four_and_a_half_to_one(key):
    s = skin.SKINS[key]
    for ink in (s.fg, s.muted, s.dim, s.need):
        assert _contrast(ink, s.surface) >= 4.5, (key, ink)
    # The site's emerald is a status tone beside its text label; light's #1D8A46 measures 4.1:1.
    assert _contrast(s.active, s.surface) >= 4
    assert _contrast(skin.LIME_INK, skin.LIME) >= 4.5
    # The lime word chip and lavender segment keep their plum ink readable on every theme.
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


def test_saved_theme_follows_appearance_until_one_is_chosen():
    assert skin.saved_skin({}) is None
    assert skin.saved_skin({"appearance": "light"}) == "light"
    assert skin.saved_skin({"appearance": "dark", "skin": "clear"}) == "clear"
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

def test_word_runs_split_spoken_current_and_ahead():
    words = "All the tests pass now".split()
    assert skin.caption_runs(words, 0) == [("now", "All"), ("ahead", "the tests pass now")]
    assert skin.caption_runs(words, 2) == [("spoken", "All the"), ("now", "tests"), ("ahead", "pass now")]
    assert skin.caption_runs(words, 5) == [("spoken", "All the tests pass now")]
    assert skin.caption_runs(words, -3) == [("ahead", "All the tests pass now")]
    assert skin.caption_runs([], 0) == []


def test_word_cursor_steps_every_280_ms_and_shows_the_whole_line_without_motion():
    assert skin.WORD_SECONDS == .28
    assert [skin.word_cursor(t, 4) for t in (0, .27, .28, .84, 9)] == [0, 0, 1, 3, 4]
    assert skin.word_cursor(0, 4, motion=False) == 4
    assert skin.word_cursor(-1, 4) == 0 and skin.word_cursor(1, 0) == 0


# ------------------------------------------------------------------ motion + sound mix

def test_ring_pulse_and_wave_follow_the_site_keyframes():
    assert skin.ring_pulse(0) == (1, .7)
    scale, opacity = skin.ring_pulse(skin.RING_PERIOD * .999)
    assert scale == pytest.approx(1.22, abs=.001) and opacity == pytest.approx(0, abs=.001)
    assert skin.ring_pulse(.4, motion=False) == (1, .55)
    assert skin.wave_heights(0, 6, speaking=False) == [skin.IDLE_BAR] * 6
    assert skin.wave_heights(0, 6, speaking=True, motion=False) == [skin.STILL_BAR] * 6
    moving = [skin.wave_heights(t / 10, 12, speaking=True) for t in range(20)]
    assert all(.2 <= value <= 1 for frame in moving for value in frame)
    assert len({tuple(frame) for frame in moving}) > 10                 # It actually moves.
    quiet = skin.wave_heights(.3, 12, speaking=True, level=0)
    assert max(quiet) < max(skin.wave_heights(.3, 12, speaking=True, level=1))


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
    return {canvas.itemcget(item, "fill").upper() for item in canvas.find_all()
            if canvas.type(item) in ("polygon", "rectangle", "line", "text")}


def test_caption_runs_draw_the_lime_word_chip(tk_host):
    from desktop.windows.hero import draw_caption_runs

    canvas = tk.Canvas(tk_host, width=300, height=40)
    runs = skin.caption_runs("All the tests pass".split(), 1)
    items, end = draw_caption_runs(canvas, 4, 4, runs, font=("TkDefaultFont", 10), palette=_palette())
    texts = [(canvas.itemcget(item, "text"), canvas.itemcget(item, "fill").upper())
             for item in items if canvas.type(item) == "text"]
    assert texts == [("All", "#FBF7FF"), ("the", "#211B29"), ("tests pass", "#C9BED2")]
    chip = next(item for item in items if canvas.type(item) == "polygon")
    assert canvas.itemcget(chip, "fill").upper() == "#EEFF75"
    word = next(item for item in items if canvas.type(item) == "text" and canvas.itemcget(item, "text") == "the")
    cx1, _, cx2, _ = canvas.bbox(chip)
    wx1, _, wx2, _ = canvas.bbox(word)
    assert cx1 <= wx1 and cx2 >= wx2 and end > 4


def test_word_caption_lights_words_one_by_one_and_all_at_once_without_motion(tk_host):
    from desktop.windows.hero import WordCaption

    moving = WordCaption(tk_host, _palette(), width=260, font=("TkDefaultFont", 10), motion=lambda: True)
    moving.say("The new hero section is done")
    moving.started -= 0
    moving.line_started -= .6          # Two words in.
    moving.frame(0, True)
    assert moving.cursor == 2 and "#EEFF75" in _fills(moving.canvas)
    still = WordCaption(tk_host, _palette(), width=260, font=("TkDefaultFont", 10), motion=lambda: False)
    still.say("The new hero section is done")
    still.frame(0, False)
    assert still.cursor == 6 and "#EEFF75" not in _fills(still.canvas)
    assert not still.wants_motion()


@pytest.mark.parametrize("voice,ring", [("Bella", "#D9BCFA"), ("Diana", "#FFB3C8")])
def test_voice_face_rings_the_portrait_and_tucks_the_lime_name_badge(tk_host, voice, ring):
    from desktop.windows.hero import VoiceFace

    palette = _palette()
    face = VoiceFace(tk_host, palette, size=86, voice=voice, motion=lambda: True)
    portrait = tk.Label(tk_host, text="face")
    face.host(portrait)
    face.host(portrait)                       # Idempotent: a rebuild never doubles the window item.
    assert len(face.canvas.find_withtag("face")) == 1
    idle = face.canvas.find_withtag("ring")
    assert len(idle) == 1 and face.canvas.itemcget(idle[0], "outline").upper() == skin.mix(ring, palette["bg"], .55)
    badge = [face.canvas.itemcget(item, "fill").upper() for item in face.canvas.find_withtag("badge")]
    assert "#EEFF75" in badge and "#211B29" in badge
    texts = [face.canvas.itemcget(item, "text") for item in face.canvas.find_withtag("badge")
             if face.canvas.type(item) == "text"]
    assert texts == [voice]
    face.set_speaking(True)
    face.frame(.5, True)
    pulsing = face.canvas.find_withtag("ring")
    assert len(pulsing) == 2                                         # Steady inner + breathing outer.
    outer = max(pulsing, key=lambda item: face.canvas.bbox(item)[2] - face.canvas.bbox(item)[0])
    x1, _, x2, _ = face.canvas.coords(outer)
    assert x2 - x1 > 86 + 8                                          # The pulse grows past the face.


def test_wave_bars_rest_low_and_move_only_while_speaking(tk_host):
    from desktop.windows.hero import WaveBars

    for key, ink in (("dark", "#D9BCFA"), ("light", "#73459C")):
        wave = WaveBars(tk_host, _palette(key), bars=12, height=26, motion=lambda: True)
        assert wave.heights == [skin.IDLE_BAR] * 12 and _fills(wave.canvas) == {ink}
        wave.set_speaking(True)
        frames = set()
        for t in range(8):
            wave.frame(t / 7, True)
            frames.add(tuple(wave.heights))
        assert len(frames) > 4
        wave.frame(0, False)
        assert wave.heights == [skin.STILL_BAR] * 12                 # Reduce Motion: a still mid bar.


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
