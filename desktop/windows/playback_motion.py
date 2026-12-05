"""Playback-driven lights on both sides of the native tray window's edge."""

import ctypes
from collections import deque
import math
import sys
import time
from typing import NamedTuple

from .outer_glow import OuterGlow
from .design import perimeter_swatch
from .portrait import EYE_STEPS

class _Response(NamedTuple):
    neighbor: int
    mix: float
    gain: float
    attack: float
    release: float


# The direct response also drives the little four-band voice indicator. Other
# lights emphasize different harmonics, with a mix of short accents and long tails.
_RESPONSES = (
    _Response(0, 0., 1., .145, .385),
    _Response(-1, .27, .62, .230, .590),
    _Response(1, .18, .92, .115, .315),
    _Response(2, .34, .79, .280, .510),
)
# Perimeter offset, width, primary band, delay in seconds, response.
_POOLS = (
    (.035, .0135, 0, 0, 0), (.096, .0145, 3, .040, 2),
    (.157, .0150, 2, .195, 1), (.222, .0140, 1, .120, 3),
    (.289, .0135, 1, 0, 0), (.351, .0145, 0, .160, 1),
    (.413, .0145, 3, .250, 3), (.477, .0140, 2, .080, 2),
    (.541, .0150, 2, 0, 0), (.603, .0135, 1, .280, 1),
    (.667, .0135, 0, .235, 3), (.730, .0140, 3, .185, 1),
    (.793, .0145, 3, 0, 0), (.855, .0145, 2, .315, 3),
    (.919, .0150, 1, .060, 2), (.977, .0135, 0, .095, 2),
)
_LONGEST_DELAY = max(pool[3] for pool in _POOLS)
_WAVEFORM_POOLS = (0, 4, 8, 12)  # The undelayed pool for each frequency band.
_STILL = (.62, .55, .49, .60, .69, .54, .45, .58,
          .65, .53, .50, .61, .59, .47, .52, .57)
_BINS = 256
_UNSET = object()
_FADE_SECONDS = .68


def _allows_motion():
    if sys.platform != "win32":
        return True
    enabled = ctypes.c_int()
    ok = ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(enabled), 0)
    return bool(ok and enabled.value)


class _Envelope:
    def __init__(self):
        self.phase = .018
        self.reset()

    def reset(self):
        self.levels = [0.] * len(_POOLS)
        self.history = deque()
        self.last = None

    def step(self, now, bands, still):
        if still:
            return _STILL
        if isinstance(bands, (int, float)):
            bands = (bands,) * 4
        self.history.appendleft((now, bands))
        while len(self.history) > 1 and self.history[-2][0] <= now - _LONGEST_DELAY:
            self.history.pop()
        delta = .040 if self.last is None else min(.12, max(0, now - self.last))
        self.last = now
        volume = max(bands)
        # Speed is in highlights per second: doubling their density keeps the pulse soft.
        self.phase = (self.phase + delta * (.296 + .144 * volume) / len(_POOLS)) % 1.
        for i, (_, _, band, delay, response_index) in enumerate(_POOLS):
            response = _RESPONSES[response_index]
            sample = bands if not delay else next(
                (values for when, values in self.history if when <= now - delay), (0.,) * 4)
            neighbor = (band + response.neighbor) % 4
            energy = sample[band] + response.mix * (sample[neighbor] - sample[band])
            target = response.gain * energy
            previous = self.levels[i]
            tau = response.attack if target > previous else response.release
            self.levels[i] = previous + (target - previous) * -math.expm1(-delta / tau)
        return self.levels

    def edge(self, levels, still):
        # A continuous light guide follows the strongest smoothed band. The
        # individual highlights sit on this shared light, including at the wrap seam.
        guide = .32 * max(levels)
        profile = [guide] * _BINS
        for i, ((offset, width, *_), level) in enumerate(zip(_POOLS, levels)):
            # Alternating directions let syllables shift individual highlights a
            # few pixels along the edge while the overall flow continues clockwise.
            drift = (.0032 if i % 2 else -.0032) * level
            shift = 0. if still else self.phase + .0035 * math.sin(math.tau * self.phase + i * .8) + drift
            center = ((offset + shift) % 1.) * _BINS
            radius = width * (1.04 + .26 * level) * _BINS
            # Outside four standard deviations, energy is below one colour step.
            for j in range(math.floor(center - 4 * radius), math.ceil(center + 4 * radius) + 1):
                profile[j % _BINS] += .70 * level * math.exp(-.5 * ((j - center) / radius) ** 2)
        return [min(63, round(value * 63)) for value in profile]


def _rgb(value):
    return bytes.fromhex(value.lstrip("#"))


def _palette(background, ink, mode):
    bg, accent = _rgb(background), _rgb(ink)
    result = []
    for distance in range(32):
        # A readable core remains inside the panel when a screen edge clips the
        # outer bloom. The inner edge fades back into the panel background.
        d = distance / 31.
        alpha = (.55 * math.exp(-.5 * (d / .28) ** 2) + .45 * (1. - d) ** 1.5)
        weight = 1. if mode == "dark" else .95
        result.append([bytes(round(c + (h - c) * alpha * weight * (heat / 63.) ** .8)
                             for c, h in zip(bg, accent)) for heat in range(64)])
    return result


def _rim_point(x, y, width, height, inset):
    """Map a pixel to distance along the rounded light guide and distance from it."""
    radius = min(inset * 8 / 7, width / 2., height / 2.)
    core = max(.25, radius - inset * .23)
    dx = x - min(width - radius, max(radius, x))
    dy = y - min(height - radius, max(radius, y))
    horizontal, vertical = width - 2 * radius, height - 2 * radius
    arc = math.pi * core / 2
    if dy < 0 and not dx:
        along = x - radius
    elif dx > 0 and dy < 0:
        along = horizontal + core * math.atan2(dx, -dy)
    elif dx > 0 and not dy:
        along = horizontal + arc + y - radius
    elif dx > 0 and dy > 0:
        along = horizontal + arc + vertical + core * math.atan2(dy, dx)
    elif dy > 0 and not dx:
        along = horizontal + 2 * arc + vertical + width - radius - x
    elif dx < 0 and dy > 0:
        along = 2 * horizontal + 2 * arc + vertical + core * math.atan2(-dx, dy)
    elif dx < 0 and not dy:
        along = 2 * horizontal + 3 * arc + vertical + height - radius - y
    else:
        along = 2 * (horizontal + vertical) + 3 * arc + core * math.atan2(-dy, -dx)
    perimeter = 2 * (horizontal + vertical) + 4 * arc
    distance = abs(math.hypot(dx, dy) - core)
    return int(along / perimeter * _BINS) % _BINS, min(31, round(31 * distance / (inset * .77)))


def spill(compact):
    """Inward playback light in DIPs: (edge depth, extra depth at the corners, corner reach).

    The compact strip keeps a narrower spill so the title beside the portrait stays clear.
    """
    return (4., 4., 22.) if compact else (6., 8., 40.)


class EdgeLights:
    """Own the Home perimeter lifecycle; read() returns a fresh PlaybackFrame or None.

    on_change receives metadata changes and transitions into and out of a natural
    fade. The last frame remains available through that fade.
    """

    def __init__(self, content, theme, *, read=None, on_change=None, allowed=None, on_close=None, on_eye_change=None, static_read=None, outer_host=None):
        from tkinter import Canvas

        self.content, self.theme = content, theme
        self.outer_host = outer_host
        self.scheduler = content.nametowidget(".")  # Own all after commands on the Tk interpreter root.
        self.read, self.on_change, self.allowed, self.on_close = read, on_change, allowed, on_close
        self.static_read = static_read
        self.on_eye_change = on_eye_change
        self.eye_step = 0
        self.clock = time.monotonic
        # The compact strip keeps a narrower rim so its output chips clear the bottom edge.
        self.inset = max(1, theme.px(5 if getattr(content, "compact_view", False) is True else 7))
        self.envelope = _Envelope()
        self.timer = self.mark = None
        self.outer = OuterGlow()  # Native resources are allocated on the first eligible frame.
        self.mapping = []
        self.key = self.static_key = None
        self.alive = True
        self.lit = False
        self.fallback_lit = False
        self.metadata = _UNSET
        self.frame = None
        self.last_heat = None
        self.fade_started = None
        self.ended_naturally = False
        self.motion_check = 0.
        self.motion_mode = None
        self.moving = True
        self.strips = []
        for placement in (
                dict(x=0, y=0, relwidth=1, height=self.inset),
                dict(x=0, rely=1, relwidth=1, height=self.inset, anchor="sw"),
                dict(x=0, y=self.inset, width=self.inset, relheight=1, height=-2*self.inset),
                dict(relx=1, y=self.inset, width=self.inset, relheight=1, height=-2*self.inset, anchor="ne")):
            strip = Canvas(content, bd=0, highlightthickness=0, takefocus=False, background=theme.colors["bg"])
            strip.place(**placement)
            self.strips.append(strip)
        # The first strip is destroyed with every home rebuild. Binding here
        # avoids retaining callbacks on the long-lived page across rebuilds.
        self.anchor = self.strips[0]
        self.anchor.bind("<Destroy>", self._destroy)
        self._host_unmap_id = self._host_map_id = None
        if self.outer_host is not None:
            self._host_unmap_id = self.outer_host.bind("<Unmap>", self._host_unmap, add="+")
            self._host_map_id = self.outer_host.bind("<Map>", self._host_map, add="+")
            self.anchor.bind("<Map>", lambda _event: self.refresh())
        else:
            self.anchor.bind("<Unmap>", self._unmap)
            self.anchor.bind("<Map>", lambda _event: self.refresh())
        self.timer = self.scheduler.after_idle(self.refresh)

    def _viewable(self):
        target = self.outer_host if self.outer_host is not None else self.content
        if not target.winfo_exists():
            return False
        if target.winfo_viewable():
            return True
        try:
            top = target.winfo_toplevel()
            managed = True if target is top else bool(target.winfo_manager() or target.winfo_ismapped())
            return bool(managed and top.state() == "normal")
        except Exception:
            return False

    def _host_unmap(self, event):
        if event is None or event.widget is self.outer_host:
            self._unmap(event)

    def _host_map(self, event):
        if event is None or event.widget is self.outer_host:
            self.refresh()

    def waveform(self, parent):
        from tkinter import Canvas

        self.mark = Canvas(parent, width=self.theme.px(16), height=self.theme.px(15),
                           bd=0, highlightthickness=0, background=self.theme.colors["bg"], takefocus=False)
        self.bars = [self.mark.create_line(0, 0, 0, 0, capstyle="round", state="hidden") for _ in range(4)]
        return self.mark

    def _cancel(self):
        if self.timer is not None:
            self.scheduler.after_cancel(self.timer)
            self.timer = None

    def _unmap(self, _event):
        self._cancel()
        if self.alive:
            self._stop(False)
            if self.metadata is not _UNSET:
                self._notify()

    def _destroy(self, _event):
        if not self.alive:
            return
        self._cancel()
        self.alive = False
        if self.outer_host is not None and self.outer_host.winfo_exists():
            for seq, fid in (("<Unmap>", self._host_unmap_id), ("<Map>", self._host_map_id)):
                if fid:
                    try:
                        self.outer_host.unbind(seq, fid)
                    except Exception:
                        pass
        self._host_unmap_id = self._host_map_id = None
        self.outer.close()
        self.lit = False
        self.frame = self.fade_started = self.last_heat = None
        self.ended_naturally = False
        for photo, _, _ in self.mapping:
            if getattr(photo, "name", None):
                try:
                    photo.tk.call("image", "delete", photo.name)
                except Exception:
                    pass
                photo.name = None
        self.mapping.clear()
        if self.on_close is not None:
            self.on_close()

    def close(self):
        """Idempotently release the reader and drawing widgets before a home rebuild."""
        if not self.alive:
            return
        self._destroy(None)
        for strip in self.strips:
            if strip.winfo_exists():
                strip.destroy()
        if self.mark is not None and self.mark.winfo_exists():
            self.mark.destroy()

    def refresh(self):
        """Resample after a selection/policy change, or at the normal visible-only tick."""
        if not self.alive:
            return
        self._cancel()
        if not self._viewable():
            self._stop(False)
            if self.metadata is not _UNSET:
                self._notify()
            return
        allowed = self.allowed is None or self.allowed()
        low = getattr(self.theme, "low_resource", False)
        read = self.static_read if low else self.read
        frame = read() if allowed and read else None
        now = self.clock()
        if frame is not None:
            if self.releasing:
                # A new clip supersedes the tail from its current brightness.
                gain = self._gain(now)
                levels = [v * gain for v in self.envelope.levels]
                self.envelope.reset()
                self.envelope.levels = levels
            self.frame, self.fade_started, self.ended_naturally = frame, None, False
            self.update(frame.bands)
        elif (not low and allowed and self.frame is not None and self.last_heat is not None
              and self.moving and self.theme.mode != "contrast" and _allows_motion()):
            if self.fade_started is None:
                self.fade_started = now
            gain = self._gain(now)
            if gain:
                # Freeze the actual last spatial profile. Feeding the envelope
                # silence would let delayed bands arrive and brighten the edge.
                self._paint(self.envelope.levels, [round(v * gain) for v in self.last_heat], gain)
            else:
                self._stop(True)
        else:
            self._stop(allowed and (self.frame is not None or self.ended_naturally))
        self._notify()
        if self.alive and allowed and not low:
            self.timer = self.scheduler.after(40 if self.frame is not None and self.moving else 200, self.refresh)

    @property
    def releasing(self):
        return self.fade_started is not None

    def _gain(self, now):
        fraction = min(1., max(0., (now - self.fade_started) / _FADE_SECONDS))
        return 1. - fraction * fraction * (3. - 2. * fraction)

    def _stop(self, natural):
        self.frame = self.fade_started = self.last_heat = None
        self.ended_naturally = natural
        self.update(None)

    def _notify(self):
        frame = self.frame
        metadata = ((frame.title, frame.agent, frame.voice, self.releasing) if frame is not None else
                    (None, self.ended_naturally))
        if metadata != self.metadata:
            self.metadata = metadata
            if self.on_change is not None:
                self.on_change(frame)

    def sync_position(self):
        """Follow a native move even during a static, reduced-motion frame."""
        if self.alive and self.lit:
            if self._viewable() and (self.allowed is None or self.allowed()):
                if not self.fallback_lit and not self.outer.sync_position():
                    self.static_key = None  # Re-evaluate the native surface and inner fallback on the next tick.
            else:
                self._stop(False)
                self._notify()

    def _geometry(self):
        from tkinter import PhotoImage

        w, h, n = self.content.winfo_width(), self.content.winfo_height(), self.inset
        glow = getattr(self.theme, "glow_colour", "Lime")
        key = (w, h, self.theme.mode, self.theme.colors["bg"], glow)
        if min(w, h) <= 2 * n or self.key == key:
            return
        mode = self.theme.mode
        self.ink = self.theme.colors["fg"] if mode == "contrast" else ("#E4FF55" if mode == "dark" else "#A7BE08")
        if mode != "contrast" and glow != "Lime":
            self.ink = perimeter_swatch(glow, mode)
        self.palette = _palette(key[3], self.ink, mode)
        self.mapping = []
        for strip, (ox, oy, sw, sh) in zip(self.strips, (
                (0, 0, w, n), (0, h - n, w, n), (0, n, n, h - 2 * n), (w - n, n, n, h - 2 * n))):
            photo = PhotoImage(master=strip, width=sw, height=sh)
            strip.delete("all")
            strip.configure(background=key[3])
            strip.create_image(0, 0, image=photo, anchor="nw")
            pixels = [_rim_point(ox + x + .5, oy + y + .5, w, h, n) for y in range(sh) for x in range(sw)]
            self.mapping.append((photo, f"P6\n{sw} {sh}\n255\n".encode("ascii"), pixels))
        self.key = key

    def _blank_fallback(self):
        if self.fallback_lit:
            for image, _, _ in self.mapping:
                image.blank()
            self.fallback_lit = False

    def _eyes(self, step):
        if self.eye_step != step:
            self.eye_step = step
            if self.on_eye_change is not None:
                self.on_eye_change(step)

    def update(self, bands):
        if not self.alive:
            return
        if bands is None:
            self.outer.hide()
            self._eyes(0)
            if self.lit:
                self._blank_fallback()
                if self.mark is not None and self.mark.winfo_exists():
                    self.mark.itemconfigure("all", state="hidden")
            self.lit = False
            self.envelope.reset()
            self.static_key = None
            return
        now = self.clock()
        surface = self.outer_host if (self.outer_host is not None and not self.anchor.winfo_viewable()) else self.content
        size = (surface.winfo_width(), surface.winfo_height())
        visual_key = (*size, self.theme.mode, self.theme.colors["bg"], getattr(self.theme, "glow_colour", "Lime"))
        if now >= self.motion_check or self.motion_mode != self.theme.mode:
            self.moving = (not getattr(self.theme, "low_resource", False)
                           and self.theme.mode != "contrast" and _allows_motion())
            self.motion_mode = self.theme.mode
            self.motion_check = now + 1.
        if self.theme.mode == "contrast":
            self.outer.hide()
        if min(size) <= 2 * self.inset or (not self.moving and self.static_key == visual_key):
            return
        levels = self.envelope.step(now, bands, not self.moving)
        self.last_heat = self.envelope.edge(levels, not self.moving)
        self._paint(levels, self.last_heat, 1.)
        self.static_key = None if self.moving else visual_key

    def _paint(self, levels, heat, gain):
        self._eyes(round(gain * (2 + round((EYE_STEPS - 2) * max(levels)))))
        compact = getattr(self.content, "compact_view", False) is True and self.anchor.winfo_viewable()
        reach = spill(compact)
        glow = getattr(self.theme, "glow_colour", "Lime")
        options = {} if glow == "Lime" else {"glow": glow}
        toplevel = self.outer_host if self.outer_host is not None else self.content.winfo_toplevel()
        if self.theme.mode != "contrast" and self.outer.paint(toplevel.winfo_id(), heat,
                                                              self.theme.mode, spill=reach, **options):
            # The desktop layer covers the native border and the inner feather in one curve.
            self._blank_fallback()
        elif self.anchor.winfo_viewable():
            self._geometry()
            for photo, header, pixels in self.mapping:
                rgb = b"".join(self.palette[d][heat[p]] for p, d in pixels)
                photo.tk.call(str(photo), "put", header + rgb, "-format", "PPM", "-to", 0, 0)
            self.fallback_lit = True
        if self.mark is not None and self.mark.winfo_exists():
            px, middle = self.theme.px, self.theme.px(15) / 2
            mark_ink = self.theme.colors.get("signal_ink", self.theme.colors.get("fg", "#B3C328"))
            if gain < 1.:
                mark_ink = "#" + bytes(round(bg + gain * (ink-bg)) for bg, ink in
                                       zip(_rgb(self.theme.colors["bg"]), _rgb(mark_ink))).hex()
            for i, (bar, shape, pool) in enumerate(zip(self.bars, (.62, 1., .88, .66), _WAVEFORM_POOLS)):
                x = px(2 + i * 4)
                height = px(6) * gain * (.18 + shape * .84 * levels[pool])
                self.mark.coords(bar, x, middle - height, x, middle + height)
                self.mark.itemconfigure(bar, width=px(2), fill=mark_ink, state="normal")
        self.lit = True
