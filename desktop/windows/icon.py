"""Hearwire's character icon, with health badges and a distinct recording state."""
from functools import lru_cache
from io import BytesIO
from math import atan2, cos, hypot, radians, sin, tau
from pathlib import Path
import struct

APP_ICON = Path(__file__).with_name("Hearwire.ico")
SILHOUETTE = Path(__file__).with_name("silhouette.png")
WIRE = {
    16: (((1.5, 9), (4.5, 9), (6.5, 3), (9, 12), (11, 7), (14.5, 7)), 2, (13, 13, 3, 1)),
    20: (((2, 11), (5.5, 11), (8, 3.5), (11.5, 15), (14, 8.5), (18, 8.5)), 2.5, (16, 16, 3.5, 1.25)),
    24: (((2, 13.5), (7, 13.5), (9.5, 4.5), (13.5, 18.5), (17, 10.5), (22, 10.5)), 3, (19, 19, 4, 1.5)),
    32: (((3, 18), (9, 18), (13, 6), (18, 24), (22, 14), (29, 14)), 4, (26, 26, 5, 2)),
}
INK_LIGHT = ("#0D1420", "#B45309", "#C81E4A", "#FFFFFF", "#E11D48")
INK_DARK = ("#F3F4F6", "#FFD48A", "#FF6482", "#0D1420", "#C81E4A")


def rounded_rect(x, y, width, height, radius):
    def covers(px, py):
        if not (x <= px <= x + width and y <= py <= y + height):
            return False
        dx = max(x + radius - px, px - x - width + radius, 0)
        dy = max(y + radius - py, py - y - height + radius, 0)
        return dx * dx + dy * dy <= radius * radius
    return covers


def circle(x, y, radius):
    return lambda px, py: (px - x) ** 2 + (py - y) ** 2 <= radius ** 2


def line(a, b, width):
    x, y = a
    u, v = b
    dx, dy = u - x, v - y
    length = dx * dx + dy * dy
    radius = width / 2
    left, right = min(x, u) - radius, max(x, u) + radius
    top, bottom = min(y, v) - radius, max(y, v) + radius

    def covers(px, py):
        if not (left <= px <= right and top <= py <= bottom):
            return False
        fraction = min(1, max(0, ((px - x) * dx + (py - y) * dy) / length)) if length else 0
        return (px - x - fraction * dx) ** 2 + (py - y - fraction * dy) ** 2 <= radius ** 2
    return covers


def arc(x, y, radius, start, sweep, width):
    start, sweep = radians(start), radians(sweep)
    end = start + sweep
    caps = (circle(x + radius * cos(start), y + radius * sin(start), width / 2),
            circle(x + radius * cos(end), y + radius * sin(end), width / 2))

    def covers(px, py):
        dx, dy = px - x, py - y
        return (abs(hypot(dx, dy) - radius) <= width / 2 and (atan2(dy, dx) - start) % tau <= sweep
                or caps[0](px, py) or caps[1](px, py))
    return covers


def wire(points, width):
    return tuple(line(a, b, width) for a, b in zip(points, points[1:]))


def raster(size, layers, scale=8):
    """Area-average opaque shapes and transparent cutouts into RGBA."""
    top_first = [(bytes.fromhex(color[1:]) if color else None, shapes) for color, shapes in reversed(layers)]
    offsets = [(offset + .5) / scale for offset in range(scale)]
    count = scale * scale
    rgba = bytearray()
    for y in range(size):
        for x in range(size):
            r = g = b = alpha = 0
            for dy in offsets:
                for dx in offsets:
                    for color, shapes in top_first:
                        if any(shape(x + dx, y + dy) for shape in shapes):
                            if color is not None:
                                r += color[0]
                                g += color[1]
                                b += color[2]
                                alpha += 1
                            break
            rgba.extend((round(r / alpha), round(g / alpha), round(b / alpha), round(alpha * 255 / count))
                        if alpha else (0, 0, 0, 0))
    return bytes(rgba)


@lru_cache(maxsize=48)
def tray_rgba(size, health, recording, colors=INK_LIGHT):
    ink, amber, red, minus, stop = colors
    master = size if size in WIRE else min(WIRE, key=lambda n: abs(n - size))
    points, width, badge = WIRE[master]
    ratio = size / master
    if recording:
        rim, center = size / 8, size * 7 / 32
        inner = size / 2 - center
        layers = [(ink, (rounded_rect(rim, rim, size - 2 * rim, size - 2 * rim, size * 3 / 16),)),
                  (stop, (rounded_rect(inner, inner, 2 * center, 2 * center, size / 16),))]
    else:
        # Use the system ink waveform in Windows high contrast mode. Recording
        # keeps its unmistakable Stop square on every taskbar background.
        if colors in (INK_LIGHT, INK_DARK):
            return character_tray(size, health, colors, badge, ratio)
        layers = [(ink, wire(tuple((x * ratio, y * ratio) for x, y in points), width * ratio))]
        if health != "green":
            x, y, radius, gap = (v * ratio for v in badge)
            layers.extend([(None, (circle(x, y, radius + gap),)),
                           (amber if health == "amber" else red, (circle(x, y, radius),))])
            if health == "red":
                stroke = 1 if size == 16 else 1.5 if size <= 24 else 2
                layers.append((minus, (rounded_rect(x - .52 * radius, y - stroke / 2,
                                                     1.04 * radius, stroke, 0),)))
    return raster(size, layers)


def character_tray(size, health, colors, badge, ratio):
    from PIL import Image, ImageDraw

    if health == "green":
        return app_rgba(size)
    # Draw the badge and its ring at a larger scale so the status stays legible at 16 px.
    scale = 4
    art = silhouette_image(size * scale)
    draw = ImageDraw.Draw(art)
    x, y, radius, ring = (round(v * ratio * scale) for v in badge)
    draw.ellipse((x - radius - ring, y - radius - ring, x + radius + ring, y + radius + ring), fill=colors[3])
    draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=colors[1 if health == "amber" else 2])
    if health == "red":
        bar = max(1, round(size * scale / 28))
        draw.line((x - radius // 2, y, x + radius // 2, y), fill=colors[3], width=bar)
    return art.resize((size, size), Image.Resampling.LANCZOS).tobytes()


@lru_cache(maxsize=12)
def panel_wire(size, ink):
    points, width, _ = WIRE[20]
    ratio = size / 20
    return raster(size, [(ink, wire(tuple((x * ratio, y * ratio) for x, y in points), width * ratio))], scale=4)


def dib(size, rgba):
    pixels, mask = bytearray(), bytearray()
    stride = (size + 31) // 32 * 4
    for y in reversed(range(size)):
        transparent = bytearray(stride)
        for x in range(size):
            i = (y * size + x) * 4
            r, g, b, a = rgba[i:i+4]
            pixels.extend((round(b*a/255), round(g*a/255), round(r*a/255), a))
            if not a:
                transparent[x // 8] |= 0x80 >> (x % 8)
        mask.extend(transparent)
    return struct.pack("<IiiHHIIiiII", 40, size, 2 * size, 1, 32, 0, 0, 0, 0, 0, 0) + pixels + mask


@lru_cache(maxsize=1)
def _silhouette():
    from PIL import Image

    with Image.open(SILHOUETTE) as file:
        return file.convert("RGBA")


def silhouette_image(size):
    from PIL import Image

    return _silhouette().resize((size, size), Image.Resampling.LANCZOS)


def app_rgba(size):
    return silhouette_image(size).tobytes()


def silhouette_png(size, *, neutral=False, colour=None, system_colours=None):
    from PIL import Image, ImageOps

    buffer = BytesIO()
    image = silhouette_image(size)
    if neutral or colour or system_colours:
        alpha = image.getchannel("A")
        gray = image.convert("L")
        # The original hair (purple #7756A2) has a greyscale value of 105.
        # Map that tone to the theme, keeping the separate light face and glints.
        if system_colours:
            gray = ImageOps.colorize(gray, *system_colours, blackpoint=105)
        elif colour and not neutral:
            gray = ImageOps.colorize(gray, "#000000", "#FFFFFF", mid=colour, midpoint=105)
        image = gray.convert("RGBA")
        image.putalpha(alpha)
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def app_ico():
    sizes = (16, 20, 24, 32, 48, 64, 256)
    directory, images = [struct.pack("<HHH", 0, 1, len(sizes))], []
    offset = 6 + 16 * len(sizes)
    for size in sizes:
        png = silhouette_png(size)
        directory.append(struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(png), offset))
        images.append(png)
        offset += len(png)
    return b"".join(directory + images)


if __name__ == "__main__":
    APP_ICON.write_bytes(app_ico())
