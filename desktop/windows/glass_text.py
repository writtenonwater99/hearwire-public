"""Greyscale text with an alpha shadow on glass."""
import ctypes as c
from ctypes import wintypes as w
from functools import cache, lru_cache
from io import BytesIO

from .outer_glow import _API, _LayerBitmap
from .glass_ink import alive, anchored, canvas_position, centered, watch_control_art
from .tray import _bind


def outline_image(image, edge, radius):
    """Dilate the coverage mask without introducing subpixel colour."""
    from PIL import Image, ImageChops, ImageFilter

    matte = Image.new("L", (image.width + 2 * radius, image.height + 2 * radius))
    matte.paste(image.getchannel("A"), (radius, radius))
    under = Image.new("RGBA", matte.size, edge)
    coverage = matte.filter(ImageFilter.MaxFilter(2 * radius + 1))
    # Square dilation bridges the counters of small letters. Weight diagonals
    # less than horizontal and vertical neighbours to keep their corners open.
    cross = matte
    for dx, dy in ((0, radius), (0, -radius), (radius, 0), (-radius, 0)):
        cross = ImageChops.lighter(cross, ImageChops.offset(matte, dx, dy))
    softened = Image.blend(cross, coverage, .42).filter(ImageFilter.GaussianBlur(.25 * radius))
    # Ignore the faint tail. Any non-key Tk pixel is opaque in the final DWM
    # composition, so a very low alpha tail would become a hard fringe.
    under.putalpha(softened.point(lambda value: round(value * .78) if value >= 108 else 0))
    under.alpha_composite(image, (radius, radius))
    return under


@cache
def _native():
    gdi, user = c.windll.gdi32, c.windll.user32
    return (_API(), _bind(gdi, "CreateFontW", w.HFONT, *([c.c_int] * 5 + [w.DWORD] * 8), w.LPCWSTR),
            _bind(user, "DrawTextW", c.c_int, w.HDC, w.LPCWSTR, c.c_int, c.POINTER(w.RECT), w.UINT),
            _bind(gdi, "SetTextColor", w.DWORD, w.HDC, w.DWORD),
            _bind(gdi, "SetBkMode", c.c_int, w.HDC, c.c_int))


@lru_cache(maxsize=384)
def raster(text, face, size, bold, italic, wrap, justify, ink, edge, radius, smooth=False):
    from PIL import Image

    api, font, draw, text_color, background_mode = _native()
    dc = api.create_dc(None)
    handle = None
    old_font = None
    bitmap = None
    try:
        if not dc:
            raise OSError("Cannot create the glass text drawing context")
        # ANTIALIASED_QUALITY, local to this font handle. Never changes the system preference.
        handle = font(-size, 0, 0, 0, 700 if bold else 400, italic, 0, 0, 1, 0, 0, 4, 0, face)
        if not handle:
            raise OSError("Cannot create the glass text font")
        old_font = api.select(dc, handle)
        flags = 0x800 | (0x10 if wrap else 0) | {"center": 1, "right": 2}.get(justify, 0)
        bounds = w.RECT(0, 0, wrap, 0)
        if not draw(dc, text, -1, c.byref(bounds), flags | 0x400):
            raise OSError("Cannot measure the glass text")
        width = max(1, bounds.right - bounds.left) + 2
        height = max(1, bounds.bottom - bounds.top)
        bitmap = _LayerBitmap(api, width, height)
        c.memset(bitmap.addr, 0, width * height * 4)
        previous = api.select(bitmap.dc, handle)
        try:
            text_color(bitmap.dc, 0xFFFFFF)
            background_mode(bitmap.dc, 1)
            draw(bitmap.dc, text, -1, c.byref(w.RECT(1, 0, width - 1, height)), flags)
            # Even if a font driver returns RGB antialiasing, use coverage alone.
            mask = Image.frombytes("RGB", (width, height), c.string_at(bitmap.addr, width * height * 4),
                                   "raw", "BGRX").convert("L")
            image = Image.new("RGBA", mask.size, ink)
            image.putalpha(mask)
            if not radius:
                return image
            return shadow_image(image, edge, radius) if smooth else outline_image(image, edge, radius)
        finally:
            api.select(bitmap.dc, previous)
    finally:
        if bitmap:
            bitmap.close()
        if old_font:
            api.select(dc, old_font)
        if handle:
            api.delete_object(handle)
        if dc:
            api.delete_dc(dc)


def png(image):
    encoded = BytesIO()
    image.save(encoded, format="PNG")
    return encoded.getvalue()


def text_image(theme, text, font_spec, ink, wrap=0, justify="left", *, smooth=False, cache=True, bare=False):
    settings = theme.root.tk.splitlist(theme.root.tk.call("font", "actual", font_spec))
    actual = dict(zip(settings[::2], settings[1::2]))
    size = int(actual["-size"])
    if size > 0:
        size = round(theme.root.winfo_fpixels(f"{size}p"))
    edge = ("#080808" if theme.mode == "dark" else "#FFFFFF") if smooth else edge_ink(theme.mode)
    draw = raster if cache else raster.__wrapped__
    return draw(text, actual["-family"], abs(size), actual["-weight"] == "bold",
                actual["-slant"] == "italic", wrap, justify, ink, edge, 0 if bare else max(1, theme.px(1)), smooth)


SHADOW_ALPHA = .2  # A faint lift on clear glass, never a muddy dark outline around labels.


def shadow_image(image, edge, radius):
    from PIL import Image, ImageFilter

    pad = radius
    mask = Image.new("L", (image.width + pad * 2, image.height + pad * 2))
    mask.paste(image.getchannel("A"), (pad, pad))
    shadow = Image.new("RGBA", mask.size, edge)
    mask = mask.filter(ImageFilter.MaxFilter(2 * radius + 1)).filter(ImageFilter.GaussianBlur(.52 * radius))
    shadow.putalpha(mask.point(lambda alpha: round(alpha * SHADOW_ALPHA)))
    shadow.alpha_composite(image, (pad, pad))
    return shadow


def edge_ink(mode):
    return "#575757" if mode == "dark" else "#DDDDDD"


def watch_caption(theme, widget):
    """Layer the caption of controls whose native ink sits directly on glass."""
    if getattr(widget, "update_glass_ground", None):
        return
    style = str(widget.cget("style"))
    left = {"Dialog.TCheckbutton": 0, "Dialog.TRadiobutton": 26, "SpeakerOutput.TButton": 4}.get(style)
    if left is None and style not in ("SectionToggle.TButton", "Dialog.TButton", "Bar.Dialog.TButton", "Quiet.TButton"):
        return
    if not widget.cget("text"):
        return
    from tkinter import TclError
    from PIL import Image

    original = widget.configure
    native_image, compound = widget.cget("image"), str(widget.cget("compound"))
    images = tuple(map(str, widget.tk.splitlist(native_image)))
    art = {}
    sources = (("", images[0]), *zip(images[1::2], images[2::2])) if images else ()
    for state, name in sources:
        # Leading colour chips and trailing disclosure glyphs share this label.
        try:
            data = widget.tk.call(name, "data", "-format", "png")
            art[state] = Image.open(BytesIO(data)).convert("RGBA")
        except (OSError, TclError, TypeError):
            return
    cached = {}

    def resolve():
        disabled = widget.instate(["disabled"])
        ink = theme.style.lookup(style, "foreground", ("disabled",) if disabled else ())
        spec = theme.style.lookup(style, "font")
        text = widget.cget("text")
        key = disabled, text, ink, spec, theme.mode, theme.dpi
        if key not in cached:
            try:
                words = text_image(theme, text, spec, ink, smooth=True)
            except (OSError, ValueError, KeyError):
                return None
            chip = art.get("disabled" if disabled else "") or art.get("")
            if chip is not None:
                first, second = (words, chip) if compound == "right" else (chip, words)
                height = max(first.height, second.height)
                gap = theme.px(2)
                combined = Image.new("RGBA", (first.width + gap + second.width, height))
                combined.alpha_composite(first, (0, (height - first.height) // 2))
                combined.alpha_composite(second, (first.width + gap, (height - second.height) // 2))
                words = combined
            if len(cached) >= 4:
                cached.clear()
            cached[key] = words
        return cached[key]

    def position(image):
        x, y = centered(widget, image)
        return (x if left is None else widget.winfo_rootx() + round(left * theme.dpi / 96), y)

    refresh = watch_control_art(theme, widget, resolve, lambda: original(image=native_image, compound=compound),
                                position=position)

    def configure(*args, **options):
        if not alive(widget):
            return None  # Torn down mid-rebuild: nothing left to paint.
        result = original(*args, **options)
        if "text" in options:
            refresh()
        return result

    widget.configure = configure


def watch_label(theme, widget):
    """Keep the widget's native text and accessibility data, changing only its paint."""
    from tkinter import PhotoImage

    if hasattr(widget, "refresh_glass_label"):
        return
    classic = widget.winfo_class() == "Label"
    original = widget.configure
    cached = photo = blank = None
    layout = None

    def option(name):
        if name in widget.keys():
            result = widget.cget(name)
            if result:
                return result
        if not classic:
            return theme.style.lookup(widget.cget("style") or "TLabel", name)
        return ""

    def refresh():
        nonlocal cached, photo, blank, layout
        if not alive(widget):
            return
        current = widget.cget("image")
        active = photo is not None and tuple(map(str, widget.tk.splitlist(current))) in ((str(photo),), (str(blank),))
        if current and not active:
            return  # A real icon, portrait or other image belongs to the caller.
        text = widget.cget("text")
        on_glass = theme.glass_text_active() and str(option("background")).lower() == theme.colors["bg"].lower()
        if not text or not on_glass:
            if active:
                original(image="", **layout)
                if hasattr(theme, "_glass_ink"):
                    theme.glass_ink.clear(widget, None)
            cached = photo = blank = layout = None
            return
        spec = option("font")
        ink = option("foreground")
        wrap = int(option("wraplength") or 0)
        justify = str(option("justify") or "left")
        key = text, spec, ink, wrap, justify, theme.mode, theme.dpi
        if key == cached and active:
            return
        # Muted labels sit flat on the glass: no dark halo around quiet text.
        bare = str(ink).lower() == str(theme.colors.get("muted", "")).lower()
        try:
            result = text_image(theme, text, spec, ink, wrap, justify, smooth=True, bare=bare)
        except (OSError, ValueError, KeyError):
            return
        old_photo, old_blank = photo, blank
        photo = PhotoImage(master=widget, data=png(result), format="png")
        blank = PhotoImage(master=widget, width=result.width, height=result.height)
        if layout is None:
            layout = {"compound": widget.cget("compound")}
            if classic:
                layout.update(width=widget.cget("width"), height=widget.cget("height"))
        shape = dict(width=0, height=0) if classic else {}
        original(image=photo, compound="none" if classic else "image", **shape)
        for old_img in (old_photo, old_blank):
            if old_img is not None and getattr(old_img, "name", None):
                try:
                    old_img.tk.call("image", "delete", old_img.name)
                except Exception:
                    pass
                old_img.name = None
        cached = key
        theme.glass_ink.set(widget, None, result, position, show)

    def _release_label(_event=None):
        nonlocal photo, blank
        for img in (photo, blank):
            if img is not None and getattr(img, "name", None):
                try:
                    img.tk.call("image", "delete", img.name)
                except Exception:
                    pass
                img.name = None
        photo = blank = None

    widget.bind("<Destroy>", _release_label, add="+")

    def position(image):
        anchor = str(widget.cget("anchor") or "center")
        x = anchored(anchor, widget.winfo_width(), image.width, "w", "e")
        y = anchored(anchor, widget.winfo_height(), image.height, "n", "s")
        return widget.winfo_rootx() + x, widget.winfo_rooty() + y

    def show(overlay):
        if photo is not None and alive(widget):
            original(image=blank if overlay else photo)

    def configure(*args, **options):
        # A queued flush or hover can reach a label after a rebuild destroyed it (TclError).
        if not alive(widget):
            return None
        result = original(*args, **options)
        if options.keys() & {"text", "foreground", "background", "font", "style", "wraplength"}:
            refresh()
        return result

    widget.refresh_glass_label = refresh
    widget.configure = configure
    refresh()


def watch_canvas_text(theme, canvas, items):
    raised = {}

    def refresh():
        from tkinter import PhotoImage

        if not alive(canvas):
            return
        for item in items:
            image = raised.get(item)
            if not theme.glass_text_active():
                if image:
                    canvas.delete(image[0])
                    canvas.itemconfigure(item, state="normal")
                    del raised[item]
                    theme.glass_ink.clear(canvas, item)
                continue
            if not image:
                try:
                    result = text_image(theme, canvas.itemcget(item, "text"), canvas.itemcget(item, "font"),
                                        canvas.itemcget(item, "fill"), int(float(canvas.itemcget(item, "width"))),
                                        smooth=True)
                except (OSError, ValueError, KeyError):
                    continue
                photo = PhotoImage(master=canvas, data=png(result), format="png")
                overlay = canvas.create_image(*canvas.coords(item), anchor=canvas.itemcget(item, "anchor"),
                                              image=photo)
                canvas.itemconfigure(item, state="hidden")
                raised[item] = overlay, photo
                theme.glass_ink.set(
                    canvas, item, result, lambda image, item=item: canvas_position(canvas, item, image),
                    lambda visible, overlay=overlay: alive(canvas) and canvas.itemconfigure(
                        overlay, state="hidden" if visible else "normal"),
                )
            else:
                canvas.coords(image[0], *canvas.coords(item))
                theme.glass_ink.queue()

    return refresh
