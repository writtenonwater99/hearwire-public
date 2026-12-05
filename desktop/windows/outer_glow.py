"""Click-through playback light and glass shadow following the tray's contour."""

import ctypes as c
from ctypes import wintypes as w
import math
import os

LIGHT_BLEED_DIP = 24
# The speaking light's peak opacity (Mac Build 37 parity: a softer glow, no hard rim).
GLOW_PEAK = .86
_INSIDE_DIP = 6
_EXSTYLE = 0x00080000 | 0x00000020 | 0x08000000 | 0x00000080  # Layered, transparent, no activate, tool.
_KEEP_OWNER = 0x0010 | 0x0200  # SWP_NOACTIVATE | SWP_NOOWNERZORDER


class _BitmapInfo(c.Structure):
    _fields_ = [("size", w.DWORD), ("width", w.LONG), ("height", w.LONG),
                ("planes", w.WORD), ("bpp", w.WORD), ("compression", w.DWORD),
                ("image_size", w.DWORD), ("xppm", w.LONG), ("yppm", w.LONG),
                ("used", w.DWORD), ("important", w.DWORD)]


class _Blend(c.Structure):
    _fields_ = [("operation", c.c_ubyte), ("flags", c.c_ubyte),
                ("opacity", c.c_ubyte), ("alpha_format", c.c_ubyte)]


class _API:
    def __init__(self):
        user = c.WinDLL("user32", use_last_error=True)
        gdi = c.WinDLL("gdi32", use_last_error=True)
        ptr = c.c_void_p
        def _bind(dll, name, result, *arguments):
            fn = dll[name]
            fn.argtypes, fn.restype = arguments, result
            return fn
        self.root = _bind(user, "GetAncestor", w.HWND, w.HWND, w.UINT)
        self.rect = _bind(user, "GetWindowRect", w.BOOL, w.HWND, c.POINTER(w.RECT))
        self.dpi = _bind(user, "GetDpiForWindow", w.UINT, w.HWND)
        self.visible = _bind(user, "IsWindowVisible", w.BOOL, w.HWND)
        self.iconic = _bind(user, "IsIconic", w.BOOL, w.HWND)
        self.neighbor = _bind(user, "GetWindow", w.HWND, w.HWND, w.UINT)
        self.style = _bind(user, "GetWindowLongW", w.LONG, w.HWND, c.c_int)
        self.create = _bind(user, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR,
                            w.DWORD, c.c_int, c.c_int, c.c_int, c.c_int, w.HWND, w.HMENU, w.HINSTANCE, ptr)
        self.setpos = _bind(user, "SetWindowPos", w.BOOL, w.HWND, w.HWND, c.c_int, c.c_int,
                            c.c_int, c.c_int, w.UINT)
        self.show = _bind(user, "ShowWindow", w.BOOL, w.HWND, c.c_int)
        self.destroy = _bind(user, "DestroyWindow", w.BOOL, w.HWND)
        self.layer = _bind(user, "UpdateLayeredWindow", w.BOOL, w.HWND, w.HDC, c.POINTER(w.POINT),
                           c.POINTER(w.SIZE), w.HDC, c.POINTER(w.POINT), w.DWORD, c.POINTER(_Blend), w.DWORD)
        self.create_dc = _bind(gdi, "CreateCompatibleDC", w.HDC, w.HDC)
        self.create_dib = _bind(gdi, "CreateDIBSection", w.HBITMAP, w.HDC, c.POINTER(_BitmapInfo), w.UINT,
                                c.POINTER(ptr), w.HANDLE, w.DWORD)
        self.select = _bind(gdi, "SelectObject", ptr, w.HDC, ptr)
        self.delete_object = _bind(gdi, "DeleteObject", w.BOOL, ptr)
        self.delete_dc = _bind(gdi, "DeleteDC", w.BOOL, w.HDC)
        dwm = c.WinDLL("dwmapi")
        self.attribute = _bind(dwm, "DwmGetWindowAttribute", c.c_long, w.HWND, w.DWORD, ptr, w.DWORD)

    def corner_radius(self, hwnd, dpi):
        preference = c.c_int()
        if self.attribute(hwnd, 33, c.byref(preference), c.sizeof(preference)) < 0:
            return 0.  # Square trim on systems without a native corner preference.
        return {2: 8., 3: 4.}.get(preference.value, 0.) * dpi / 96


def _pixel_map(np, width, height, pad, radius, inside, corner=0., reach=1.):
    """Project pixel centers on both sides of one clockwise, signed-distance contour.

    `corner` deepens the inner feather by up to that many pixels near each
    corner, fading over `reach` pixels, so speech spills modestly into the panel.
    """
    stride = width + 2 * pad
    rows = height + 2 * pad
    radius = min(radius, width / 2, height / 2)
    band = pad + math.ceil(max(radius, inside + corner))
    # Include the four cutouts *inside* the window's rectangular bounds. Windows
    # composites those against the desktop, and a rectangular hole leaves dark notches.
    top, left = min(band, rows), min(band, stride)
    bottom, right = max(top, rows - band), max(left, stride - band)
    sides = np.concatenate((np.arange(left), np.arange(right, stride)))
    middle = np.arange(top, bottom, dtype=np.intp)[:, None] * stride + sides
    pixels = np.concatenate((np.arange(stride * top), middle.ravel(), np.arange(stride * bottom, stride * rows)))
    y, x = np.divmod(pixels, stride)
    x = x + (.5 - pad)
    y = y + (.5 - pad)
    dx = x - np.clip(x, radius, width - radius)
    dy = y - np.clip(y, radius, height - radius)
    qx = abs(x - width / 2) - (width / 2 - radius)
    qy = abs(y - height / 2) - (height / 2 - radius)
    distance = np.hypot(dx, dy) + np.minimum(np.maximum(qx, qy), 0) - radius
    straight_x, straight_y = width - 2 * radius, height - 2 * radius
    arc = math.pi * radius / 2
    along = np.select(
        ((dy < 0) & (dx == 0), (dx > 0) & (dy < 0), (dx > 0) & (dy == 0),
         (dx > 0) & (dy > 0), (dx == 0) & (dy > 0), (dx < 0) & (dy > 0), (dx < 0) & (dy == 0)),
        (x - radius, straight_x + radius * np.arctan2(dx, -dy),
         straight_x + arc + y - radius, straight_x + arc + straight_y + radius * np.arctan2(dy, dx),
         straight_x + 2 * arc + straight_y + width - radius - x,
         2 * straight_x + 2 * arc + straight_y + radius * np.arctan2(-dx, dy),
         2 * straight_x + 3 * arc + straight_y + height - radius - y),
        default=2 * (straight_x + straight_y) + 3 * arc + radius * np.arctan2(-dy, -dx))
    # For square or small-radius corners the inner feather can reach beyond the
    # corner centers. Those pixels project onto their nearest straight side.
    straight = (dx == 0) & (dy == 0)
    if straight.any():
        top_side = (qy >= qx) & (y < height / 2)
        right_side = (qx > qy) & (x >= width / 2)
        bottom_side = (qy >= qx) & ~top_side
        along[straight] = np.select((top_side, right_side, bottom_side),
            (x - radius, straight_x + arc + y - radius,
             straight_x + 2 * arc + straight_y + width - radius - x),
            default=2 * straight_x + 3 * arc + straight_y + height - radius - y)[straight]
    if corner:
        nearest = np.hypot(np.minimum(x, width - x), np.minimum(y, height - y))
        inside = inside + corner * np.exp(-(nearest / reach) ** 2)
    keep = (distance < pad) & (distance > -inside)
    if corner:
        inside = inside[keep]
    # 16 fractional samples per heat bin give smooth gradients through the bends
    # without doing per-pixel interpolation on each frame.
    phase = (np.rint(along[keep] * 4096 / (2 * (straight_x + straight_y) + 4 * arc))
             .astype(np.intp) % 4096).astype(np.uint16)
    signed = distance[keep]
    depth = np.where(signed >= 0, np.rint(signed / pad * 63),
                     64 + np.rint(-signed / inside * 31)).astype(np.uint8)
    return pixels[keep], phase, depth


def _colors(np, theme, glow="Lime"):
    from .design import perimeter_swatch
    # The inner line is saturated enough to distinguish it against a white desktop.
    # Leave nonzero alpha well beyond the core, then feather all the way to transparent.
    d = np.arange(64)[:, None] / 63
    strength = (np.arange(64)[None, :] / 63) ** .83
    outside = np.interp(d, [0, .08, .22, .43, .69, 1], [.99, .93, .73, .46, .16, 0])
    inside = np.interp(np.arange(32)[:, None] / 31, [0, .12, .3, .58, 1], [.99, 1., .72, .23, 0])
    falloff = np.concatenate((outside, inside))
    alpha = np.rint(255 * GLOW_PEAK * falloff * strength).astype(np.uint32)
    if glow == "Lime":
        red, green, blue = (222, 247, 12) if theme == "light" else (225, 255, 66)
    else:
        # A darker shoulder preserves a visible edge over a white window.
        tone = np.concatenate((np.interp(d, [0, .16, .60, 1], [1., .70, .43, .43]), np.ones((32, 1))))
        red, green, blue = [np.rint(channel * tone).astype(np.uint32)
                            for channel in bytes.fromhex(perimeter_swatch(glow, theme)[1:])]
    return ((alpha << 24) | (((red * alpha + 127) // 255) << 16)
            | (((green * alpha + 127) // 255) << 8) | ((blue * alpha + 127) // 255))


class _LayerBitmap:
    """A top-down, premultiplied 32-bit DIB for a layered window."""

    def __init__(self, api, width, height):
        self.api = api
        self.size = w.SIZE(width, height)
        count = width * height
        self.dc = self.bitmap = self.original = None
        try:
            if count > 8_000_000:
                raise ValueError("Layer exceeds supported bitmap dimensions")
            self.dc = api.create_dc(None)
            if not self.dc:
                raise c.WinError(c.get_last_error())
            info = _BitmapInfo(c.sizeof(_BitmapInfo), self.size.cx, -self.size.cy, 1, 32)
            addr = c.c_void_p()
            self.bitmap = api.create_dib(self.dc, c.byref(info), 0, c.byref(addr), None, 0)
            if not self.bitmap or not addr.value:
                raise c.WinError(c.get_last_error())
            self.original = api.select(self.dc, self.bitmap)
            if not self.original or self.original == c.c_void_p(-1).value:
                self.original = None
                raise c.WinError(c.get_last_error())
            self.addr = addr.value
        except BaseException:
            self.close()
            raise

    def present(self, hwnd, x, y):
        destination, origin = w.POINT(x, y), w.POINT(0, 0)
        blend = _Blend(0, 0, 255, 1)
        if not self.api.layer(hwnd, None, c.byref(destination), c.byref(self.size), self.dc,
                              c.byref(origin), 0, c.byref(blend), 2):
            raise c.WinError(c.get_last_error())

    def close(self):
        if self.original:
            self.api.select(self.dc, self.original)
            self.original = None
        if self.bitmap:
            self.api.delete_object(self.bitmap)
            self.bitmap = None
        if self.dc:
            self.api.delete_dc(self.dc)
            self.dc = None


class _Surface(_LayerBitmap):
    def __init__(self, api, np, rect, pad, radius, inside, corner=0., reach=1.):
        self.np = np
        self.key = (rect.right - rect.left, rect.bottom - rect.top, pad, inside, corner, reach)
        width, height = self.key[:2]
        self.bitmap_pixels = self.theme = None
        super().__init__(api, width + pad * 2, height + pad * 2)
        try:
            self.pixels, self.phase, self.depth = _pixel_map(np, width, height, pad, radius, inside, corner, reach)
            self.substeps = np.arange(16, dtype=np.uint16)
            count = self.size.cx * self.size.cy
            self.bitmap_pixels = np.ctypeslib.as_array((c.c_uint32 * count).from_address(self.addr))
            self.bitmap_pixels.fill(0)
        except BaseException:
            self.close()
            raise

    def render(self, heat, theme, glow="Lime"):
        if self.theme != (theme, glow):
            self.colors = _colors(self.np, theme, glow)
            self.theme = theme, glow
        levels = self.np.asarray(heat, dtype=self.np.uint16)[:, None]
        steps = self.substeps
        interpolated = ((levels * (16 - steps) + self.np.roll(levels, -1, axis=0) * steps + 8) // 16).ravel()
        self.bitmap_pixels[self.pixels] = self.colors[self.depth, interpolated[self.phase]]

    def render_shadow(self, strength):
        distance = self.depth.astype(float) / 63
        # Keep the shadow outside the glass and feather to zero at the edge.
        alpha = self.np.rint(strength * self.np.maximum(0, 1 - distance) ** 2).astype(self.np.uint32)
        self.bitmap_pixels[self.pixels] = alpha << 24

    def close(self):
        self.bitmap_pixels = None
        super().close()


def _above_owner(api, owner, hwnd):
    above = api.neighbor(owner, 3)  # GW_HWNDPREV.
    flags = _KEEP_OWNER | 0x0043  # SHOWWINDOW | NOMOVE | NOSIZE.
    if above == hwnd:
        flags |= 0x0004  # NOZORDER.
        above = None
    elif not above and api.style(owner, -20) & 0x8:
        above = -1  # HWND_TOPMOST
    elif above and api.style(above, -20) & 0x8 and not api.style(owner, -20) & 0x8:
        # A normal popup belongs at the top of the normal band.
        above = -2  # HWND_NOTOPMOST
    if not api.setpos(hwnd, above, 0, 0, 0, 0, flags):
        raise c.WinError(c.get_last_error())


def _among_owner_layers(api, owner, hwnd):
    above = api.neighbor(owner, 3)
    while above and above != hwnd and api.neighbor(above, 4) == owner:  # GW_OWNER
        above = api.neighbor(above, 3)
    return above == hwnd


class LayeredImage:
    """A click-through bitmap beside the keyed panel in z-order."""

    def __init__(self, *, title=None):
        self.title = title
        self.api = self.hwnd = self.owner = self.bitmap = self.last = None

    def paint(self, owner, image, x, y):
        try:
            if self.api is None:
                self.api = _API()
            api = self.api
            if owner != self.owner:
                self.close()
                self.hwnd = api.create(_EXSTYLE, "STATIC", self.title or "Hearwire glass action tint", 0x80000000,
                                       0, 0, 0, 0, owner if self.title else None, None, None, None)
                if not self.hwnd:
                    raise c.WinError(c.get_last_error())
                self.owner = owner
            width, height = image.size
            if self.bitmap is None or (self.bitmap.size.cx, self.bitmap.size.cy) != image.size:
                if self.bitmap is not None:
                    self.bitmap.close()
                self.bitmap = _LayerBitmap(api, width, height)
            previous, old_x, old_y = self.last or (None, None, None)
            moved = (x, y) != (old_x, old_y)
            if image is not previous or moved:
                if image is not previous:
                    from PIL import Image

                    red, green, blue, alpha = image.convert("RGBa").split()
                    data = Image.merge("RGBA", (blue, green, red, alpha)).tobytes()
                    c.memmove(self.bitmap.addr, data, len(data))
                self.bitmap.present(self.hwnd, x, y)
                self.last = image, x, y
            topmost = bool(api.style(owner, -20) & 8)
            change_band = bool(api.style(self.hwnd, -20) & 8) != topmost
            if self.title:
                # Tk can raise the pinned owner while leaving an already-visible ink
                # window below it in the same band. Its pixels then show through the tint.
                if change_band or not api.visible(self.hwnd) or not _among_owner_layers(api, owner, self.hwnd):
                    _above_owner(api, owner, self.hwnd)
            elif change_band or moved or not api.visible(self.hwnd):
                flags = _KEEP_OWNER | 0x0003  # NOMOVE | NOSIZE
                if change_band and not api.setpos(self.hwnd, -1 if topmost else -2, 0, 0, 0, 0, flags):
                    raise c.WinError(c.get_last_error())
                if not api.setpos(self.hwnd, owner, 0, 0, 0, 0, flags | 0x40):
                    raise c.WinError(c.get_last_error())
            return True
        except (OSError, AttributeError, ValueError):
            self.close()
            return False

    def close(self):
        if self.hwnd:
            self.api.destroy(self.hwnd)
        self.owner = self.hwnd = self.last = None
        if self.bitmap is not None:
            self.bitmap.close()
            self.bitmap = None


class OuterGlow:
    """UI-thread-only owned popup. The panel itself keeps its original input and layout."""

    def __init__(self, *, shadow=False):
        self.shadow = shadow
        self.api = self.hwnd = self.owner = self.surface = None
        self.last = None
        self.position = self.spill = None
        self.shown = False

    def paint(self, owner_hwnd, heat, theme_mode, glow="Lime", *, spill=None):
        if os.name != "nt" or not owner_hwnd or theme_mode == "contrast":
            self.hide()
            return False
        try:
            if self.api is None:
                self.api = _API()
            api = self.api
            owner = api.root(owner_hwnd, 2)  # Tk client to actual top-level frame.
            if not owner or not api.visible(owner) or api.iconic(owner):
                self.hide()
                return False
            if owner != self.owner:
                self.close()
                self.owner = owner
                title = "Hearwire glass shadow" if self.shadow else "Hearwire playback glow"
                self.hwnd = api.create(_EXSTYLE, "STATIC", title, 0x80000000,
                                       0, 0, 0, 0, owner, None, None, None)
                if not self.hwnd:
                    raise c.WinError(c.get_last_error())
            rect = w.RECT()
            if not api.rect(owner, c.byref(rect)):
                raise c.WinError(c.get_last_error())
            width, height = rect.right - rect.left, rect.bottom - rect.top
            if min(width, height) <= 0:
                self.hide()
                return False
            dpi = api.dpi(owner) or 96
            pad = max(1, round((10 if self.shadow else LIGHT_BLEED_DIP) * dpi / 96))
            depth, corner, reach = (d * dpi / 96 for d in (spill or (.5 if self.shadow else _INSIDE_DIP, 0., 1.)))
            rebuilt = self.surface is None or self.surface.key != (width, height, pad, depth, corner, reach)
            if rebuilt:
                if self.surface is not None:
                    self.surface.close()
                    self.surface = None
                import numpy
                self.surface = _Surface(api, numpy, rect, pad, api.corner_radius(owner, dpi), depth, corner, reach)
            frame = (tuple(heat), theme_mode, glow)
            location = (rect.left - pad, rect.top - pad)
            if rebuilt or self.last != frame or not self.shown:
                if self.shadow:
                    self.surface.render_shadow(frame[0][0])
                else:
                    self.surface.render(*frame)
                self.surface.present(self.hwnd, *location)
            elif location != self.position:
                if not api.setpos(self.hwnd, None, *location, 0, 0, _KEEP_OWNER | 0x0005):
                    raise c.WinError(c.get_last_error())
            # Place immediately above the owner, leaving menus and unrelated windows
            # which already cover it above the glow too.
            above = api.neighbor(owner, 3)  # GW_HWNDPREV.
            if not self.shown or above != self.hwnd:
                _above_owner(api, owner, self.hwnd)
            self.shown = True
            self.last, self.position, self.spill = frame, location, spill
            return True
        except (OSError, ValueError, ImportError, AttributeError):
            self.close()
            return False

    def sync_position(self):
        if self.shown and self.owner and self.last:
            return self.paint(self.owner, *self.last, spill=self.spill)
        return False

    def hide(self):
        if self.shown and self.hwnd and self.api.neighbor(self.hwnd, 4) == self.owner:
            self.api.show(self.hwnd, 0)
        self.shown = False
        self.last = self.position = None

    def close(self):
        self.hide()
        if self.hwnd and self.api.neighbor(self.hwnd, 4) == self.owner:
            self.api.destroy(self.hwnd)
        self.hwnd = self.owner = None
        if self.surface:
            self.surface.close()
            self.surface = None
