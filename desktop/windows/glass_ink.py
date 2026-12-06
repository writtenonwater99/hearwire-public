"""A single input-transparent alpha surface for artwork on the keyed tray."""
from functools import lru_cache
from tkinter import TclError

from .outer_glow import LayeredImage


def intersection(first, second):
    left, top = max(first[0], second[0]), max(first[1], second[1])
    right, bottom = min(first[2], second[2]), min(first[3], second[3])
    return (left, top, right, bottom) if left < right and top < bottom else None


def anchored(anchor, available, used, leading, trailing):
    if anchor == "center":
        return (available - used) // 2
    if leading in anchor:
        return 0
    if trailing in anchor:
        return available - used
    return (available - used) // 2


def alive(widget):
    """True while the Tk widget still exists. A destroyed or half-torn-down widget never raises."""
    try:
        return bool(widget.winfo_exists())
    except Exception:
        return False


def centered(widget, image):
    return (widget.winfo_rootx() + (widget.winfo_width() - image.width) // 2,
            widget.winfo_rooty() + (widget.winfo_height() - image.height) // 2)


def canvas_position(canvas, item, image):
    x, y = canvas.coords(item)
    anchor = canvas.itemcget(item, "anchor")
    dx = anchored(anchor, 0, image.width, "w", "e")
    dy = anchored(anchor, 0, image.height, "n", "s")
    return (round(canvas.winfo_rootx() + x + dx - canvas.canvasx(0)),
            round(canvas.winfo_rooty() + y + dy - canvas.canvasy(0)))


@lru_cache(maxsize=24)
def rounded_corners(radius, layers):
    """Render just the corners of a nine-slice surface, including any focus gap."""
    from PIL import Image, ImageDraw

    scale = 4
    extent = (radius * 2 + 1) * scale
    mask = Image.new("RGBA", (extent, extent))
    draw = ImageDraw.Draw(mask)
    for inset, color in layers:
        edge = inset * scale
        draw.rounded_rectangle((edge, edge, extent - edge - 1, extent - edge - 1),
                               radius=(radius - inset) * scale, fill=color)
    nw = mask.resize((radius * 2 + 1,) * 2, Image.Resampling.LANCZOS).crop((0, 0, radius, radius))
    return (nw, nw.transpose(Image.Transpose.FLIP_LEFT_RIGHT), nw.transpose(Image.Transpose.FLIP_TOP_BOTTOM),
            nw.transpose(Image.Transpose.ROTATE_180))


def watch_control_art(theme, control, resolve, native, *, position=None):
    """Use the native control's bounds, states and input for its layered image."""
    from tkinter import PhotoImage

    blank = None

    def present(layered):
        # A rebuild can destroy the control between a queued flush and this call.
        if not alive(control):
            return
        try:
            if layered:
                control.configure(image=blank, compound="image")
            else:
                native()
        except TclError:
            pass

    def refresh():
        nonlocal blank
        if not alive(control):
            return
        if not theme.glass_text_active():
            if blank is not None:
                theme.glass_ink.clear(control, "art")
                present(False)
                blank = None
            return
        image = resolve()
        if image is None:
            return
        if blank is None:
            blank = PhotoImage(master=control, width=image.width, height=image.height)
            theme.glass_ink.set(control, "art", resolve, position or (lambda image: centered(control, image)), present)
        elif (blank.width(), blank.height()) != image.size:
            blank.configure(width=image.width, height=image.height)
            theme.glass_ink.queue()
        else:
            theme.glass_ink.queue()

    def queue(_event=None):
        if blank is not None:
            theme.glass_ink.queue()

    def release(_event):
        nonlocal blank
        if blank is not None and getattr(blank, "name", None):
            try:
                blank.tk.call("image", "delete", blank.name)
            except Exception:
                pass
            blank.name = None
        blank = None

    for event in ("<Enter>", "<Leave>", "<ButtonPress-1>", "<ButtonRelease-1>",
                  "<FocusIn>", "<FocusOut>", "<KeyPress-space>", "<KeyRelease-space>"):
        control.bind(event, queue, add="+")
    control.bind("<Destroy>", release, add="+")
    control.update_glass_ground = refresh
    control.repaint_press = queue
    control.queue_glass_art = queue
    refresh()
    return refresh


def watch_canvas_art(theme, canvas, item, resolve):
    def refresh():
        def present(layered):
            if alive(canvas):
                canvas.itemconfigure(item, state="hidden" if layered else "normal")

        if not alive(canvas):
            return
        if theme.glass_text_active() and resolve() is not None:
            theme.glass_ink.set(canvas, item, resolve, lambda image: canvas_position(canvas, item, image), present)
        elif hasattr(theme, "_glass_ink"):
            theme.glass_ink.clear(canvas, item)
            present(False)

    refresh()
    return refresh


class GlassInk:
    """Redraw on layout and text events only. Keep native widgets as input targets."""

    def __init__(self, theme):
        self.theme, self.root = theme, theme.root
        self.layer = LayeredImage(title="Hearwire glass ink")
        self.entries = {}
        self.bound = set()
        self.shown = set()
        self.pending = False
        self.signature = None
        self._sig_images = None
        self.bitmap = None
        self.cover = None
        self.closed = False
        for event in ("<Configure>", "<Map>", "<Unmap>"):
            self.root.bind(event, self.queue, add="+")

    def set(self, widget, key, image, position, present):
        if widget not in self.bound:
            self.bound.add(widget)
            widget.bind("<Destroy>", lambda event: self.remove(event.widget), add="+")
        self.entries[widget, key] = image, position, present
        self.shown.discard((widget, key))
        self.queue()

    def clear(self, widget, key):
        self.entries.pop((widget, key), None)
        self.shown.discard((widget, key))
        self.queue()

    def remove(self, widget):
        self.bound.discard(widget)
        for key in [key for key in self.entries if key[0] is widget]:
            self.entries.pop(key)
            self.shown.discard(key)
        self.queue()

    def queue(self, _event=None):
        if not self.closed and not self.pending:
            self.pending = True
            if self.theme.defer:
                self.theme.defer(self.flush)
            else:
                self.root.after_idle(self.flush)

    @staticmethod
    def bounds(widget):
        x, y = widget.winfo_rootx(), widget.winfo_rooty()
        return x, y, x + widget.winfo_width(), y + widget.winfo_height()

    def flush(self):
        self.pending = False
        root = self.root
        if self.closed or not root.winfo_exists():
            self.close()
            return
        # Drop entries whose widget is gone (a panel rebuild, a pin toggle) before any Tk call
        # touches them. One dead widget used to raise TclError out of this loop, so the native
        # text under every later entry stayed visible beside its layered copy: doubled text.
        for key in [key for key in self.entries if not alive(key[0])]:
            self.entries.pop(key, None)
            self.shown.discard(key)
            self.bound.discard(key[0])
        active = self.theme.glass_text_active() and root.winfo_viewable()
        parts = []
        if active:
            x, y, right, bottom = bounds = self.bounds(root)
            clips = {}
            for key, (image, position, _present) in list(self.entries.items()):
                widget = key[0]
                try:
                    if widget not in clips:
                        clip = bounds if widget.winfo_viewable() else None
                        parent = widget
                        while clip and parent is not root:
                            clip = intersection(clip, self.bounds(parent))
                            parent = parent.master
                        clips[widget] = clip
                    if not clips[widget]:
                        continue
                    if callable(image):
                        image = image()
                        if image is None:
                            continue
                    sx, sy = position(image)
                except TclError:
                    clips[widget] = None
                    continue
                rect = intersection(clips[widget], (sx, sy, sx + image.width, sy + image.height))
                if rect:
                    parts.append((key, image, (sx - x, sy - y), tuple(
                        value - origin for value, origin in zip(rect, (sx, sy, sx, sy)))))
        desired = set()
        if parts:
            cover = None
            if self.cover is not None and self.cover.winfo_viewable():
                overlap = intersection(bounds, self.bounds(self.cover))
                if overlap:
                    cover = tuple(value - origin for value, origin in zip(overlap, (x, y, x, y)))
            signature = (right - x, bottom - y, cover,
                         tuple((key, id(image), pt, crop) for key, image, pt, crop in parts))
            if signature != self.signature:
                from PIL import Image

                self.bitmap = Image.new("RGBA", signature[:2])
                for _key, image, (sx, sy), crop in parts:
                    self.bitmap.alpha_composite(image.crop(crop), dest=(sx + crop[0], sy + crop[1]))
                if cover:
                    self.bitmap.paste((0, 0, 0, 0), cover)
                self.signature = signature
                self._sig_images = [image for _key, image, *_ in parts]  # keep id()s unique
            if self.layer.paint(self.theme.backdrop.hwnd, self.bitmap, x, y):
                desired = {key for key, *_ in parts}
        else:
            self.layer.close()
            self.signature = self.bitmap = self._sig_images = None
        failed = set()
        for key in desired ^ self.shown:
            if key in self.entries:
                try:
                    self.entries[key][2](key in desired)
                except TclError:
                    failed.add(key)
        if failed:
            # Never leave a layered copy over native ink that could not be hidden: drop the entry
            # and repaint without it, so each label shows exactly one copy.
            for key in failed:
                self.entries.pop(key, None)
            desired -= failed
            self.signature = self._sig_images = None
            self.queue()
        self.shown = desired

    def close(self):
        self.closed = True
        self.layer.close()
        self.entries.clear()
        self.bound.clear()
        self.shown.clear()
        self.signature = self.bitmap = self._sig_images = None
