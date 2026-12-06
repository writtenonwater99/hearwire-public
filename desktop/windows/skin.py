"""The panel's three glass themes and three layouts, matched to hearwire.com's "Make it yours".

Tk-free and Windows-free, so every token, default and curve here is checked on any host.
Colours and timings come from the website's customize stylesheet and script:

* Frosted dark  (default 70 %): plum-charcoal glass rgb(30 24 40), lavender + lime accents.
* Frosted light (default 78 %): lavender-white glass rgb(250 247 253), deep plum ink.
* Clear glass   (default 12 %): the dark inks over an ultra-thin rgb(20 16 28) glass.

A fresh install opens in Frosted dark (`DEFAULT_SKIN`), as the Mac panel does; only an owner who
explicitly picks the classic Windows appearance in Settings gets the plain look back.
High Contrast never takes a skin: `skin_palette` returns the contrast palette untouched.
"""
from math import exp, pi, sin
from typing import NamedTuple

LIME = "#EEFF75"
LIME_INK = "#211B29"
LAVENDER = "#D9BCFA"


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
    active: str          # Working rows ("emerald").
    need: str            # Needs You rows ("amber").
    chip: str            # Mute/Skip buttons, selected inbox row: ink at ~10 % over the surface.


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
DEFAULT_SKIN = "dark"   # Frosted dark out of the box.
CLASSIC_SKIN = "system"  # Saved when the owner explicitly picks the classic Windows appearance.

LAYOUTS = {"portrait": "Portrait", "text": "Text only", "pill": "Pill strip"}
LAYOUT_ORDER = ("portrait", "text", "pill")
LAYOUT_KEY = "panel_layout"


def skin_key(value):
    return value if isinstance(value, str) and value in SKINS else None


def saved_skin(settings):
    """The theme to draw: the owner's chosen one, the frosted twin of an older explicit Light/Dark
    appearance, or Frosted dark when nothing was ever chosen.

    Any other saved `skin` (CLASSIC_SKIN, written when the owner picks the classic Windows
    appearance in Settings) is an explicit choice of the plain look, so it stays None."""
    chosen = skin_key(settings.get(SKIN_KEY))
    if chosen:
        return chosen
    if SKIN_KEY in settings:
        return None
    appearance = settings.get("appearance")
    if appearance in ("light", "dark"):
        return appearance
    return DEFAULT_SKIN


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
                **glass_tokens(s.fg, s.surface),
                # .hwc-seg track and the .hwc-eq well (#120f17 -> #1b1622, line #2f2839).
                track="#EDE7F3" if s.mode == "light" else "#17131E",
                track_line="#D9CFE3" if s.mode == "light" else "#2F2839",
                eq_ground="#16121D", eq_line="#2F2839", eq_low="#7D5FA0", eq_high=LAVENDER)


def glass_tokens(ink, surface):
    """Translucent-glass fills drawn as ink over the surface: pill rest/hover/press, inbox cards and
    the hairline. Opaque colours, so they draw the same over the acrylic and the flat fallback.
    `soft_rule` is the quieter divider between panel sections."""
    return dict(glass_fill=mix(ink, surface, .07), glass_hover=mix(ink, surface, .13),
                glass_pressed=mix(ink, surface, .19), glass_line=mix(ink, surface, .14),
                hairline=mix(ink, surface, .11), card_fill=mix(ink, surface, .045),
                card_hover=mix(ink, surface, .095), soft_rule=mix(ink, surface, .08))


def accent_wave(accent, mode, palette):
    """The wave ribbon in the owner's theme colour: the accent itself for the front strand
    (deepened on light glass so it still reads), and a soft blend of it into the glass for the
    trailing strand."""
    surface = palette.get("surface") or palette.get("bg") or ("#FAF7FD" if mode == "light" else "#1E1828")
    try:
        front = accent.upper()
        if mode == "light":
            front = mix(front, "#000000", .78)
        return dict(wave=front, wave_low=mix(front, surface, .45))
    except (TypeError, ValueError):
        return {}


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
    """Colours for the hero pieces (wave ribbon, chips, switcher, inbox) on the live palette.

    Without a chosen skin the accents follow Windows' light/dark; High Contrast maps every accent
    to the system's own highlight and text colours so nothing relies on the brand palette."""
    if mode == "contrast":
        return dict(colors, skin=None, surface=colors["bg"], wave=colors["fg"], wave_low=colors["fg"],
                    lime=colors.get("accent", colors["fg"]), lime_ink=colors.get("on_accent", colors["bg"]),
                    chip=colors.get("card", colors["bg"]), active=colors["fg"], need=colors["fg"],
                    seg_fill=colors.get("accent", colors["fg"]), seg_ink=colors.get("on_accent", colors["bg"]),
                    track=colors["bg"], track_line=colors["fg"], eq_ground=colors["bg"], eq_line=colors["fg"],
                    eq_low=colors["fg"], eq_high=colors["fg"],
                    glass_fill=colors["bg"], glass_hover=colors.get("card", colors["bg"]),
                    glass_pressed=colors.get("card", colors["bg"]), glass_line=colors["fg"], hairline=colors["fg"],
                    card_fill=colors["bg"], card_hover=colors.get("card", colors["bg"]))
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


# ---------------------------------------------------------------- motion + rhythm

# The Mac panel's calm rhythm, in DIP: 16 outer margin, an 8-step vertical grid, and fixed rows
# for the wave, the control row and the caption block so speech never moves the layout.
PANEL_MARGIN = 16
RHYTHM = 8
WAVE_ROW = 24
CONTROL_ROW = 30
PILL_RADIUS = 15       # Mute / Skip glass pills: fully rounded at CONTROL_ROW.
CARD_RADIUS = 10       # Inbox row cards.
SEGMENT_RADIUS = 12    # The Portrait | Text only | Pill strip track (selection inset 3).

HOVER_REVEAL = .18     # Seconds a hover reveal / hover fill takes to ease in.
HOVER_GRACE = .22      # Seconds the pointer may leave before revealed chrome hides again.
SEGMENT_SLIDE = .24    # Seconds the segmented selection takes to glide to a new choice.


def ease_out_cubic(u):
    """1 - (1 - u)^3 on 0..1: fast to respond, soft to land."""
    u = max(0., min(1., u))
    return 1 - (1 - u) ** 3


def eased(start, end, elapsed, duration):
    """The value `elapsed` seconds into a cubic ease-out from `start` to `end`."""
    if duration <= 0:
        return end
    return start + (end - start) * ease_out_cubic(elapsed / duration)


# ---------------------------------------------------------------- wave ribbon

RIBBON_SAMPLES = 48
RIBBON_IDLE = .08      # A calm, nearly flat line between lines.
RIBBON_STILL = .45     # Reduce Motion / Low resource: one still, gentle curve while speaking.
RIBBON_EASE = 7.       # Level-following rate (1/s) while speaking: no jumps between frames.
RIBBON_FADE = .4       # Seconds speech takes to swell in or settle out (cubic ease-out).
RIBBON_IDLE_OPACITY = .45   # The resting line is a soft, quieter stroke; speech brings it to full ink.


def ribbon_envelope(x):
    """0 at both ends, 1 in the middle: a soft taper so the ribbon never ends in a hard edge."""
    return sin(pi * max(0., min(1., x))) ** 1.6


def ribbon_amplitude(*, speaking, motion=True, level=None):
    """The ribbon's target amplitude (0..1 of the half height)."""
    if not speaking:
        return RIBBON_IDLE
    if not motion:
        return RIBBON_STILL
    if level is None:
        return .85
    return .3 + .7 * max(.15, min(1., level))


def ribbon_ease(current, target, dt, rate=RIBBON_EASE):
    k = 1 - exp(-max(0., dt) * rate)
    return current + (target - current) * k


def ribbon_presence(start, speaking, elapsed, duration=RIBBON_FADE):
    """Speech presence 0..1, `elapsed` seconds into a cubic ease-out from `start` toward speaking."""
    return eased(start, 1. if speaking else 0., elapsed, duration)


def ribbon_opacity(presence):
    return RIBBON_IDLE_OPACITY + (1 - RIBBON_IDLE_OPACITY) * max(0., min(1., presence))


def wave_ribbon(t, samples, *, amplitude, phase=0.):
    """`samples` offsets in -1..1: three blended sines under a tapered envelope.

    Smooth by construction (no per-sample noise), so a spline through the points reads as one
    silky curve. `t` only shifts phases; t = 0 is the still curve."""
    samples = max(2, int(samples))
    values = []
    for index in range(samples):
        x = index / (samples - 1)
        y = (.62 * sin(2 * pi * 1.25 * x - t * 4.2 + phase)
             + .28 * sin(2 * pi * 2.1 * x + t * 2.7 + phase * 1.7)
             + .10 * sin(2 * pi * 3.4 * x - t * 6.1 + phase * .5))
        values.append(round(max(-1., min(1., amplitude * ribbon_envelope(x) * y)), 4))
    return values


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
    x = min(max(cutoff * view[0], 14), view[0] - 36)  # the whole roll-off stays inside the plot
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
