"""The panel's three glass themes and three layouts, matched to hearwire.com's "Make it yours".

Tk-free and Windows-free, so every token, default and curve here is checked on any host.
Colours and timings come from hearwire-site customize.css / customize.js:

* Frosted dark  (default 70 %): plum-charcoal glass rgb(30 24 40), lavender + lime accents.
* Frosted light (default 78 %): lavender-white glass rgb(250 247 253), deep plum ink.
* Clear glass   (default 12 %): the dark inks over an ultra-thin rgb(20 16 28) glass.

High Contrast never takes a skin: `skin_palette` returns the contrast palette untouched.
"""
from math import cos, exp, pi, sin
from typing import NamedTuple

LIME = "#EEFF75"
LIME_INK = "#211B29"
LAVENDER = "#D9BCFA"
VOICE_RINGS = {"Bella": LAVENDER, "Diana": "#FFB3C8"}


class Skin(NamedTuple):
    key: str
    label: str
    mode: str            # The Windows appearance the skin draws on: "light" or "dark".
    opacity: int         # The glass default on the 0-100 backdrop slider.
    surface: str         # Glass tint and the flat (no transparency) panel ground.
    fg: str
    muted: str
    dim: str
    card: str
    hover: str
    pressed: str
    line: str
    control_line: str
    wave: str
    wave_low: str
    active: str          # Online dot, working rows ("emerald").
    need: str            # Needs You rows ("amber").
    chip: str            # Agent pill, Mute/Skip buttons, selected inbox row: ink at ~10 % over the surface.


SKINS = {
    "dark": Skin("dark", "Frosted dark", "dark", 70, "#1E1828",
                 fg="#FBF7FF", muted="#C9BED2", dim="#A996B8", card="#221D2B", hover="#2E2638", pressed="#3A3144",
                 line="#3D3447", control_line="#594B66", wave=LAVENDER, wave_low="#7D5FA0",
                 active="#6BE38B", need="#FF9D5C", chip="#352F3E"),
    "light": Skin("light", "Frosted light", "light", 78, "#FAF7FD",
                  fg="#211B29", muted="#5E556A", dim="#6B6177", card="#F1ECF6", hover="#EAE3F1", pressed="#E0D7EA",
                  line="#E2DAEA", control_line="#CFC4DA", wave="#73459C", wave_low="#B79BD0",
                  active="#1D8A46", need="#B9500F", chip="#EBE8EE"),
    "clear": Skin("clear", "Clear glass", "dark", 12, "#14101C",
                  fg="#FBF7FF", muted="#C9BED2", dim="#A996B8", card="#1A1524", hover="#251E30", pressed="#31283D",
                  line="#3D3447", control_line="#594B66", wave=LAVENDER, wave_low="#7D5FA0",
                  active="#6BE38B", need="#FF9D5C", chip="#2C2833"),
}
SKIN_ORDER = ("dark", "light", "clear")
SKIN_KEY = "skin"

LAYOUTS = {"portrait": "Portrait", "text": "Text only", "pill": "Pill strip"}
LAYOUT_ORDER = ("portrait", "text", "pill")
LAYOUT_KEY = "panel_layout"


def skin_key(value):
    return value if isinstance(value, str) and value in SKINS else None


def saved_skin(settings):
    """The owner's theme, or None to follow Windows' light/dark (the pre-skin "System" choice)."""
    chosen = skin_key(settings.get(SKIN_KEY))
    if chosen:
        return chosen
    appearance = settings.get("appearance")
    return appearance if appearance in ("light", "dark") else None


def resolve_skin(skin, mode):
    """The skin actually drawn for a Windows `mode`. High Contrast always wins."""
    if mode == "contrast":
        return None
    if skin in SKINS:
        return skin
    return mode if mode in SKINS else "dark"


def skin_mode(skin):
    return SKINS[skin].mode if skin in SKINS else None


def default_opacity(skin, fallback):
    return SKINS[skin].opacity if skin in SKINS else fallback


def tokens(skin):
    s = SKINS[skin]
    return dict(skin=skin, surface=s.surface, wave=s.wave, wave_low=s.wave_low, lime=LIME, lime_ink=LIME_INK,
                chip=s.chip, active=s.active, need=s.need, seg_fill=LAVENDER, seg_ink=LIME_INK,
                # .hwc-seg track and the .hwc-eq well (#120f17 -> #1b1622, line #2f2839).
                track="#EDE7F3" if s.mode == "light" else "#17131E",
                track_line="#D9CFE3" if s.mode == "light" else "#2F2839",
                eq_ground="#16121D", eq_line="#2F2839", eq_low="#7D5FA0", eq_high=LAVENDER)


def skin_palette(skin, mode, palette, *, glass=False):
    """`palette` dressed in the owner's chosen `skin`; unchanged when none is chosen or in High Contrast.

    Glass keeps its colour key `bg` (so only empty surface turns to glass) and its 4.5:1 `dim` ink."""
    if mode == "contrast" or skin not in SKINS:
        return palette
    s = SKINS[skin]
    dressed = dict(palette, fg=s.fg, muted=s.muted, card=s.card, hover=s.hover, pressed=s.pressed,
                   border=s.line, card_line=s.line, control_line=s.control_line, field_line=s.control_line,
                   work_fg=s.active, need_fg=s.need, **tokens(skin))
    if not glass:
        dressed.update(bg=s.surface, dim=s.dim)
    return dressed


def hero_palette(skin, mode, colors):
    """Colours for the hero pieces (ring, badge, waveform, chips, inbox) on the live palette.

    Without a chosen skin the accents follow Windows' light/dark; High Contrast maps every accent
    to the system's own highlight and text colours so nothing relies on the brand palette."""
    if mode == "contrast":
        return dict(colors, skin=None, surface=colors["bg"], wave=colors["fg"], wave_low=colors["fg"],
                    lime=colors.get("accent", colors["fg"]), lime_ink=colors.get("on_accent", colors["bg"]),
                    chip=colors.get("card", colors["bg"]), active=colors["fg"], need=colors["fg"],
                    seg_fill=colors.get("accent", colors["fg"]), seg_ink=colors.get("on_accent", colors["bg"]),
                    track=colors["bg"], track_line=colors["fg"], eq_ground=colors["bg"], eq_line=colors["fg"],
                    eq_low=colors["fg"], eq_high=colors["fg"])
    if "lime" in colors:
        return dict(colors)
    return dict(colors, **tokens(resolve_skin(skin, mode)))


def saved_layout(settings):
    """Portrait, Text only or Pill strip. Older tray.json files map from their compact/portrait flags."""
    value = settings.get(LAYOUT_KEY)
    if value in LAYOUTS:
        return value
    if settings.get("tray_compact") is True:
        return "pill"
    return "text" if settings.get("show_portrait") is False else "portrait"


def layout_preferences(layout):
    """The flags the existing panel reads for a layout; `show_portrait` absent means shown."""
    layout = layout if layout in LAYOUTS else "portrait"
    return {LAYOUT_KEY: layout, "tray_compact": layout == "pill", "show_portrait": layout != "text"}


def layout_after_resize(compact, show_portrait):
    """The layout once the size button collapses to the strip or expands back."""
    return "pill" if compact else ("portrait" if show_portrait else "text")


# ---------------------------------------------------------------- captions

WORD_SECONDS = .28   # customize.js: one caption word every 280 ms.


def word_cursor(elapsed, total, *, motion=True, seconds=WORD_SECONDS):
    """Index of the word being spoken `elapsed` seconds into a line; `total` means all spoken.

    Without motion (Reduce Motion, low resource) the whole line shows as spoken at once,
    as the site does under prefers-reduced-motion."""
    if not motion or total <= 0:
        return max(0, total)
    return max(0, min(total, int(max(0., elapsed) / seconds + 1e-9)))


def caption_runs(words, cursor):
    """Split `words` into ("spoken" | "now" | "ahead", text) runs around `cursor`.

    Spoken words take the primary ink, the word under the cursor the lime chip, the rest the
    secondary ink. Adjacent words of one kind merge so a renderer draws few items."""
    runs = []
    for index, word in enumerate(words):
        kind = "spoken" if index < cursor else "now" if index == cursor else "ahead"
        if runs and runs[-1][0] == kind and kind != "now":
            runs[-1] = (kind, runs[-1][1] + " " + word)
        else:
            runs.append((kind, word))
    return runs


# ---------------------------------------------------------------- motion

RING_PERIOD = 1.8      # @keyframes hwc-ring 1.8s ease-out infinite
RING_GROWTH = .22


def ring_pulse(t, *, motion=True):
    """(scale, opacity) of the speaking ring at `t` seconds; a still ring at .55 without motion."""
    if not motion:
        return 1., .55
    phase = (t % RING_PERIOD) / RING_PERIOD
    eased = 1 - (1 - phase) ** 3
    return 1 + RING_GROWTH * eased, .7 * (1 - eased)


_WAVE_TIMING = ((-.2, 1.1), (-.55, 1.1), (-.8, .9), (0., 1.1))   # nth-child(4n+1..4n) delays/durations
IDLE_BAR = .18
STILL_BAR = .55


def wave_heights(t, count, *, speaking, motion=True, level=None):
    """Bar scales 0..1 for the panel waveform (hwc-wave: .2 -> 1 -> .2, staggered)."""
    if not speaking:
        return [IDLE_BAR] * count
    if not motion:
        return [STILL_BAR] * count
    heights = []
    for index in range(count):
        delay, duration = _WAVE_TIMING[index % 4]
        if (index + 1) % 5 == 0:
            delay, duration = -.35, 1.3
        phase = ((t - delay) % duration) / duration
        value = .2 + .8 * (.5 - .5 * cos(2 * pi * phase))
        if level is not None:
            value = .2 + (value - .2) * max(.15, min(1., level))
        heights.append(round(value, 4))
    return heights


# ---------------------------------------------------------------- sound mix

MIX_BARS = 28
MIX_CYCLE = 6.4
MIX_SPEAKING = (1.6, 4.8)
MUFFLED_CUTOFF = .28


def mix_speaking(t):
    cycle = t % MIX_CYCLE
    return MIX_SPEAKING[0] < cycle < MIX_SPEAKING[1]


def mix_targets(speaking, background_level, muffle):
    """Music level and low-pass cutoff (both 0..1) the preview eases toward.

    `background_level` and `muffle` are the Sound mix sliders (0..100). Full muffle reaches the
    site's .28 cutoff; zero muffle leaves the highs open."""
    if not speaking:
        return 1., 1.
    level = max(0., min(100., background_level)) / 100
    cutoff = 1 - (1 - MUFFLED_CUTOFF) * max(0., min(100., muffle)) / 100
    return level, cutoff


def mix_step(level, cutoff, targets, dt):
    """One eased frame: k = 1 - e^(-3.2 dt), as customize.js."""
    k = 1 - exp(-max(0., dt) * 3.2)
    return level + (targets[0] - level) * k, cutoff + (targets[1] - cutoff) * k


def mix_bars(t, level, cutoff, count=MIX_BARS):
    """Bar heights (0.04..1): a moving music spectrum, lowered by `level` and cut above `cutoff`."""
    heights = []
    for index in range(count):
        f = index / (count - 1)
        base = .55 + .35 * sin(index * .9 + t * 3.1) * sin(index * .37 + t * 1.7) + .1 * sin(t * 7 + index)
        shape = 1 - f * .45
        gain = 1 if f <= cutoff else max(.06, 1 - (f - cutoff) * 4.2)
        heights.append(max(.04, min(1., abs(base) * shape * level * gain)))
    return heights


def lowpass_curve(level, cutoff, width, height, *, top=8, travel=30, floor=64, view=(240, 72)):
    """The lime low-pass line as canvas points, scaled from the site's 240 x 72 SVG path.

    Flat at the music level up to the cutoff, then a smooth roll-off to the floor; flat across
    when the highs are open (cutoff > .97)."""
    sx, sy = width / view[0], height / view[1]
    y = top + (1 - level) * travel
    if cutoff > .97:
        return [(0, y * sy), (view[0] * sx, y * sy)]
    x = cutoff * view[0]
    points = [(0, y), (x - 14, y)]
    # Cubic Bézier (x-14, y) -> control (x, y), (x+10, floor-4) -> (x+36, floor), sampled.
    p0, p1, p2, p3 = (x - 14, y), (x, y), (x + 10, floor - 4), (x + 36, floor)
    for step in range(1, 13):
        u = step / 12
        a, b, c, d = (1 - u) ** 3, 3 * u * (1 - u) ** 2, 3 * u * u * (1 - u), u ** 3
        points.append((a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0], a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1]))
    if p3[0] < view[0]:
        points.append((view[0], floor))
    return [(round(px * sx, 2), round(py * sy, 2)) for px, py in points]


def cutoff_text(cutoff):
    if cutoff > .97:
        return "20 kHz"
    return f"{max(.2, round(cutoff ** 2.4 * 200) / 10):.1f} kHz"


# ---------------------------------------------------------------- inbox preview

INBOX_SECTIONS = ("PINNED & ACTIVE", "WORKING", "NEEDS YOU")
INBOX_LIMIT = 4


def inbox_tone(row):
    phase = row.get("phase")
    if phase == "needs" or row.get("status") == "new_reply":
        return "need"
    if phase == "working":
        return "active"
    return "idle"


def inbox_status(row):
    tone = inbox_tone(row)
    if tone == "need":
        return "Needs you"
    if tone == "active":
        return "Working"
    return "Pinned" if row.get("pinned") is True else "Idle"


def inbox_sections(rows, limit=INBOX_LIMIT):
    """Group thread rows for the Home inbox preview: (heading, [rows]) with at most `limit` rows.

    Pinned threads lead (PINNED & ACTIVE), then working ones, then those that need the owner.
    Archived and delegated child threads stay out, as in Needs attention."""
    groups = {name: [] for name in INBOX_SECTIONS}
    for row in rows or ():
        if not isinstance(row, dict) or row.get("archived") or row.get("subagent") is True:
            continue
        if any(isinstance(row.get(key), str) and row[key].strip()
               for key in ("parent", "parent_thread", "parentThreadId")):
            continue
        tone = inbox_tone(row)
        if row.get("pinned") is True:
            groups["PINNED & ACTIVE"].append(row)
        elif tone == "active":
            groups["WORKING"].append(row)
        elif tone == "need":
            groups["NEEDS YOU"].append(row)
    sections, left = [], limit
    for name in INBOX_SECTIONS:
        if left <= 0:
            break
        if groups[name]:
            taken = groups[name][:left]
            left -= len(taken)
            sections.append((name, taken))
    return sections


def mix(colour, ground, share):
    """`colour` at `share` over `ground`, as one opaque colour."""
    a, b = bytes.fromhex(colour[1:]), bytes.fromhex(ground[1:])
    return "#" + bytes(round(g + (c - g) * share) for c, g in zip(a, b)).hex().upper()
