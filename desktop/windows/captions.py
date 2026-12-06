"""Ephemeral caption surface for expanded Home."""
from dataclasses import dataclass
from functools import lru_cache
import re
import time

from .caption_channel import CaptionReader
from .design import glow_swatch
from .glass_ink import canvas_position
from .glass_text import text_image


@dataclass(frozen=True)
class _Row:
    key: tuple
    text: str
    current: bool
    y: int


# Captions start at the panel's left edge and wrap at its right edge; the inset only clears
# the soft highlight's feathered rim.
CAPTION_INSET_DIP = 8
PLACEHOLDER_KEY = ("placeholder",)
PLACEHOLDER_TEXT = "Captions appear here"
PLACEHOLDER_SIZE = 12  # DIP: smaller than the title, in the muted ink.
_TRANSITION_SECONDS = .18
_FRAME_MS = 24
_HISTORY_PIECES = 39  # Keep up to 40 intra-utterance pieces scrollable.
_MD_LINK_RE = re.compile(r"\[([^\[\]\n]{1,300})\]\([^()\n]{1,600}\)")
_MD_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+", re.M)
_MD_DECOR_RE = re.compile(r"(\*\*|__|~~|`+)")


def clean_caption_text(text: str) -> str:
    """Strip residual Markdown tokens so spoken captions read cleanly."""
    if not text:
        return ""
    cleaned = _MD_LINK_RE.sub(r"\1", text)
    cleaned = _MD_HEADING_RE.sub("", cleaned)
    cleaned = _MD_DECOR_RE.sub("", cleaned)
    return " ".join(cleaned.split())


@lru_cache(maxsize=32)
def _diffused_highlight_rgba(width: int, height: int, pad: int, radius: int, shade_hex: str, mode: str):
    """Soft Gaussian-feathered rounded highlight pill inset cleanly from canvas edges."""
    from PIL import Image, ImageColor, ImageDraw, ImageFilter

    total_w = max(4, width)
    total_h = max(4, height + 2 * pad)
    rgb = ImageColor.getrgb(shade_hex)
    peak_alpha = 196 if mode == "dark" else 178
    mask = Image.new("L", (total_w, total_h), 0)
    inset_x = max(2, pad)
    inset_y = max(2, pad)
    x2 = max(inset_x + 2, total_w - inset_x - 1)
    y2 = max(inset_y + 2, total_h - inset_y - 1)
    ImageDraw.Draw(mask).rounded_rectangle(
        (inset_x, inset_y, x2, y2),
        radius=min(radius, (y2 - inset_y) // 2),
        fill=peak_alpha,
    )
    blur = max(1.2, pad * 0.55)
    mask = mask.filter(ImageFilter.GaussianBlur(radius=blur))
    plate = Image.new("RGBA", (total_w, total_h), (*rgb, 0))
    plate.putalpha(mask)
    return plate


class Captions:
    def __init__(self, tray, parent, viewport, root, allowed, *, playing, heading):
        from tkinter import Canvas

        self.tray, self.theme = tray, tray.root.theme
        self.viewport, self.root, self.allowed = viewport, root, allowed
        self.playing = playing
        px = self.theme.px
        self.base_height_dip = 90
        self.canvas = Canvas(parent, height=px(self.base_height_dip), bd=0, highlightthickness=0,
                             background=self.theme.colors["bg"], takefocus=False)
        # Full panel width, left edge to right edge: never a column beside the portrait.
        self.canvas.pack(fill="x", expand=False, anchor="w", padx=0, after=heading, pady=(px(9), px(4)))
        self.reader = self.current = None
        self.previous = ()
        self.resolving = self.closed = False
        self.art = []
        self.photos = []
        self.rows = ()
        self.motion_job = self.motion_item = self.motion_image = self.motion_photo = None
        self.wheel_delta = 0
        self.top = None
        self.max_top = self.visible_top = 0
        viewport.bind("<Map>", lambda _event: self.refresh(), add="+")
        viewport.bind("<Unmap>", lambda _event: self.stop(), add="+")
        self.canvas.bind("<Destroy>", self.close, add="+")
        self.canvas.bind("<Configure>", self.configure, add="+")
        self.canvas.bind("<MouseWheel>", self.wheel)
        self.canvas.update_glass_ground = self.paint

    def set_target_height(self, target_px: int):
        if self.closed or not self.canvas.winfo_exists():
            return
        wanted = max(self.theme.px(self.base_height_dip), int(target_px))
        if abs(int(float(self.canvas.cget("height"))) - wanted) > 1:
            self.canvas.configure(height=wanted)
            self.paint()

    def set_extra_height(self, extra_px: int):
        self.set_target_height(self.theme.px(self.base_height_dip) + max(0, int(extra_px)))

    def changed(self):
        # Schedule only a wake-up. The closure never holds a caption snapshot.
        if not self.resolving and not self.closed:
            self.resolving = True
            self.tray.root.after_idle(self.refresh)

    def refresh(self):
        self.resolving = False
        if self.closed:
            return
        if not self.viewport.winfo_viewable() or not self.allowed():
            self.stop()
            return
        if self.reader is None:
            if self.root is None:
                return
            try:
                self.reader = CaptionReader(self.root, self.changed)
            except OSError:
                return
        frame = self.reader.read() if self.playing() else None
        if frame is None:
            self.clear()
        elif frame != self.current:
            continuing = (frame.text and self.current and self.current.text and
                          (self.current.pid, self.current.utterance) == (frame.pid, frame.utterance))
            if continuing:
                if self.current.piece != frame.piece:
                    self.previous = (*self.previous[-_HISTORY_PIECES:], self.current)
            else:
                self.previous = ()
            self.current = frame
            self.top = None
            self.paint(animate=bool(frame.text), continuing=bool(continuing))

    def configure(self, event):
        if event.width != getattr(self, "width", 0) or event.height != getattr(self, "height", 0):
            self.width, self.height = event.width, event.height
            self.paint()

    def layout(self, width, row_height):
        theme, canvas = self.theme, self.canvas
        if self.current is None:
            # A quiet, small placeholder: never a voice name and never louder than the title.
            return (_Row(PLACEHOLDER_KEY, PLACEHOLDER_TEXT, False, theme.px(4)),)
        rows = []
        first_active = 0
        for piece in (*self.previous, self.current):
            current = piece is self.current
            if current:
                first_active = len(rows)
            # Keep the wrapping stable as an active piece becomes history.
            cleaned = clean_caption_text(piece.text) or piece.text
            for index, line in enumerate(wrap_lines(cleaned, width, theme.title_font.measure)):
                rows.append(((piece.pid, piece.utterance, piece.piece, index), line, current))
        pad_v = theme.px(6)
        capacity = max(1, (canvas.winfo_height() - pad_v * 2) // row_height)
        self.max_top = max(0, len(rows) - capacity)
        top = min(first_active, self.max_top) if self.top is None else min(self.top, self.max_top)
        self.visible_top = top
        return tuple(_Row(*row, pad_v + index * row_height)
                     for index, row in enumerate(rows[top:top + capacity]))

    def colours(self, row):
        theme = self.theme
        ink = theme.colors["fg" if row.current else "muted"]
        font = theme.title_font if row.current else theme.body_font
        if row.key == PLACEHOLDER_KEY:
            return ink, theme.text_font(PLACEHOLDER_SIZE), None
        fill = None
        if row.current and theme.accent_colors and theme.mode != "contrast":
            fill = caption_ground(theme.colors["card"], glow_swatch(theme.glow_colour))
        return ink, font, fill

    def paint(self, *, animate=False, continuing=False):
        if self.closed:
            return
        self.cancel_motion()
        self.erase()
        theme, canvas = self.theme, self.canvas
        inset = theme.px(CAPTION_INSET_DIP)
        width = canvas.winfo_width() - inset * 2
        if width <= 1:
            return
        canvas.configure(background=theme.colors["bg"])
        row_height = max(font.metrics("linespace") for font in (theme.body_font, theme.title_font)) + theme.px(3)
        old = self.rows if continuing else ()
        self.rows = self.layout(width, row_height)
        motion = animate and not theme.low_resource_preference and self.rows
        if motion and self.start_motion(old, width, row_height, inset):
            return

        glass = theme.glass_text_active()
        canvas_w = canvas.winfo_width()
        pad_feathered = theme.px(4)
        # Render one unified diffused highlight spanning contiguous active rows so multi-line pieces glow seamlessly.
        active_rows = [r for r in self.rows if r.current]
        if active_rows:
            _, _, fill = self.colours(active_rows[0])
            if fill:
                top_y = active_rows[0].y
                span_h = (active_rows[-1].y + row_height) - top_y
                drew_soft = False
                try:
                    from PIL import ImageTk

                    soft = _diffused_highlight_rgba(canvas_w, span_h, pad_feathered, theme.px(7), fill, theme.mode)
                    photo = ImageTk.PhotoImage(soft, master=canvas)
                    self.photos.append(photo)
                    plate = canvas.create_image(0, max(0, top_y - pad_feathered), image=photo, anchor="nw")
                    self.art.append(plate)
                    drew_soft = True
                except Exception:
                    pass
                if not drew_soft:
                    plate = canvas.create_rectangle(theme.px(3), top_y, canvas_w - theme.px(3), top_y + span_h,
                                                    fill=fill, width=0)
                    self.art.append(plate)
        for index, row in enumerate(self.rows):
            ink, font, _fill = self.colours(row)
            if index == 0 and self.visible_top > 0 and not row.current:
                ink = theme.colors.get("dim", ink)
            item = canvas.create_text(inset, row.y, text=row.text, anchor="nw", fill=ink, font=font)
            self.art.append(item)
            if glass:
                try:
                    image = text_image(theme, row.text, font, ink, width, smooth=True, cache=False)
                except (OSError, ValueError, KeyError):
                    pass
                else:
                    marker = canvas.create_image(inset, row.y, anchor="nw")
                    self.art.append(marker)
                    theme.glass_ink.set(canvas, marker, image,
                                        lambda bitmap, marker=marker: canvas_position(canvas, marker, bitmap),
                                        lambda visible, item=item: canvas.itemconfigure(
                                            item, state="hidden" if visible else "normal"))

    def start_motion(self, old, width, row_height, inset):
        from PIL import Image, ImageColor

        canvas, theme = self.canvas, self.theme
        size = canvas.winfo_width(), canvas.winfo_height()
        glass = theme.glass_text_active()
        travel = row_height if old and not theme.low_resource else 0
        try:
            images, fills = {}, {}
            for row in old + self.rows:
                key = row.text, row.current
                if key in images:
                    continue
                ink, font, fill = self.colours(row)
                images[key] = text_image(theme, row.text, font, ink, width,
                                         smooth=glass, cache=False, bare=not glass)
                if fill:
                    fills[key] = ImageColor.getrgb(fill)
        except (OSError, ValueError, KeyError):
            return False

        previous = {row.key: row for row in old}
        following = {row.key: row for row in self.rows}
        pairs = [(previous.get(key), following.get(key)) for key in dict.fromkeys((*previous, *following))]
        self.motion_item = canvas.create_image(0, 0, anchor="nw")
        marker = self.motion_item
        start = time.monotonic()
        layered = self.theme.glass_ink if glass else None
        if layered is not None:
            layered.set(canvas, marker, lambda: self.motion_image,
                        lambda image: canvas_position(canvas, marker, image),
                        lambda visible: canvas.itemconfigure(marker, state="hidden" if visible else "normal"))

        def tick():
            self.motion_job = None
            elapsed = (time.monotonic() - start) / _TRANSITION_SECONDS
            if not self.allowed() or not self.viewport.winfo_viewable():
                self.stop()
                return
            if elapsed >= 1:
                self.paint()
                return
            progress = 1 - (1 - elapsed) ** 2
            frame = Image.new("RGBA", size)
            glyphs = []
            margin = theme.px(2)
            for before, after in pairs:
                row = after or before
                key = row.text, row.current
                if before and after:
                    opacity = 1.
                    y = round(before.y + (after.y - before.y) * progress) if travel else after.y
                elif before:
                    opacity = max(0., 1 - 3 * progress) if travel else 0.
                    y = row.y - round(travel * progress)
                else:
                    opacity = max(0., (progress - .55) / .45) if travel else progress
                    y = row.y + round(travel * (1 - progress))
                if not opacity:
                    continue
                y = max(margin, min(y, size[1] - row_height - margin))
                band_key = (row.text, True)
                if (row.current or (before and before.current)) and (shade := fills.get(band_key)):
                    band_opacity = opacity
                    if before and after and before.current != after.current:
                        band_opacity = progress if after.current else 1 - progress
                    band = Image.new("RGBA", (size[0], row_height), (*shade, round(255 * band_opacity)))
                    frame.alpha_composite(band, (0, y))
                bitmap = images[key]
                if opacity < 1:
                    bitmap = bitmap.copy()
                    bitmap.putalpha(bitmap.getchannel("A").point(lambda alpha: round(alpha * opacity)))
                glyphs.append((bitmap, y))
            for bitmap, y in glyphs:
                frame.alpha_composite(bitmap, (inset, y))
            self.motion_image = frame
            if layered is None or (canvas, marker) not in layered.shown:
                from PIL import ImageTk

                if self.motion_photo is None:
                    self.motion_photo = ImageTk.PhotoImage(frame, master=canvas)
                    canvas.itemconfigure(marker, image=self.motion_photo)
                else:
                    self.motion_photo.paste(frame)
            if layered is not None:
                layered.queue()
            self.motion_job = canvas.after(_FRAME_MS, tick)

        tick()
        return True

    def cancel_motion(self, *, destroyed=False):
        if self.motion_job is not None:
            self.canvas.after_cancel(self.motion_job)
            self.motion_job = None
        if self.motion_item is not None:
            if hasattr(self.theme, "_glass_ink"):
                self.theme.glass_ink.clear(self.canvas, self.motion_item)
            if not destroyed:
                self.canvas.delete(self.motion_item)
            self.motion_item = self.motion_image = self.motion_photo = None

    def wheel(self, event):
        self.wheel_delta += event.delta
        steps = int(self.wheel_delta / 120)
        if steps and self.current:
            self.wheel_delta -= steps * 120
            top = max(0, min(self.max_top, self.visible_top - steps))
            if top != self.visible_top:
                self.top = top
                self.paint()
        return "break"

    def erase(self):
        for item in self.art:
            if hasattr(self.theme, "_glass_ink"):
                self.theme.glass_ink.clear(self.canvas, item)
            self.canvas.delete(item)
        self.art.clear()
        self.photos.clear()

    def clear(self):
        if self.current is not None:
            self.current = None
            self.previous = ()
            self.wheel_delta = 0
            self.top = None
            self.paint()

    def stop(self):
        if self.reader is not None:
            self.reader.close()
            self.reader = None
        self.clear()

    def close(self, _event):
        self.closed = True
        self.cancel_motion(destroyed=True)
        if self.reader is not None:
            self.reader.close()
            self.reader = None
        self.current = None
        self.previous = ()
        self.rows = ()
        self.art.clear()


def caption_ground(card, glow):
    """Use the speaking swatch at quarter strength over the appearance's card."""
    base, accent = (bytes.fromhex(color[1:]) for color in (card, glow))
    return "#" + bytes(round((3 * ground + highlight) / 4) for ground, highlight in zip(base, accent)).hex()


def wrap_lines(text, width, measure):
    remaining = " ".join(text.split())
    while remaining:
        if measure(remaining) <= width:
            yield remaining
            return
        low, high = 1, len(remaining)
        while high - low > 1:
            middle = (low + high) // 2
            if measure(remaining[:middle]) <= width:
                low = middle
            else:
                high = middle
        cut = remaining.rfind(" ", 0, low + 1)
        cut = cut if cut > 0 else low
        yield remaining[:cut]
        remaining = remaining[cut:].lstrip()
