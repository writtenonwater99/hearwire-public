"""Anti-aliased rounded surfaces for the panel: glass pills, segmented tracks, inbox cards.

Tk's canvas polygons and the pixel-stepped ttk images leave jagged, stair-stepped corners. These
surfaces are drawn 4x larger with Pillow and downsampled with a Lanczos filter, the same
supersampling the Mac panel's Core Animation layers get for free.

Edges are flattened onto a known ground colour, because Tk draws photo images without reliable
per-pixel alpha and the acrylic panel keys its glass on one exact colour:

* Flat panels blend every edge pixel over the panel ground: fully smooth.
* Glass panels blend edges over the theme's glass tint instead of the colour key, and leave
  pixels the shape barely touches as the key itself, so corners stay real glass and no key-coloured
  halo appears.

Pure Pillow here (no Tk), so every surface is checked on any host; `photo` makes the Tk image.
"""
from functools import lru_cache

from PIL import Image, ImageDraw

SUPERSAMPLE = 4
# Below this coverage an edge pixel stays the ground (or the glass key): it would only read as dust.
EDGE_FLOOR = .06


def _rgb(colour):
    return tuple(bytes.fromhex(colour[1:7]))


@lru_cache(maxsize=64)
def rounded_rgba(width, height, radius, fill, outline=None, weight=1, scale=SUPERSAMPLE):
    """A width x height RGBA rounded rectangle, supersampled `scale` times then downsampled.

    `outline` draws an inner hairline `weight` pixels wide; `fill` may be None for a ring."""
    width, height = max(1, int(width)), max(1, int(height))
    radius = max(0., min(float(radius), width / 2, height / 2))
    big = Image.new("RGBA", (width * scale, height * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(big)
    box = (0, 0, width * scale - 1, height * scale - 1)
    r = radius * scale
    if outline:
        draw.rounded_rectangle(box, r, fill=_rgb(outline) + (255,))
        inset = max(1, round(weight * scale))
        inner = (inset, inset, width * scale - 1 - inset, height * scale - 1 - inset)
        if fill:
            draw.rounded_rectangle(inner, max(0, r - inset), fill=_rgb(fill) + (255,))
        else:
            draw.rounded_rectangle(inner, max(0, r - inset), fill=(0, 0, 0, 0))
    elif fill:
        draw.rounded_rectangle(box, r, fill=_rgb(fill) + (255,))
    return big.resize((width, height), Image.LANCZOS)


def flatten(image, ground, *, key=None):
    """`image` composited over `ground` as opaque pixels; untouched pixels are transparent.

    With `key` (the glass colour key), pixels under EDGE_FLOOR coverage become the key so the
    acrylic shows through, while partial edges blend over `ground` (the glass tint)."""
    base = Image.new("RGBA", image.size, _rgb(ground) + (255,))
    merged = Image.alpha_composite(base, image)
    alpha = image.getchannel("A")
    floor = round(255 * EDGE_FLOOR)
    if key is not None:
        keyed = Image.new("RGBA", image.size, _rgb(key) + (255,))
        mask = alpha.point(lambda a: 255 if a >= floor else 0)
        return Image.composite(merged, keyed, mask)
    mask = alpha.point(lambda a: 255 if a >= floor else 0)
    clear = Image.new("RGBA", image.size, (0, 0, 0, 0))
    return Image.composite(merged, clear, mask)


@lru_cache(maxsize=64)
def surface(width, height, radius, fill, ground, *, outline=None, weight=1, key=None):
    """The finished, flattened RGBA surface (cached by every input)."""
    return flatten(rounded_rgba(width, height, radius, fill, outline, weight), ground, key=key)


def grounds(palette):
    """(ground, key) for a palette: the glass tint and the colour key on glass, else the panel ground."""
    from .backdrop import KEYS

    bg = palette.get("bg", "#000000")
    if bg in KEYS.values():
        return palette.get("surface") or bg, bg
    return bg, None


def photo(master, image):
    """A Tk PhotoImage of a Pillow image (PNG round trip keeps exact pixels on every Tk)."""
    from io import BytesIO
    from tkinter import PhotoImage

    encoded = BytesIO()
    image.save(encoded, format="PNG")
    return PhotoImage(master=master, data=encoded.getvalue(), format="png")


def canvas_surface(canvas, x1, y1, x2, y2, radius, fill, palette, *, outline=None, weight=1, tags=()):
    """Draw an anti-aliased rounded surface on a canvas; the canvas keeps the image alive.

    The item carries a `fill:<colour>` tag so tests and accessibility tooling can read its tone."""
    width, height = max(1, round(x2 - x1)), max(1, round(y2 - y1))
    ground, key = grounds(palette)
    image = surface(width, height, round(radius, 2), fill, ground, outline=outline, weight=weight, key=key)
    cache = canvas.__dict__.setdefault("_surface_photos", {})
    live = canvas.__dict__.setdefault("_surface_live", {})
    signature = (width, height, round(radius, 2), fill, ground, outline, weight, key)
    tk_image = cache.get(signature)
    if tk_image is None:
        if len(cache) > 48:
            cache.clear()  # lookup cache only: images already drawn stay referenced in `live`
        tk_image = cache[signature] = photo(canvas, image)
    tags = tuple(tags) + (f"fill:{fill.upper()}",) + ((f"line:{outline.upper()}",) if outline else ())
    item = canvas.create_image(round(x1), round(y1), image=tk_image, anchor="nw", tags=tags)
    live[item] = tk_image
    if len(live) > 512:
        for stale in [i for i in live if i != item and not _item_exists(canvas, i)]:
            del live[stale]
    return item


def _item_exists(canvas, item):
    try:
        return bool(canvas.find_withtag(item))
    except Exception:
        return True
