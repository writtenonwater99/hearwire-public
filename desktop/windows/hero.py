"""Canvas pieces of the "Make it yours" panel: voice ring + name badge, waveform, word captions,
inline inbox preview, rounded pills and the Sound mix EQ.

Plain Tk only (no ttk styles, no Windows calls), so each piece draws and animates under any Tk.
Every piece reads its colours from a skin palette (`skin.skin_palette`) and animates only while
`motion()` is true and the canvas is mapped; otherwise it draws one still frame.
"""
import time
from math import sin
from tkinter import Canvas

from . import skin

FRAME_MS = 40


def _round_rect(canvas, x1, y1, x2, y2, radius, **options):
    radius = max(0, min(radius, (x2 - x1) / 2, (y2 - y1) / 2))
    points = (x1 + radius, y1, x2 - radius, y1, x2, y1, x2, y1 + radius, x2, y2 - radius, x2, y2,
              x2 - radius, y2, x1 + radius, y2, x1, y2, x1, y2 - radius, x1, y1 + radius, x1, y1)
    return canvas.create_polygon(points, smooth=True, splinesteps=12, **options)


class _Animated:
    """Runs `frame(now)` every FRAME_MS while mapped and moving; one still frame otherwise."""

    def _start_animation(self, canvas, motion):
        self.canvas, self.motion = canvas, motion or (lambda: True)
        self.job = None
        self.started = time.monotonic()
        canvas.bind("<Map>", lambda _e: self.kick(), add="+")
        canvas.bind("<Unmap>", lambda _e: self.halt(), add="+")
        canvas.bind("<Destroy>", lambda _e: self.halt(), add="+")

    def wants_motion(self):
        return False

    def kick(self):
        if self.job is None and self.canvas.winfo_exists():
            self.job = self.canvas.after_idle(self._tick)

    def halt(self):
        if self.job is not None:
            try:
                self.canvas.after_cancel(self.job)
            except Exception:
                pass
            self.job = None

    def _tick(self):
        self.job = None
        if not self.canvas.winfo_exists():
            return
        moving = bool(self.motion()) and self.wants_motion()
        self.frame(time.monotonic() - self.started, moving)
        if moving and self.canvas.winfo_ismapped():
            self.job = self.canvas.after(FRAME_MS, self._tick)


class TextHook:
    """Creates canvas text; `glass(canvas, item, text, font, ink)` may swap in layered glass ink.

    `reset(canvas)` runs before a full redraw so a glass layer can drop its old markers."""

    def __init__(self, glass=None):
        self.glass = glass

    def reset(self, canvas):
        pass

    def __call__(self, canvas, x, y, text, font, ink, anchor="nw"):
        item = canvas.create_text(x, y, text=text, font=font, fill=ink, anchor=anchor)
        if self.glass is not None:
            try:
                self.glass(canvas, item, text, font, ink)
            except Exception:
                pass
        return item


class Pill:
    """A rounded label: the lime name badge, the header agent pill, a mono "PINNED" tag."""

    def __init__(self, parent, palette, text="", *, fill="chip", ink="muted", font=None, image=None,
                 pad=(8, 2), gap=5, radius=None, text_hook=None):
        self.palette, self.fill, self.ink, self.font = palette, fill, ink, font or ("TkDefaultFont", 9)
        self.pad, self.gap, self.radius = pad, gap, radius
        self.text_hook = text_hook or TextHook()
        self.canvas = Canvas(parent, highlightthickness=0, borderwidth=0, background=palette["bg"],
                             width=1, height=1, takefocus=False)
        self.text, self.image = text, image
        self.draw()

    def set(self, text=None, image=None, palette=None):
        if text is not None:
            self.text = text
        if image is not None:
            self.image = image or None
        if palette is not None:
            self.palette = palette
        self.draw()

    def measure(self):
        from tkinter import font as tkfont

        face = tkfont.Font(root=self.canvas, font=self.font)
        text_w = face.measure(self.text) if self.text else 0
        text_h = face.metrics("linespace")
        image_w = self.image.width() if self.image else 0
        image_h = self.image.height() if self.image else 0
        gap = self.gap if self.image and self.text else 0
        width = self.pad[0] * 2 + image_w + gap + text_w
        height = self.pad[1] * 2 + max(text_h, image_h)
        return width, height, image_w, gap

    def draw(self):
        canvas, p = self.canvas, self.palette
        self.text_hook.reset(canvas)
        canvas.delete("all")
        canvas.configure(background=p["bg"])
        width, height, image_w, gap = self.measure()
        canvas.configure(width=width, height=height)
        radius = height / 2 if self.radius is None else self.radius
        _round_rect(canvas, 0, 0, width, height, radius, fill=p.get(self.fill, self.fill), outline="")
        x = self.pad[0]
        if self.image:
            canvas.create_image(x, height / 2, image=self.image, anchor="w")
            x += image_w + gap
        if self.text:
            self.text_hook(canvas, x, height / 2, self.text, self.font, p.get(self.ink, self.ink), anchor="w")
        self.size = width, height


class VoiceFace(_Animated):
    """The circular portrait host: a pulsing voice ring while speaking and a lime name badge.

    The portrait widget itself (the Talk button) stays a child of `parent`; it is placed in the
    ring's centre with `host`, so its focus, tap and accessibility wiring are unchanged."""

    def __init__(self, parent, palette, *, size, voice="Bella", motion=None, badge=True, badge_font=None,
                 ring_width=2, text_hook=None, margin=None, growth=None):
        self.palette, self.size, self.voice, self.badge = palette, size, voice, badge
        self.ring_width = ring_width
        self.badge_font = badge_font or ("TkDefaultFont", 8, "bold")
        self.text_hook = text_hook or TextHook()
        self.speaking = False
        self.growth = skin.RING_GROWTH if growth is None else growth
        self.margin = max(6, round(size * self.growth / 2) + 6) if margin is None else margin
        badge_room = 10 if badge else 0
        self.width = size + 2 * self.margin
        self.height = size + 2 * self.margin + badge_room
        canvas = Canvas(parent, highlightthickness=0, borderwidth=0, background=palette["bg"],
                        width=self.width, height=self.height, takefocus=False)
        self.hosted = None
        self._start_animation(canvas, motion)
        self.frame(0, False)

    @property
    def ring_colour(self):
        return skin.VOICE_RINGS.get(self.voice, skin.LAVENDER)

    def host(self, widget):
        if self.hosted is widget:
            return
        self.hosted = widget
        self.canvas.create_window(self.width / 2, self.margin + self.size / 2, window=widget, anchor="center",
                                  tags=("face",))
        try:
            widget.lift(self.canvas)
        except Exception:
            pass

    def set_voice(self, voice):
        if voice and voice != self.voice:
            self.voice = voice
            self.frame(time.monotonic() - self.started, False)

    def set_palette(self, palette):
        self.palette = palette
        self.canvas.configure(background=palette["bg"])
        self.frame(time.monotonic() - self.started, False)

    def set_speaking(self, speaking):
        speaking = bool(speaking)
        if speaking != self.speaking:
            self.speaking = speaking
            self.started = time.monotonic()
            self.kick()

    def wants_motion(self):
        return self.speaking

    def ring_state(self, t, moving):
        if not self.speaking:
            return 1., .55
        scale, opacity = skin.ring_pulse(t, motion=moving)
        return 1 + (scale - 1) * self.growth / skin.RING_GROWTH, opacity

    def frame(self, t, moving):
        canvas, p = self.canvas, self.palette
        canvas.delete("ring", "badge")
        scale, opacity = self.ring_state(t, moving)
        cx, cy = self.width / 2, self.margin + self.size / 2
        radius = (self.size / 2 + 4) * scale
        if opacity > .02:
            colour = skin.mix(self.ring_colour, p["bg"], opacity)
            canvas.create_oval(cx - radius, cy - radius, cx + radius, cy + radius, outline=colour,
                               width=self.ring_width, tags=("ring",))
        if self.speaking and moving:
            # A steady inner ring keeps the face framed while the outer one breathes out.
            inner = self.size / 2 + 4
            canvas.create_oval(cx - inner, cy - inner, cx + inner, cy + inner,
                               outline=skin.mix(self.ring_colour, p["bg"], .55), width=self.ring_width, tags=("ring",))
        if self.badge and self.voice:
            self.draw_badge(cx, cy + self.size / 2 + 8)
        canvas.tag_raise("badge")

    def draw_badge(self, cx, bottom):
        from tkinter import font as tkfont

        canvas, p = self.canvas, self.palette
        face = tkfont.Font(root=canvas, font=self.badge_font)
        text_w, text_h = face.measure(self.voice), face.metrics("linespace")
        width, height = text_w + 16, text_h + 2
        x1, y1 = cx - width / 2, bottom - height
        _round_rect(canvas, x1, y1, x1 + width, bottom, height / 2, fill=p.get("lime", skin.LIME), outline="",
                    tags=("badge",))
        item = self.text_hook(canvas, cx, y1 + height / 2, self.voice, self.badge_font,
                              p.get("lime_ink", skin.LIME_INK), anchor="center")
        canvas.addtag_withtag("badge", item)


class WaveBars(_Animated):
    """Vertical-bar waveform (hwc-wave): lavender on dark, #73459C on light; still under no motion."""

    def __init__(self, parent, palette, *, bars=18, height=26, bar_width=4, gap=3, motion=None, level=None):
        self.palette, self.bars, self.bar_h, self.bar_w, self.gap = palette, bars, height, bar_width, gap
        self.level = level
        self.speaking = False
        width = bars * bar_width + (bars - 1) * gap
        canvas = Canvas(parent, highlightthickness=0, borderwidth=0, background=palette["bg"],
                        width=width, height=height, takefocus=False)
        self._start_animation(canvas, motion)
        self.heights = []
        self.frame(0, False)

    def set_palette(self, palette):
        self.palette = palette
        self.canvas.configure(background=palette["bg"])
        self.frame(time.monotonic() - self.started, False)

    def set_speaking(self, speaking):
        speaking = bool(speaking)
        if speaking != self.speaking:
            self.speaking = speaking
            self.kick() if speaking else self.frame(0, False)

    def wants_motion(self):
        return self.speaking

    def frame(self, t, moving):
        canvas = self.canvas
        level = self.level() if callable(self.level) else None
        self.heights = skin.wave_heights(t, self.bars, speaking=self.speaking, motion=moving, level=level)
        canvas.delete("bar")
        ink = self.palette.get("wave", skin.LAVENDER)
        middle = self.bar_h / 2
        for index, value in enumerate(self.heights):
            x = index * (self.bar_w + self.gap)
            half = max(1, self.bar_h * value / 2)
            _round_rect(canvas, x, middle - half, x + self.bar_w, middle + half, self.bar_w / 2,
                        fill=ink, outline="", tags=("bar",))


def draw_caption_runs(canvas, x, y, runs, *, font, palette, text_hook=None, chip_pad=2):
    """Draw one caption line's runs at (x, y): spoken = primary ink, now = lime chip, ahead = muted.

    Returns (items, next_x)."""
    from tkinter import font as tkfont

    hook = text_hook or TextHook()
    face = font if hasattr(font, "measure") else tkfont.Font(root=canvas, font=font)
    space = face.measure(" ")
    line_h = face.metrics("linespace")
    items = []
    for index, (kind, text) in enumerate(runs):
        if index:
            x += space
        width = face.measure(text)
        if kind == "now":
            items.append(_round_rect(canvas, x - chip_pad, y, x + width + chip_pad, y + line_h, 3,
                                     fill=palette.get("lime", skin.LIME), outline=""))
            ink = palette.get("lime_ink", skin.LIME_INK)
        else:
            ink = palette["fg"] if kind == "spoken" else palette["muted"]
        items.append(hook(canvas, x, y, text, font, ink))
        x += width
    return items, x


class WordCaption(_Animated):
    """A self-contained live caption: words light up one by one (spoken ink, lime chip on the
    current word, secondary ink ahead). Used by the pill/hero previews; Home's caption log uses
    `draw_caption_runs` with the same rules."""

    def __init__(self, parent, palette, *, width, font, lines=2, motion=None, text_hook=None):
        from tkinter import font as tkfont

        self.palette, self.font, self.text_hook = palette, font, text_hook
        self.words, self.line_started = [], time.monotonic()
        self.wrap = width
        face = tkfont.Font(root=parent, font=font)
        self.line_h = face.metrics("linespace") + 2
        canvas = Canvas(parent, highlightthickness=0, borderwidth=0, background=palette["bg"],
                        width=width, height=self.line_h * lines, takefocus=False)
        self._start_animation(canvas, motion)
        self.cursor = 0
        self.frame(0, False)

    def say(self, text):
        self.words = str(text or "").split()
        self.line_started = time.monotonic()
        self.kick()

    def wants_motion(self):
        return self.cursor < len(self.words)

    def lines(self):
        from tkinter import font as tkfont

        face = tkfont.Font(root=self.canvas, font=self.font)
        lines, line, used = [], [], 0
        space = face.measure(" ")
        for word in self.words:
            width = face.measure(word)
            if line and used + space + width > self.wrap:
                lines.append(line)
                line, used = [], 0
            used += (space if line else 0) + width
            line.append(word)
        if line:
            lines.append(line)
        return lines

    def frame(self, _t, moving):
        canvas = self.canvas
        canvas.delete("all")
        elapsed = time.monotonic() - self.line_started
        self.cursor = skin.word_cursor(elapsed, len(self.words), motion=bool(self.motion()))
        offset = 0
        for row, words in enumerate(self.lines()):
            runs = skin.caption_runs(words, self.cursor - offset)
            draw_caption_runs(canvas, 2, row * self.line_h, runs, font=self.font, palette=self.palette,
                              text_hook=self.text_hook)
            offset += len(words)


class InboxPreview:
    """PINNED & ACTIVE / WORKING / NEEDS YOU: compact live rows that open their thread on click."""

    def __init__(self, parent, palette, rows, *, width, on_open, icon_for=None, font=None, mono_font=None,
                 row_height=22, text_hook=None, trim=None):
        self.palette, self.width, self.on_open = palette, width, on_open
        self.icon_for = icon_for or (lambda _row: None)
        self.font = font or ("TkDefaultFont", 9)
        self.mono = mono_font or ("TkFixedFont", 7, "bold")
        self.row_h, self.text_hook = row_height, text_hook or TextHook()
        self.trim = trim or (lambda text, _width: text)
        self.canvas = Canvas(parent, highlightthickness=0, borderwidth=0, background=palette["bg"],
                             width=width, height=1, takefocus=False)
        self.hits, self.hover = [], None
        self.canvas.bind("<Configure>", self.resize, add="+")
        self.canvas.bind("<Motion>", self.motion, add="+")
        self.canvas.bind("<Leave>", lambda _e: self.set_hover(None), add="+")
        self.canvas.bind("<ButtonRelease-1>", self.click, add="+")
        self.update(rows)

    def update(self, rows):
        self.sections = skin.inbox_sections(rows)
        self.draw()
        return bool(self.sections)

    def draw(self):
        from tkinter import font as tkfont
        from .threads import thread_title

        canvas, p = self.canvas, self.palette
        self.text_hook.reset(canvas)
        canvas.delete("all")
        canvas.configure(background=p["bg"])
        self.hits = []
        mono_h = tkfont.Font(root=canvas, font=self.mono).metrics("linespace")
        status_face = tkfont.Font(root=canvas, font=self.font)
        y = 0
        for number, (heading, rows) in enumerate(self.sections):
            y += 7 if number else 0
            self.text_hook(canvas, 7, y, heading, self.mono, p["muted"])
            y += mono_h + 3
            for row in rows:
                top = y
                hovered = self.hover is not None and self.hover == id(row)
                if hovered or row.get("pinned") is True and skin.inbox_tone(row) == "active":
                    _round_rect(canvas, 0, top, self.width, top + self.row_h, 8, fill=p["chip"], outline="")
                x = 7
                icon = self.icon_for(row)
                if icon is not None:
                    canvas.create_image(x, top + self.row_h / 2, image=icon, anchor="w")
                    x += icon.width() + 8
                status = skin.inbox_status(row)
                tone = skin.inbox_tone(row)
                ink = p["active"] if tone == "active" else p["need"] if tone == "need" else p["muted"]
                status_w = status_face.measure(status)
                title_room = max(20, self.width - x - status_w - 18)
                title = self.trim(thread_title(row), title_room)
                self.text_hook(canvas, x, top + self.row_h / 2, title, self.font, p["fg"], anchor="w")
                self.text_hook(canvas, self.width - 7, top + self.row_h / 2, status, self.font, ink, anchor="e")
                self.hits.append((top, top + self.row_h, row))
                y += self.row_h
        canvas.configure(height=max(1, y))
        canvas.configure(cursor="hand2" if self.hits else "")

    def resize(self, event):
        if event.width > 40 and event.width != self.width:
            self.width = event.width
            self.draw()

    def row_at(self, y):
        return next((row for top, bottom, row in self.hits if top <= y < bottom), None)

    def set_hover(self, row):
        key = id(row) if row is not None else None
        if key != self.hover:
            self.hover = key
            self.draw()

    def motion(self, event):
        self.set_hover(self.row_at(event.y))

    def click(self, event):
        row = self.row_at(event.y)
        if row is not None:
            self.on_open(row)
        return "break"


class MixEQ(_Animated):
    """Settings > Sound mix preview: 28 music bars ducking under Bella, a lime low-pass line that
    follows Background level and Muffle, a speaking chip and a mono readout.

    `level()` and `muffle()` return the live slider values (0..100). Without motion it draws the
    speaking state at the sliders' values, as the site does under reduced motion."""

    def __init__(self, parent, palette, *, level, muffle, width=280, height=72, motion=None, font=None,
                 bars=skin.MIX_BARS, on_readout=None):
        self.palette, self.level_of, self.muffle_of = palette, level, muffle
        # A host may show the readout in its own (glass-aware) label instead of on the canvas.
        self.on_readout = on_readout
        self.w, self.h, self.bars = width, height, bars
        self.font = font or ("TkFixedFont", 8)
        self.level, self.cutoff, self.t, self.last = 1., 1., 0., None
        self.speaking = False
        from tkinter import font as tkfont

        readout_h = 0 if on_readout else tkfont.Font(root=parent, font=self.font).metrics("linespace") + 8
        canvas = Canvas(parent, highlightthickness=0, borderwidth=0, background=palette["bg"],
                        width=width, height=height + readout_h, takefocus=False)
        self._start_animation(canvas, motion)
        self.readout = ""
        canvas.bind("<Configure>", self.resize, add="+")
        self.frame(0, False)

    def resize(self, event):
        if event.width > 20 and event.width != self.w:
            self.w = event.width
            self.frame(self.t, False)

    def wants_motion(self):
        return True

    def values(self):
        def number(read, default):
            try:
                return float(read())
            except Exception:
                return default
        return number(self.level_of, 100.), number(self.muffle_of, 0.)

    def settle(self):
        """Redraw now at the sliders' values (a slider moved)."""
        if not self.job:
            self.frame(self.t, False)

    def frame(self, t, moving):
        background, muffle = self.values()
        if moving:
            now = time.monotonic()
            dt = min(.05, now - self.last) if self.last is not None else 0.
            self.last = now
            self.t += dt
            self.speaking = skin.mix_speaking(self.t)
            self.level, self.cutoff = skin.mix_step(self.level, self.cutoff,
                                                    skin.mix_targets(self.speaking, background, muffle), dt)
        else:
            self.last = None
            self.speaking = True
            self.level, self.cutoff = skin.mix_targets(True, background, muffle)
        self.draw()

    def draw(self):
        canvas, p, w, h = self.canvas, self.palette, self.w, self.h
        canvas.delete("all")
        canvas.configure(background=p["bg"])
        ground = p.get("eq_ground") or skin.mix("#000000", p.get("card", p["bg"]), .35)
        _round_rect(canvas, 0, 0, w, h, 10, fill=ground, outline=p.get("eq_line", p.get("card_line", ground)))
        inner_x, inner_y, inner_w, inner_h = 10, 8, w - 20, h - 14
        gap = 2
        bar_w = max(1., (inner_w - gap * (self.bars - 1)) / self.bars)
        heights = skin.mix_bars(self.t, self.level, self.cutoff, self.bars)
        low, high = p.get("eq_low", "#7D5FA0"), p.get("eq_high", skin.LAVENDER)
        for index, value in enumerate(heights):
            x = inner_x + index * (bar_w + gap)
            top = inner_y + inner_h * (1 - value)
            canvas.create_rectangle(x, top, x + bar_w, inner_y + inner_h, outline="",
                                    fill=skin.mix(high, low, value))
        points = skin.lowpass_curve(self.level, self.cutoff, inner_w, h - 8)
        flat = [coordinate for x, y in points for coordinate in (inner_x + x, 4 + y)]
        canvas.create_line(*flat, fill=p.get("lime", skin.LIME), width=2, smooth=True, tags=("lowpass",))
        self.curve = points
        if self.speaking:
            chip_w = 30
            _round_rect(canvas, w - 10 - chip_w, 8, w - 10, 26, 9,
                        fill=skin.mix(p.get("lime", skin.LIME), ground, .14), outline="")
            for index in range(5):
                bar = 3 + 7 * abs(sin(self.t * 9 + index * 1.3))
                x = w - 10 - chip_w + 7 + index * 4
                canvas.create_line(x, 17 - bar, x, 17 + bar, fill=p.get("lime", skin.LIME), width=2)
        readout = (f"Music {round(self.level * 100)}%  ·  Cutoff {skin.cutoff_text(self.cutoff)}  ·  "
                   f"{'Speaking' if self.speaking else 'Idle'}")
        changed, self.readout = readout != self.readout, readout
        if self.on_readout is not None:
            if changed:
                self.on_readout(readout)
        else:
            canvas.create_text(2, h + 4, text=readout, anchor="nw", font=self.font, fill=p.get("dim", p["muted"]))


class Segmented:
    """The site's segmented control (.hwc-seg): a dark track, the chosen option in lavender with
    plum ink. Focusable; Left/Right/Home/End move the choice, Space/Return keep it.

    `variable` holds an option key ("" selects none). `on_pick(key)` runs on every user pick."""

    def __init__(self, parent, palette, options, variable, *, font=None, height=34, on_pick=None, name=""):
        self.palette, self.options, self.variable = palette, list(options), variable
        self.font = font or ("TkDefaultFont", 9, "bold")
        self.height, self.on_pick = height, on_pick
        self.canvas = Canvas(parent, highlightthickness=0, borderwidth=0, background=palette["bg"],
                             height=height + 6, width=1, takefocus=True, cursor="hand2")
        self.canvas.accessible_name = name
        self.focused = False
        self.hits = []
        self.trace = variable.trace_add("write", lambda *_: self.draw())
        self.canvas.bind("<Configure>", lambda _e: self.draw(), add="+")
        self.canvas.bind("<ButtonRelease-1>", self.click, add="+")
        self.canvas.bind("<FocusIn>", lambda _e: self.set_focus(True), add="+")
        self.canvas.bind("<FocusOut>", lambda _e: self.set_focus(False), add="+")
        for key, step in (("Left", -1), ("Right", 1), ("Up", -1), ("Down", 1)):
            self.canvas.bind(f"<KeyPress-{key}>", lambda _e, step=step: self.move(step), add="+")
        self.canvas.bind("<KeyPress-Home>", lambda _e: self.pick(self.options[0][0]), add="+")
        self.canvas.bind("<KeyPress-End>", lambda _e: self.pick(self.options[-1][0]), add="+")
        self.canvas.bind("<Destroy>", self.destroyed, add="+")
        self.draw()

    @property
    def accessible_value(self):
        return dict(self.options).get(self.variable.get(), "None")

    def destroyed(self, _event):
        try:
            self.variable.trace_remove("write", self.trace)
        except Exception:
            pass

    def set_focus(self, focused):
        self.focused = focused
        self.draw()

    def pick(self, key):
        if key != self.variable.get():
            self.variable.set(key)
        if self.on_pick is not None:
            self.on_pick(key)
        return "break"

    def move(self, step):
        keys = [key for key, _label in self.options]
        current = self.variable.get()
        index = keys.index(current) if current in keys else (-1 if step > 0 else len(keys))
        return self.pick(keys[max(0, min(len(keys) - 1, index + step))])

    def click(self, event):
        self.canvas.focus_set()
        for x1, x2, key in self.hits:
            if x1 <= event.x < x2:
                return self.pick(key)
        return "break"

    def draw(self):
        canvas, p = self.canvas, self.palette
        if not canvas.winfo_exists():
            return
        canvas.delete("all")
        canvas.configure(background=p["bg"])
        width = max(canvas.winfo_width(), 60 * len(self.options))
        track = p.get("track") or skin.mix("#000000", p.get("card", p["bg"]), .3)
        top = 3
        _round_rect(canvas, 0, top, width, top + self.height, 12, fill=track,
                    outline=p.get("focus", skin.LIME) if self.focused else p.get("track_line", p.get("card_line", track)),
                    width=2 if self.focused else 1)
        inner = 3
        cell = (width - inner * 2 - inner * (len(self.options) - 1)) / len(self.options)
        self.hits = []
        chosen = self.variable.get()
        for index, (key, label) in enumerate(self.options):
            x1 = inner + index * (cell + inner)
            selected = key == chosen
            if selected:
                _round_rect(canvas, x1, top + inner, x1 + cell, top + self.height - inner, 9,
                            fill=p.get("seg_fill", skin.LAVENDER), outline="")
            ink = p.get("seg_ink", skin.LIME_INK) if selected else p["muted"]
            canvas.create_text(x1 + cell / 2, top + self.height / 2, text=label, font=self.font, fill=ink)
            self.hits.append((x1, x1 + cell + inner, key))
