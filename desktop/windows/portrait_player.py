"""Drive the flyout portrait while its label is visible."""

from functools import lru_cache
import math
from io import BytesIO
from pathlib import Path
import time

from .playback_motion import _allows_motion
from .portrait import EYE_STEPS
from .portrait_motion import PortraitFrames, boost_hair_speaking


@lru_cache(maxsize=3)
def artwork(tint="Lilac", glow="Lime", greyscale=False):
    return PortraitFrames(Path(__file__).with_name("portrait_assets"), tint, glow, greyscale)


@lru_cache(maxsize=160)
def _frame_png(index, pose, size, step, tint="Lilac", glow="Lime", greyscale=False, speaking=False, amp_hair=False):
    art = artwork(tint, glow, greyscale)
    frame = art.frame(index, pose=pose, size=size, glow=step / EYE_STEPS)
    if amp_hair and speaking and not greyscale and step > 0:
        frame = boost_hair_speaking(frame, glow if glow != "Lime" else tint, step / EYE_STEPS)
    buffer = BytesIO()
    frame.save(buffer, format="PNG", compress_level=1)
    return buffer.getvalue()


def eye_pose(model, now, elapsed, moving):
    if model.get("mic") or model.get("opening") or model.get("transcribing"):
        return "attentive"
    if model.get("connected") and model.get("pending"):
        return "waiting"
    acknowledged = model.get("portrait_confirmed_at")
    if acknowledged is not None and 0 <= now - acknowledged < .65:
        return "settled"
    if moving:
        # Two short blinks with different spacing. A hold or a microphone event
        # always wins, including on the first tick after opening the flyout.
        cycle = elapsed % 12.45
        for start in (3.95, 10.6):
            age = cycle - start
            # Each eyelid pose lasts longer than the 60 ms cel exposure.
            if 0 <= age < .204:
                return "closed" if .064 <= age < .140 else "half"
    return "open"


LISTEN_PERIOD = 1.9  # One slow breath of eye light while the microphone is open.
LISTEN_GLOW = (3, 7)  # Eye-light steps: well under speech peaks, clearly above idle.
LISTEN_STILL = 5  # Reduce Motion and High Contrast: a steady glow, no breathing.


def listening_glow(model, elapsed, moving):
    """Eye light for an open microphone, or None to keep the playback level."""
    if not model.get("mic"):
        return None
    if not moving:
        return LISTEN_STILL
    low, high = LISTEN_GLOW
    phase = (1 - math.cos(2 * math.pi * elapsed / LISTEN_PERIOD)) / 2
    return low + round((high - low) * phase)


class PortraitPlayer:
    def __init__(self, label, theme, dip, model):
        self.label, self.theme, self.dip, self.model = label, theme, dip, model
        self.root = label.nametowidget(".")
        self.timer = self.photo = self.last_key = None
        self.original_key = None
        self.layer_key = self.blank = None
        self.started = None
        self.level = 0
        self.motion_check = 0
        self.motion_mode = None
        self.moving = False
        label.bind("<Map>", self._map, add="+")
        # Tk maps the packed label while the flyout is still withdrawn. Its
        # visibility event arrives after the top-level is actually on screen.
        label.bind("<Visibility>", self._map, add="+")
        label.bind("<Unmap>", self._unmap, add="+")
        label.bind("<Destroy>", self._destroy, add="+")
        label.update_glass_ground = self.sync

    def _map(self, event=None):
        if self.started is None and self.label.winfo_viewable():
            self.started = time.monotonic()
            self.motion_check = 0
            self._tick()

    def _unmap(self, event=None):
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None
        self.started = None

    def _destroy(self, event=None):
        self._unmap()
        # Tk images must be released on the UI thread, even if a worker runs
        # the next Python garbage collection after Home is rebuilt.
        for img in (self.photo, self.blank):
            if img is not None and getattr(img, "name", None):
                try:
                    img.tk.call("image", "delete", img.name)
                except Exception:
                    pass
                img.name = None
        self.photo = self.blank = None
        self.original_key = self.last_key = self.layer_key = None

    def show_still(self):
        now = time.monotonic()
        if getattr(self.theme, "low_resource", False):
            self._display(None, "open", self.level)
        else:
            glow = listening_glow(self.model, 0, False)
            self._display(None, eye_pose(self.model, now, 0, False), glow)

    def refresh_preferences(self):
        if self.started is None:
            self.show_still()
            return
        if self.timer is not None:
            self.root.after_cancel(self.timer)
        self._tick()

    def update(self, model, level):
        self.model, self.level = model, level
        # The next wind frame also paints the meter. A still portrait responds
        # to state changes immediately without scheduling a 20 Hz timer.
        if self.started is not None and not self.moving:
            self._paint(time.monotonic())

    def _paint(self, now):
        if getattr(self.theme, "low_resource", False):
            self.moving = False
            self._display(None, "open", self.level)
            return
        if now >= self.motion_check or self.motion_mode != self.theme.mode:
            self.motion_mode = self.theme.mode
            self.moving = self.theme.mode != "contrast" and _allows_motion()
            self.motion_check = now + 1
        elapsed = max(0, now - self.started)
        art = artwork()
        index = int(elapsed * art.fps) % art.frame_count if self.moving else None
        glow = listening_glow(self.model, elapsed, self.moving)
        self._display(index, eye_pose(self.model, now, elapsed, self.moving), glow)

    def _display(self, index, pose, glow=None):
        self.last_key = index, pose, self.theme.px(self.dip), self.level if glow is None else glow
        self.sync()

    def sync(self):
        key = self.last_key
        if key is None:
            return
        tint = getattr(self.theme, "hair_tint", "Lilac") if self.theme.mode != "contrast" else "Lilac"
        glow = getattr(self.theme, "glow_colour", "Lime") if self.theme.mode != "contrast" else "Lime"
        gray = getattr(self.theme, "greyscale_face", False) and self.theme.mode != "contrast"
        amp = getattr(self.theme, "amp_hair_speaking", False) and self.theme.mode != "contrast"
        if tint != "Lilac" or glow != "Lime" or gray or amp:
            key = (*key, tint, glow, gray, bool(self.level), bool(amp))
        if key != self.original_key:
            self._show_original(key)
        self.sync_still_layer(key)

    def sync_still_layer(self, key):
        glass = getattr(self.theme, "glass_text_active", lambda: False)
        layered = getattr(self.theme, "low_resource", False) and glass() is True
        if layered and key != self.layer_key:
            from PIL import Image
            from tkinter import PhotoImage
            from .glass_ink import centered

            image = Image.open(BytesIO(_frame_png(*key))).convert("RGBA")
            if self.blank is None or (self.blank.width(), self.blank.height()) != image.size:
                self.blank = PhotoImage(master=self.label, width=image.width, height=image.height)
            self.theme.glass_ink.set(self.label, "portrait", image, lambda frame: centered(self.label, frame),
                                     lambda visible: self.label.configure(image=self.blank if visible else self.photo))
            self.layer_key = key
        elif not layered and self.layer_key is not None:
            self.theme.glass_ink.clear(self.label, "portrait")
            self.label.configure(image=self.photo)
            self.layer_key = self.blank = None

    def _show_original(self, key):
        data = _frame_png(*key)
        if self.photo is None:
            from tkinter import PhotoImage

            self.photo = PhotoImage(master=self.label, data=data, format="png")
            self.label.configure(image=self.photo)
        else:
            self.photo.configure(data=data, format="png")
        self.original_key = key

    def _tick(self):
        self.timer = None
        if self.started is None or not self.label.winfo_viewable():
            self._unmap()
            return
        now = time.monotonic()
        self._paint(now)
        if getattr(self.theme, "low_resource", False):
            return
        if self.moving:
            # Schedule against absolute time so slow frames skip ahead instead
            # of slowing the breeze or accumulating a backlog on the UI thread.
            fps = artwork().fps
            next_frame = self.started + (int((now - self.started) * fps) + 1) / fps
            delay = max(1, round(1000 * (next_frame - time.monotonic())))
        else:
            delay = 250
        self.timer = self.root.after(delay, self._tick)


# Settings → Design → Show Bella portrait off: Home and the compact strip show this
# compact microphone instead. It is the same ttk Talk button, so tap, hold, keyboard
# and screen-reader names are unchanged; only the art differs.
MIC_FACE_DIP = {False: 30, True: 28}  # Expanded Home, compact strip.


def mic_face_ink(model):
    """The microphone's ink for one panel model: live while listening, plain otherwise."""
    if model.get("mic") or model.get("opening"):
        return "signal_ink"
    return "fg"


class MicFace:
    """Stands in for PortraitPlayer when the portrait is hidden; same interface, no timers."""

    def __init__(self, label, theme, compact, model, *, inline=False):
        self.label, self.theme, self.compact, self.model = label, theme, compact, model
        # Text only: the icon-only Mic beside Mute and Skip uses their glyph size.
        self.inline = inline
        self.key = None
        label.update_glass_ground = self.sync

    def art(self):
        size = None if self.inline else MIC_FACE_DIP[bool(self.compact)]
        ink = mic_face_ink(self.model)
        icon = self.theme.icon
        normal = icon("Talk mic", size=size, ink=ink, gap=0)
        hover = icon("Talk mic", size=size, ink="fg" if ink == "fg" else ink, hover=True, gap=0)
        disabled = icon("Talk mic", size=size, ink="disabled_ink", gap=0)
        return normal, hover, disabled

    def show_still(self):
        self.sync()

    def refresh_preferences(self):
        self.key = None
        self.sync()

    def update(self, model, level):
        self.model = model
        self.sync()

    def sync(self):
        key = (mic_face_ink(self.model), self.theme.mode, self.theme.dpi, self.theme.colors.get("fg"))
        if key == self.key:
            return
        normal, hover, disabled = self.art()
        if normal is None:
            return
        spec = [normal]
        if disabled is not None:
            spec += ["disabled", disabled]
        if hover is not None:
            spec += ["active", hover]
        self.label.configure(image=tuple(spec), compound="image")
        self.key = key
