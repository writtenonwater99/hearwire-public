"""Canvas pieces of the "Make it yours" panel: the clean portrait host, the smooth wave ribbon,
inline inbox preview, rounded pills, the layout switcher and the Sound mix EQ.

Plain Tk only (no ttk styles, no Windows calls), so each piece draws and animates under any Tk.
Every piece reads its colours from a skin palette (`skin.skin_palette`) and animates only while
`motion()` is true and the canvas is mapped; otherwise it draws one still frame.

Rounded shapes are 4x supersampled, anti-aliased surfaces (`surfaces.canvas_surface`), so pills,
the segmented track and inbox cards have the Mac panel's crisp, smooth corners.
"""
import time
from math import sin
from tkinter import Canvas

from . import skin
from .surfaces import canvas_surface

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
    """A rounded label, such as the quiet "PINNED" note."""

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
        fill = p.get(self.fill, self.fill)
        if fill != p["bg"]:  # A pill on its own ground is just its label (the quiet PINNED note).
            canvas_surface(canvas, 0, 0, width, height, radius, fill, p)
        x = self.pad[0]
        if self.image:
            canvas.create_image(x, height / 2, image=self.image, anchor="w")
            x += image_w + gap
        if self.text:
            self.text_hook(canvas, x, height / 2, self.text, self.font, p.get(self.ink, self.ink), anchor="w")
        self.size = width, height


class VoiceFace:
    """A clean circular portrait host: no voice ring and no name badge.

    The portrait widget itself (the Talk button) stays a child of `parent`; it is placed in the
    canvas centre with `host`, so its focus, tap and accessibility wiring are unchanged."""

    def __init__(self, parent, palette, *, size, voice="Bella", motion=None, margin=None, **_unused):
        self.palette, self.size, self.voice = palette, size, voice
        self.speaking = False
        self.margin = 2 if margin is None else margin
        self.width = self.height = size + 2 * self.margin
        self.canvas = Canvas(parent, highlightthickness=0, borderwidth=0, background=palette["bg"],
                             width=self.width, height=self.height, takefocus=False)
        self.hosted = None

    def host(self, widget):
        if self.hosted is widget:
            return
        self.hosted = widget
        self.canvas.create_window(self.width / 2, self.height / 2, window=widget, anchor="center", tags=("face",))
        try:
            widget.lift(self.canvas)
        except Exception:
            pass

    def set_voice(self, voice):
        if voice:
            self.voice = voice

    def set_palette(self, palette):
        self.palette = palette
        self.canvas.configure(background=palette["bg"])

    def set_speaking(self, speaking):
        self.speaking = bool(speaking)


class WaveRibbon(_Animated):
    """A smooth, tapered sine ribbon in the theme's wave colour (Frosted dark/light, Clear glass,
    High Contrast). A soft back strand in `wave_low` trails the bright front strand; both are
    spline-smoothed canvas lines.

    Speech swells in and settles out over `skin.RIBBON_FADE` (~400 ms, cubic ease-out): amplitude
    and stroke opacity rise together, so starting or stopping a line never snaps. The canvas has a
    fixed size, so the ribbon never moves the layout. Under Reduce Motion or Low resource it holds
    one still curve and changes state at once.

    `width` is the minimum: packed with fill="x", the ribbon stretches to its column on every
    <Configure>. At rest (and on Clear glass while it fades) only the front strand shows, so no
    dark back strand muddies the glass."""

    def __init__(self, parent, palette, *, width=124, height=26, samples=skin.RIBBON_SAMPLES, line_width=2,
                 motion=None, level=None):
        self.palette, self.ribbon_w, self.ribbon_h = palette, width, height
        self.min_w = width
        self.samples, self.line_width, self.level = samples, line_width, level
        self.speaking = False
        self.amplitude = skin.RIBBON_IDLE
        self.presence = 0.                 # 0 idle .. 1 speaking, eased.
        self.fade_from, self.fade_elapsed = 0., skin.RIBBON_FADE
        self.follow = skin.RIBBON_IDLE     # The speaking amplitude, following the voice level.
        self.last = None
        self.points = []
        canvas = Canvas(parent, highlightthickness=0, borderwidth=0, background=palette["bg"],
                        width=width, height=height, takefocus=False)
        self._start_animation(canvas, motion)
        canvas.bind("<Configure>", self.resize, add="+")
        self.frame(0, False)

    def resize(self, event):
        width = max(self.min_w, event.width)
        if width == self.ribbon_w:
            return
        self.ribbon_w = width
        if self.job is None:
            self.frame(0, False)  # At rest: repaint now; while animating the next tick uses the new width.

    def set_palette(self, palette):
        self.palette = palette
        self.canvas.configure(background=palette["bg"])
        self.frame(time.monotonic() - self.started, False)

    def set_speaking(self, speaking):
        speaking = bool(speaking)
        if speaking != self.speaking:
            self.speaking = speaking
            self.fade_from, self.fade_elapsed = self.presence, 0.
            self.last = None
            # Ease both ways while motion is allowed; otherwise switch in one still frame.
            self.kick() if self.motion() else self.frame(0, False)

    def wants_motion(self):
        # Keep easing down to the idle line after speech ends, then stop.
        return self.speaking or self.presence > .002

    def opacity(self):
        return skin.ribbon_opacity(self.presence)

    def colours(self):
        from .surfaces import grounds

        p = self.palette
        front = p.get("wave", skin.LAVENDER)
        back = p.get("wave_low", front)
        ground = grounds(p)[0]
        share = self.opacity()
        try:
            if p.get("skin") == "clear":
                # Clear glass: the back strand fades toward the real glass tint with presence alone,
                # never toward an opaque dark ground at its idle share.
                back = skin.mix(back, ground, self.presence)
            else:
                back = skin.mix(back, ground, .7 * share)
            if share < .999:
                front = skin.mix(front, ground, share)
        except (KeyError, TypeError, ValueError):
            pass
        return front, back

    def back_visible(self):
        """The trailing strand only shows while speech is present; idle is one clean line."""
        return self.presence > .02

    def frame(self, t, moving):
        level = self.level() if callable(self.level) else None
        speech = skin.ribbon_amplitude(speaking=True, motion=moving, level=level)
        now = time.monotonic()
        if moving:
            dt = now - self.last if self.last is not None else 0.
            self.fade_elapsed += max(0., dt)
            self.presence = skin.ribbon_presence(self.fade_from, self.speaking, self.fade_elapsed)
            if self.last is not None:
                self.follow = skin.ribbon_ease(self.follow, speech, dt)
            elif self.presence < .05:
                self.follow = speech  # Swelling from rest: aim at the voice at once; presence eases it in.
        else:
            self.presence = 1. if self.speaking else 0.
            self.fade_from, self.fade_elapsed = self.presence, skin.RIBBON_FADE
            self.follow = speech
        self.amplitude = skin.RIBBON_IDLE + (self.follow - skin.RIBBON_IDLE) * self.presence
        self.last = now if moving else None
        clock = t if moving else 0.
        width, middle = self.ribbon_w, self.ribbon_h / 2
        reach = max(1., middle - self.line_width - 1)
        front_ink, back_ink = self.colours()
        canvas = self.canvas
        canvas.delete("wave")
        strands = ((back_ink, skin.wave_ribbon(clock, self.samples, amplitude=self.amplitude * .7, phase=2.1),
                    max(1, self.line_width - .5)),
                   (front_ink, skin.wave_ribbon(clock, self.samples, amplitude=self.amplitude), self.line_width))
        back_state = "normal" if self.back_visible() else "hidden"
        for index_strand, (ink, values, line_width) in enumerate(strands):
            coords = []
            for index, value in enumerate(values):
                coords += (round(index * (width - 2) / (self.samples - 1) + 1, 2), round(middle - value * reach, 2))
            canvas.create_line(*coords, fill=ink, width=line_width, smooth=True, splinesteps=16,
                               capstyle="round", joinstyle="round", tags=("wave",),
                               state=back_state if index_strand == 0 else "normal")
        self.points = values


class InboxPreview:
    """PINNED & ACTIVE / WORKING / NEEDS YOU: live rows on soft rounded cards that open their thread.

    Every row sits on the same anti-aliased card surface; the hovered row's card eases to a
    brighter glass fill over `skin.HOVER_REVEAL` while motion is allowed."""

    def __init__(self, parent, palette, rows, *, width, on_open, icon_for=None, font=None, mono_font=None,
                 row_height=22, text_hook=None, trim=None, gap=4, motion=None):
        self.palette, self.width, self.on_open = palette, width, on_open
        self.icon_for = icon_for or (lambda _row: None)
        self.font = font or ("TkDefaultFont", 9)
        self.mono = mono_font or ("TkFixedFont", 7, "bold")
        self.row_h, self.text_hook = row_height, text_hook or TextHook()
        self.gap = gap
        self.motion = motion or (lambda: False)
        self.trim = trim or (lambda text, _width: text)
        self.canvas = Canvas(parent, highlightthickness=0, borderwidth=0, background=palette["bg"],
                             width=width, height=1, takefocus=False)
        self.hits, self.hover = [], None
        self.hover_since, self.fade_job, self.fading_out = 0., None, None
        self.canvas.bind("<Configure>", self.resize, add="+")
        self.canvas.bind("<Motion>", self.motion_event, add="+")
        self.canvas.bind("<Leave>", lambda _e: self.set_hover(None), add="+")
        self.canvas.bind("<ButtonRelease-1>", self.click, add="+")
        self.canvas.bind("<Destroy>", lambda _e: self.stop_fade(), add="+")
        self.update(rows)

    def update(self, rows):
        self.sections = skin.inbox_sections(rows)
        self.draw()
        return bool(self.sections)

    def hover_share(self):
        """How far the hover fill has eased in (0..1); 1 at once without motion."""
        if not self.motion():
            return 1.
        return skin.ease_out_cubic((time.monotonic() - self.hover_since) / skin.HOVER_REVEAL)

    def card_fill(self, row, share):
        p = self.palette
        rest = p.get("card_fill", p.get("card", p["bg"]))
        if row.get("pinned") is True and skin.inbox_tone(row) == "active":
            rest = p.get("glass_fill", p.get("chip", rest))
        lit = p.get("card_hover", p.get("chip", rest))
        key = id(row)
        try:
            if key == self.hover:
                return skin.mix(lit, rest, share)
            if key == self.fading_out:
                return skin.mix(lit, rest, 1 - share)
        except (TypeError, ValueError):
            return lit if key == self.hover else rest
        return rest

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
        share = self.hover_share()
        radius = min(skin.CARD_RADIUS, self.row_h / 2.4)
        pad = max(8, round(self.row_h * .38))
        y = 0
        for number, (heading, rows) in enumerate(self.sections):
            y += 10 if number else 0
            self.text_hook(canvas, 2, y, heading, self.mono, p.get("dim", p["muted"]))
            y += mono_h + 4
            for index, row in enumerate(rows):
                top = y + (self.gap if index else 0)
                canvas_surface(canvas, 0, top, self.width, top + self.row_h, radius, self.card_fill(row, share), p,
                               tags=("card",))
                x = pad
                icon = self.icon_for(row)
                if icon is not None:
                    canvas.create_image(x, top + self.row_h / 2, image=icon, anchor="w")
                    x += icon.width() + 8
                status = skin.inbox_status(row)
                tone = skin.inbox_tone(row)
                ink = p["active"] if tone == "active" else p["need"] if tone == "need" else p["muted"]
                status_w = status_face.measure(status)
                title_room = max(20, self.width - x - status_w - pad - 12)
                title = self.trim(thread_title(row), title_room)
                self.text_hook(canvas, x, top + self.row_h / 2, title, self.font, p["fg"], anchor="w")
                self.text_hook(canvas, self.width - pad, top + self.row_h / 2, status, self.font, ink, anchor="e")
                self.hits.append((top, top + self.row_h, row))
                y = top + self.row_h
        canvas.configure(height=max(1, y))
        canvas.configure(cursor="hand2" if self.hits else "")

    def resize(self, event):
        if event.width > 40 and event.width != self.width:
            self.width = event.width
            self.draw()

    def row_at(self, y):
        return next((row for top, bottom, row in self.hits if top <= y < bottom), None)

    def stop_fade(self):
        if self.fade_job is not None:
            try:
                self.canvas.after_cancel(self.fade_job)
            except Exception:
                pass
            self.fade_job = None

    def fade_step(self):
        self.fade_job = None
        if not self.canvas.winfo_exists():
            return
        self.draw()
        if self.hover_share() < 1:
            self.fade_job = self.canvas.after(FRAME_MS, self.fade_step)
        else:
            self.fading_out = None

    def set_hover(self, row):
        key = id(row) if row is not None else None
        if key != self.hover:
            self.fading_out, self.hover = self.hover, key
            self.hover_since = time.monotonic()
            self.stop_fade()
            self.draw()
            if self.motion() and self.hover_share() < 1:
                self.fade_job = self.canvas.after(FRAME_MS, self.fade_step)
            else:
                self.fading_out = None

    def motion_event(self, event):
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
    """The site's segmented control (.hwc-seg) as a sleek rounded pill: a soft track with a hairline,
    the chosen option on an anti-aliased lavender thumb with plum ink. The thumb glides to a new
    choice (cubic ease-out over `skin.SEGMENT_SLIDE`) and a hovered option gets a faint glass fill.
    Focusable; the arrow keys, Home and End move the choice, Space/Return keep it.

    `variable` holds an option key ("" selects none). `on_pick(key)` runs on every user pick.
    `motion()` gates the glide (Reduce Motion / Low resource snap)."""

    def __init__(self, parent, palette, options, variable, *, font=None, height=34, on_pick=None, name="",
                 motion=None):
        self.palette, self.options, self.variable = palette, list(options), variable
        self.font = font or ("TkDefaultFont", 9, "bold")
        self.height, self.on_pick = height, on_pick
        self.motion = motion or (lambda: False)
        self.canvas = Canvas(parent, highlightthickness=0, borderwidth=0, background=palette["bg"],
                             height=height + 6, width=1, takefocus=True, cursor="hand2")
        self.canvas.accessible_name = name
        self.focused = False
        self.hovered = None
        self.hits = []
        keys = [key for key, _label in self.options]
        current = variable.get()
        self.thumb = float(keys.index(current)) if current in keys else None
        self.slide_from, self.slide_since, self.slide_job = self.thumb, 0., None
        self.trace = variable.trace_add("write", lambda *_: self.chosen_changed())
        self.canvas.bind("<Configure>", lambda _e: self.draw(), add="+")
        self.canvas.bind("<ButtonRelease-1>", self.click, add="+")
        self.canvas.bind("<Motion>", self.hover_at, add="+")
        self.canvas.bind("<Leave>", lambda _e: self.set_hovered(None), add="+")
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
        self.stop_slide()

    def stop_slide(self):
        if self.slide_job is not None:
            try:
                self.canvas.after_cancel(self.slide_job)
            except Exception:
                pass
            self.slide_job = None

    def target(self):
        keys = [key for key, _label in self.options]
        chosen = self.variable.get()
        return float(keys.index(chosen)) if chosen in keys else None

    def chosen_changed(self):
        goal = self.target()
        if goal is None or self.thumb is None or not self.motion():
            self.stop_slide()
            self.thumb = goal
            self.draw()
            return
        self.slide_from, self.slide_since = self.thumb, time.monotonic()
        self.stop_slide()
        self.slide()

    def slide(self):
        self.slide_job = None
        if not self.canvas.winfo_exists():
            return
        goal = self.target()
        if goal is None:
            self.thumb = None
        else:
            self.thumb = skin.eased(self.slide_from, goal, time.monotonic() - self.slide_since, skin.SEGMENT_SLIDE)
        self.draw()
        if goal is not None and abs(self.thumb - goal) > .002:
            self.slide_job = self.canvas.after(FRAME_MS, self.slide)
        else:
            self.thumb = goal

    def set_focus(self, focused):
        self.focused = focused
        self.draw()

    def set_hovered(self, key):
        if key != self.hovered:
            self.hovered = key
            self.draw()

    def hover_at(self, event):
        self.set_hovered(next((key for x1, x2, key in self.hits if x1 <= event.x < x2), None))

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
        radius = min(skin.SEGMENT_RADIUS, self.height / 2)
        line = p.get("focus", skin.LIME) if self.focused else p.get("track_line", p.get("card_line", track))
        canvas_surface(canvas, 0, top, width, top + self.height, radius, track, p,
                       outline=line, weight=2 if self.focused else 1, tags=("track",))
        inner = 3
        cell = (width - inner * 2 - inner * (len(self.options) - 1)) / len(self.options)
        self.hits = []
        chosen = self.variable.get()
        thumb = self.thumb if self.thumb is not None else self.target()
        if self.hovered is not None and self.hovered != chosen:
            index = next(i for i, (key, _label) in enumerate(self.options) if key == self.hovered)
            x1 = inner + index * (cell + inner)
            canvas_surface(canvas, x1, top + inner, x1 + cell, top + self.height - inner, max(2, radius - inner),
                           skin.mix(p["fg"], track, .07) if p.get("skin") else p.get("hover", track), p,
                           tags=("hover",))
        if thumb is not None:
            x1 = inner + thumb * (cell + inner)
            canvas_surface(canvas, x1, top + inner, x1 + cell, top + self.height - inner, max(2, radius - inner),
                           p.get("seg_fill", skin.LAVENDER), p, tags=("thumb",))
        for index, (key, label) in enumerate(self.options):
            x1 = inner + index * (cell + inner)
            # Ink flips to the thumb's plum once the thumb covers most of this cell.
            under = thumb is not None and abs(thumb - index) < .5
            ink = p.get("seg_ink", skin.LIME_INK) if under else (p["fg"] if key == self.hovered else p["muted"])
            canvas.create_text(x1 + cell / 2, top + self.height / 2, text=label, font=self.font, fill=ink)
            self.hits.append((x1, x1 + cell + inner, key))


SUPERSAMPLE = 4


def layout_glyph(kind, size, ink):
    """A crisp, supersampled layout icon: "portrait" (a circular face), "text" (caption lines) or
    "pill" (a rounded capsule strip). `size` is the square side in device pixels."""
    from PIL import Image, ImageDraw

    s = SUPERSAMPLE
    big = size * s
    image = Image.new("RGBA", (big, big))
    draw = ImageDraw.Draw(image)
    stroke = max(s, round(big * .09))
    if kind == "portrait":
        pad = stroke / 2 + s
        draw.ellipse((pad, pad, big - pad, big - pad), outline=ink, width=stroke)
        head = big * .17
        cx, cy = big / 2, big * .41
        draw.ellipse((cx - head, cy - head, cx + head, cy + head), fill=ink)
        mask = Image.new("L", (big, big))
        ImageDraw.Draw(mask).ellipse((pad, pad, big - pad, big - pad), fill=255)
        shoulders = Image.new("RGBA", (big, big))
        ImageDraw.Draw(shoulders).ellipse((big * .22, big * .63, big * .78, big * 1.1), fill=ink)
        image.paste(shoulders, (0, 0), Image.composite(shoulders.getchannel("A"), Image.new("L", (big, big)), mask))
    elif kind == "text":
        line = max(s, round(big * .11))
        left = big * .14
        for top, right in ((.24, .86), (.47, .86), (.70, .6)):
            y = big * top
            draw.rounded_rectangle((left, y, big * right, y + line), radius=line / 2, fill=ink)
    else:  # "pill"
        top, bottom = big * .3, big * .7
        draw.rounded_rectangle((stroke / 2 + s, top, big - stroke / 2 - s, bottom), radius=(bottom - top) / 2,
                               outline=ink, width=stroke)
        dot = (bottom - top) * .22
        cx, cy = big * .3, (top + bottom) / 2
        draw.ellipse((cx - dot, cy - dot, cx + dot, cy + dot), fill=ink)
    return image.resize((size, size), Image.Resampling.LANCZOS)


class IconSegmented:
    """A compact icon-only segmented pill for the header (Mac Build 46 layout switcher).

    No words: each option is a supersampled PIL glyph on a soft rounded track, the chosen one on a
    lavender thumb that glides (`skin.SEGMENT_SLIDE`). Each option is its own tiny canvas (a slice of
    one rendered pill), so each keeps its own hover tooltip. `frame` takes focus; the arrow keys, Home and End
    move the choice and a click picks. On clear glass each slice is layered as alpha art.

    `options` are (key, label, glyph kind); `variable` holds the chosen key."""

    def __init__(self, parent, palette, options, variable, *, cell=24, height=22, glyph=14, on_pick=None,
                 name="", motion=None, theme=None, tooltip=None):
        from tkinter import Frame

        self.palette, self.options, self.variable = palette, list(options), variable
        self.cell, self.height, self.glyph = cell, height, glyph
        self.on_pick, self.theme = on_pick, theme
        self.motion = motion or (lambda: False)
        self.frame = Frame(parent, background=palette["bg"], takefocus=True, highlightthickness=0, bd=0,
                           cursor="hand2")
        self.frame.accessible_name = name
        self.focused = False
        self.hovered = None
        self.images = {}
        self.canvases, self.items, self.photos, self.glass = [], [], [None] * len(self.options), []
        width = self.width
        bounds = [0] + [self.inner + (index + 1) * (self.cell + self.inner) - self.inner // 2
                        for index in range(len(self.options) - 1)] + [width]
        self.slices = [(bounds[i], bounds[i + 1]) for i in range(len(self.options))]
        for index, (key, label, _kind) in enumerate(self.options):
            x1, x2 = self.slices[index]
            canvas = Canvas(self.frame, highlightthickness=0, borderwidth=0, background=palette["bg"],
                            width=x2 - x1, height=height, takefocus=False, cursor="hand2")
            canvas.pack(side="left")
            canvas.accessible_name = label
            canvas.bind("<Enter>", lambda _e, key=key: self.set_hovered(key), add="+")
            canvas.bind("<Leave>", lambda _e, key=key: self.hovered == key and self.set_hovered(None), add="+")
            canvas.bind("<ButtonRelease-1>", lambda _e, key=key: self.click(key), add="+")
            self.canvases.append(canvas)
            self.items.append(canvas.create_image(0, 0, anchor="nw"))
            if tooltip is not None:
                tooltip(canvas, label)
        keys = [key for key, *_ in self.options]
        current = variable.get()
        self.thumb = float(keys.index(current)) if current in keys else None
        self.slide_from, self.slide_since, self.slide_job = self.thumb, 0., None
        self.trace = variable.trace_add("write", lambda *_: self.chosen_changed())
        frame = self.frame
        frame.bind("<FocusIn>", lambda _e: self.set_focus(True), add="+")
        frame.bind("<FocusOut>", lambda _e: self.set_focus(False), add="+")
        for key, step in (("Left", -1), ("Right", 1), ("Up", -1), ("Down", 1)):
            frame.bind(f"<KeyPress-{key}>", lambda _e, step=step: self.move(step), add="+")
        frame.bind("<KeyPress-Home>", lambda _e: self.pick(self.options[0][0]), add="+")
        frame.bind("<KeyPress-End>", lambda _e: self.pick(self.options[-1][0]), add="+")
        frame.bind("<Destroy>", self.destroyed, add="+")
        if theme is not None and hasattr(theme, "glass_text_active"):
            from .glass_ink import watch_canvas_art

            self.glass = [watch_canvas_art(theme, canvas, item, lambda index=index: self.slice_art(index))
                          for index, (canvas, item) in enumerate(zip(self.canvases, self.items))]
        self.draw()

    inner = 2

    @property
    def width(self):
        return self.inner * 2 + len(self.options) * self.cell + (len(self.options) - 1) * self.inner

    @property
    def accessible_value(self):
        return {key: label for key, label, _kind in self.options}.get(self.variable.get(), "None")

    def destroyed(self, event):
        if event.widget is not self.frame:
            return
        try:
            self.variable.trace_remove("write", self.trace)
        except Exception:
            pass
        self.stop_slide()

    def stop_slide(self):
        if self.slide_job is not None:
            try:
                self.frame.after_cancel(self.slide_job)
            except Exception:
                pass
            self.slide_job = None

    def target(self):
        keys = [key for key, *_ in self.options]
        chosen = self.variable.get()
        return float(keys.index(chosen)) if chosen in keys else None

    def chosen_changed(self):
        goal = self.target()
        if goal is None or self.thumb is None or not self.motion():
            self.stop_slide()
            self.thumb = goal
            self.draw()
            return
        self.slide_from, self.slide_since = self.thumb, time.monotonic()
        self.stop_slide()
        self.slide()

    def slide(self):
        self.slide_job = None
        if not self.frame.winfo_exists():
            return
        goal = self.target()
        self.thumb = None if goal is None else skin.eased(self.slide_from, goal, time.monotonic() - self.slide_since,
                                                          skin.SEGMENT_SLIDE)
        self.draw()
        if goal is not None and abs(self.thumb - goal) > .002:
            self.slide_job = self.frame.after(FRAME_MS, self.slide)
        else:
            self.thumb = goal

    def set_focus(self, focused):
        self.focused = focused
        self.draw()

    def set_hovered(self, key):
        if key != self.hovered:
            self.hovered = key
            self.draw()

    def pick(self, key):
        if key != self.variable.get():
            self.variable.set(key)
        if self.on_pick is not None:
            self.on_pick(key)
        return "break"

    def move(self, step):
        keys = [key for key, *_ in self.options]
        current = self.variable.get()
        index = keys.index(current) if current in keys else (-1 if step > 0 else len(keys))
        return self.pick(keys[max(0, min(len(keys) - 1, index + step))])

    def click(self, key):
        try:
            self.frame.focus_set()
        except Exception:
            pass
        return self.pick(key)

    def art(self):
        """The whole pill as one RGBA image (track, hover, thumb, glyphs), supersampled."""
        from PIL import Image, ImageDraw

        p = self.palette
        chosen = self.variable.get()
        thumb = self.thumb if self.thumb is not None else self.target()
        key = (round(thumb, 3) if thumb is not None else None, self.hovered, self.focused, chosen,
               tuple(sorted((k, v) for k, v in p.items() if isinstance(v, str))))
        if key in self.images:
            return self.images[key]
        s = SUPERSAMPLE
        width, height = self.width, self.height
        big = Image.new("RGBA", (width * s, height * s))
        draw = ImageDraw.Draw(big)
        track = p.get("track") or skin.mix("#000000", p.get("card", p["bg"]), .3)
        line = p.get("focus", skin.LIME) if self.focused else p.get("track_line", p.get("card_line", track))
        weight = (2 if self.focused else 1) * s
        draw.rounded_rectangle((0, 0, width * s - 1, height * s - 1), radius=height * s / 2, fill=track,
                               outline=line, width=weight)
        inner, cell = self.inner, self.cell
        radius = (height - 2 * inner) * s / 2

        def cell_box(position):
            x1 = inner + position * (cell + inner)
            return (x1 * s, inner * s, (x1 + cell) * s - 1, (height - inner) * s - 1)

        keys = [k for k, *_ in self.options]
        if self.hovered is not None and self.hovered != chosen and self.hovered in keys:
            hover = skin.mix(p["fg"], track, .1) if p.get("skin") else p.get("hover", skin.mix(p["fg"], track, .1))
            draw.rounded_rectangle(cell_box(keys.index(self.hovered)), radius=radius, fill=hover)
        if thumb is not None:
            draw.rounded_rectangle(cell_box(thumb), radius=radius, fill=p.get("seg_fill", skin.LAVENDER))
        image = big.resize((width, height), Image.Resampling.LANCZOS)
        size = min(self.glyph, height - 2 * inner - 2)
        for index, (option, _label, kind) in enumerate(self.options):
            under = thumb is not None and abs(thumb - index) < .5
            ink = p.get("seg_ink", skin.LIME_INK) if under else (p["fg"] if option == self.hovered else p["muted"])
            x1 = inner + index * (cell + inner)
            image.alpha_composite(layout_glyph(kind, size, ink),
                                  (round(x1 + (cell - size) / 2), round((height - size) / 2)))
        if len(self.images) >= 24:
            self.images.clear()
        self.images[key] = image
        return image

    def slice_art(self, index):
        """One option's slice of the pill; the same image object until the art changes."""
        whole = self.art()
        if getattr(self, "_cut", (None,))[0] is not whole:
            self._cut = whole, [whole.crop((x1, 0, x2, self.height)) for x1, x2 in self.slices]
        return self._cut[1][index]

    def draw(self):
        from PIL import Image, ImageTk

        if not self.frame.winfo_exists():
            return
        p = self.palette
        self.frame.configure(background=p["bg"])
        whole = self.art()
        ground = Image.new("RGBA", whole.size, p["bg"])
        ground.alpha_composite(whole)
        for index, (canvas, item) in enumerate(zip(self.canvases, self.items)):
            x1, x2 = self.slices[index]
            canvas.configure(background=p["bg"])
            photo = ImageTk.PhotoImage(ground.crop((x1, 0, x2, self.height)), master=canvas)
            canvas.itemconfigure(item, image=photo)
            self.photos[index] = photo
        for refresh in self.glass:
            try:
                refresh()
            except Exception:
                pass
