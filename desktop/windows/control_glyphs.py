"""Scalable toolbar glyphs on a common 24-unit grid."""
from functools import lru_cache
from io import BytesIO
from math import cos, radians, sin

CONTROL_GLYPHS = frozenset({
    "Settings", "Health", "Threads", "Needs attention",
    "Refresh", "New thread", "Questions", "Replay", "Dictate", "Send",
    "Pin panel", "Unpin panel", "Compact view", "Expand view",
    "Speaker", "Muted", "Skip",
    "Talk mic", "Talk well",
    "Close", "Back", "Chevron up", "Chevron down", "Chevron right", "Field chevron",
    "More", "Stop", "Photo", "Copy", "Agents", "Search", "Older",
    "Snoozed", "Approvals", "Check", "Swap", "Plus", "Minus",
    "Edit", "Archive", "Settle", "All devices",
})
_SCALE = 8


def _pixels(points):
    return [(round(x * _SCALE), round(y * _SCALE)) for x, y in points]


def _stroke(draw, points, width=1.8, *, closed=False):
    points = _pixels(points)
    weight = round(width * _SCALE)
    draw.line(points + points[:1] if closed else points, fill=255, width=weight, joint="curve")
    for x, y in (points[:1] if closed else (points[0], points[-1])):
        r = (weight - 1) / 2
        draw.ellipse((x-r, y-r, x+r, y+r), fill=255)


def _arc(cx, cy, rx, ry, start, end):
    result = []
    for i in range(25):
        angle = radians(start + (end - start) * i / 24)
        result.append((cx + rx * cos(angle), cy + ry * sin(angle)))
    return result


@lru_cache(maxsize=len(CONTROL_GLYPHS))
def _mask(label):
    from PIL import Image, ImageDraw

    mask = Image.new("L", (24 * _SCALE, 24 * _SCALE))
    draw = ImageDraw.Draw(mask)
    if label == "Settings":
        rim = []
        for tooth in range(8):
            for offset, radius in ((-22.5, 8), (-13, 8), (-9, 10), (-6, 10.3),
                                   (6, 10.3), (9, 10), (13, 8)):
                angle = radians(tooth * 45 + offset)
                rim.append((12 + radius * cos(angle), 12 + radius * sin(angle)))
        _stroke(draw, rim, closed=True)
        draw.ellipse(_pixels([(8.45, 8.45), (15.55, 15.55)]), outline=255, width=round(1.8 * _SCALE))
    elif label == "Health":
        left = [(12, 5.8), (10.8, 4.6), (9.3, 3.7), (7.5, 3.4), (5.8, 3.7), (4.4, 4.5),
                (3.2, 5.9), (2.6, 7.4), (2.4, 9.1), (2.7, 10.7), (3.5, 12.4), (4.9, 14.3),
                (7.1, 16.8), (9.6, 19.1), (12, 21.1)]
        _stroke(draw, left + [(24-x, y) for x, y in left[-2:0:-1]], closed=True)
        _stroke(draw, [(5.2, 11.9), (8.5, 11.9), (10.4, 8.5), (12.7, 14.8),
                       (14.8, 10.9), (18.7, 10.9)], 1.55)
    elif label == "Threads":
        # Rounded conversation bubble with a crisp lower-left tail and two message lines.
        bubble = (
            _arc(6.4, 7.0, 3.0, 3.0, 180, 270)
            + _arc(17.6, 7.0, 3.0, 3.0, 270, 360)
            + _arc(17.6, 14.2, 3.0, 3.0, 0, 90)
            + [(10.2, 17.2), (5.2, 20.6), (6.4, 17.2)]
            + _arc(6.4, 14.2, 3.0, 3.0, 90, 180)
        )
        _stroke(draw, bubble, 1.8, closed=True)
        _stroke(draw, [(7.5, 9.0), (16.5, 9.0)], 1.65)
        _stroke(draw, [(7.5, 12.6), (13.6, 12.6)], 1.65)
    elif label == "Needs attention":
        # Balanced notification bell matching Health and Settings stroke weight.
        _stroke(draw, [(12, 2.7), (12, 4.5)], 1.8)
        bell = (
            [(4.0, 17.0), (5.5, 14.6), (5.8, 10.5)]
            + _arc(12, 10.5, 6.2, 6.0, 180, 360)
            + [(18.5, 14.6), (20.0, 17.0)]
        )
        _stroke(draw, bell, 1.8, closed=True)
        _stroke(draw, _arc(12, 17.4, 2.6, 2.9, 15, 165), 1.8)
    elif label == "Refresh":
        # Open clockwise circular arrow with a crisp upper-right chevron.
        _stroke(draw, _arc(12, 12, 7.3, 7.3, 38, 324), 1.85)
        _stroke(draw, [(18.4, 3.8), (18.4, 8.2), (14.0, 8.2)], 1.85)
    elif label == "New thread":
        # Clean plus mark with balanced optical weight.
        _stroke(draw, [(12, 4.4), (12, 19.6)], 2.0)
        _stroke(draw, [(4.4, 12), (19.6, 12)], 2.0)
    elif label == "Questions":
        # Legible standalone question mark at toolbar and button sizes.
        hook = _arc(12, 7.8, 4.3, 4.0, 185, 392) + [(13.8, 11.4), (12.0, 12.7), (12.0, 14.9)]
        _stroke(draw, hook, 1.95)
        r = 1.35 * _SCALE
        cx, cy = 12 * _SCALE, 19.3 * _SCALE
        draw.ellipse((round(cx - r), round(cy - r), round(cx + r), round(cy + r)), fill=255)
    elif label == "Replay":
        # Counter-clockwise replay arrow distinct from clockwise Refresh.
        _stroke(draw, _arc(12, 12, 7.3, 7.3, 142, -144), 1.85)
        _stroke(draw, [(5.6, 3.8), (5.6, 8.2), (10.0, 8.2)], 1.85)
    elif label == "Dictate":
        # Slim outlined microphone for the thread composer.
        capsule = (
            _arc(12, 6.2, 3.1, 3.1, 180, 360)
            + _arc(12, 10.6, 3.1, 3.1, 0, 180)
        )
        _stroke(draw, capsule, 1.8, closed=True)
        _stroke(draw, [(18.2, 10.5)] + _arc(12, 11.2, 6.2, 5.8, 0, 180) + [(5.8, 10.5)], 1.8)
        _stroke(draw, [(12, 17.2), (12, 20.6)], 1.8)
        _stroke(draw, [(8.6, 20.8), (15.4, 20.8)], 1.8)
    elif label == "Send":
        # Crisp rightward paper-plane send arrow.
        _stroke(draw, [(3.4, 4.4), (20.8, 12.0), (3.4, 19.6), (6.8, 12.0)], 1.8, closed=True)
        _stroke(draw, [(6.8, 12.0), (14.2, 12.0)], 1.6)
    elif label in ("Pin panel", "Unpin panel"):
        # A pin tilted toward its needle. A filled head marks the pinned state.
        angle = radians(35)

        def tilt(x, y):
            x, y = x - 12, y - 12
            return 12 + x*cos(angle) - y*sin(angle), 12 + x*sin(angle) + y*cos(angle)

        head = [tilt(x, y) for x, y in [(7.8, 3.4), (16.2, 3.4), (16.2, 5), (15, 6.2),
                                        (15, 11), (17.2, 13.5), (17.2, 15), (6.8, 15),
                                        (6.8, 13.5), (9, 11), (9, 6.2), (7.8, 5)]]
        if label == "Unpin panel":
            draw.polygon(_pixels(head), fill=255)
        _stroke(draw, head, 1.85, closed=True)
        _stroke(draw, [tilt(12, 15), tilt(12, 22.3)], 1.85)
    elif label in ("Compact view", "Expand view"):
        # Use the same two corners for both sizes. Their arrows show the change.
        if label == "Compact view":
            _stroke(draw, [(3.7, 3.7), (9.5, 9.5)])
            _stroke(draw, [(9.5, 3.8), (9.5, 9.5), (3.8, 9.5)])
            _stroke(draw, [(20.3, 20.3), (14.5, 14.5)])
            _stroke(draw, [(20.2, 14.5), (14.5, 14.5), (14.5, 20.2)])
        else:
            _stroke(draw, [(9.5, 9.5), (3.7, 3.7)])
            _stroke(draw, [(3.7, 9.4), (3.7, 3.7), (9.4, 3.7)])
            _stroke(draw, [(14.5, 14.5), (20.3, 20.3)])
            _stroke(draw, [(14.6, 20.3), (20.3, 20.3), (20.3, 14.6)])
    elif label in ("Speaker", "Muted"):
        speaker = [(2.3, 8.7), (6.1, 8.7), (11.5, 4.3), (11.5, 19.7), (6.1, 15.3), (2.3, 15.3)]
        _stroke(draw, speaker, 1.9, closed=True)
        if label == "Muted":
            _stroke(draw, [(16, 9.3), (21.4, 14.7)], 1.9)
            _stroke(draw, [(21.4, 9.3), (16, 14.7)], 1.9)
        else:
            _stroke(draw, _arc(11.8, 12, 4.5, 5.3, -53, 53))
            _stroke(draw, _arc(12.2, 12, 8.5, 9.1, -52, 52))
    elif label == "Skip":
        tip = [(4.1, 4.5), (4.9, 4.1), (15.3, 11.2), (15.8, 12), (15.3, 12.8),
               (4.9, 19.9), (4.1, 19.5)]
        draw.polygon(_pixels(tip), fill=255)
        _stroke(draw, [(19.1, 5.2), (19.1, 18.8)], 2.55)
    elif label == "Talk mic":
        draw.rounded_rectangle(_pixels([(7.9, 1.5), (16.1, 14.6)]), radius=round(4.1 * _SCALE), fill=255)
        for y in (5.3, 8):
            draw.rounded_rectangle(_pixels([(9.9, y), (14.1, y + 1)]), radius=_SCALE // 2, fill=0)
        _stroke(draw, [(18.8, 9.5)] + _arc(12, 11, 6.8, 6.6, 0, 180) + [(5.2, 9.5)], 1.85)
        _stroke(draw, [(12, 18), (12, 21.7)], 1.85)
        _stroke(draw, [(8.7, 22), (15.3, 22)], 1.85)
    elif label == "Talk well":
        draw.ellipse((0, 0, mask.width - 1, mask.height - 1), fill=255)
    elif label == "Close":
        _stroke(draw, [(6.2, 6.2), (17.8, 17.8)], 2.0)
        _stroke(draw, [(17.8, 6.2), (6.2, 17.8)], 2.0)
    elif label == "Back":
        _stroke(draw, [(15.0, 5.0), (8.0, 12.0), (15.0, 19.0)], 2.05)
    elif label == "Chevron up":
        _stroke(draw, [(5.5, 15.0), (12.0, 8.5), (18.5, 15.0)], 2.05)
    elif label in ("Chevron down", "Field chevron"):
        _stroke(draw, [(5.5, 9.0), (12.0, 15.5), (18.5, 9.0)], 2.05)
    elif label == "Chevron right":
        _stroke(draw, [(9.0, 5.5), (15.5, 12.0), (9.0, 18.5)], 2.05)
    elif label == "More":
        r = 1.65 * _SCALE
        cy = 12.0 * _SCALE
        for cx_u in (5.2, 12.0, 18.8):
            cx = cx_u * _SCALE
            draw.ellipse((round(cx - r), round(cy - r), round(cx + r), round(cy + r)), fill=255)
    elif label == "Stop":
        draw.rounded_rectangle(_pixels([(5.8, 5.8), (18.2, 18.2)]), radius=round(2.4 * _SCALE), fill=255)
    elif label == "Photo":
        box = (
            _arc(6.0, 7.6, 2.4, 2.4, 180, 270)
            + _arc(18.0, 7.6, 2.4, 2.4, 270, 360)
            + _arc(18.0, 17.0, 2.4, 2.4, 0, 90)
            + _arc(6.0, 17.0, 2.4, 2.4, 90, 180)
        )
        _stroke(draw, box, 1.8, closed=True)
        sr = 1.55 * _SCALE
        scx, scy = 8.6 * _SCALE, 10.0 * _SCALE
        draw.ellipse((round(scx - sr), round(scy - sr), round(scx + sr), round(scy + sr)), fill=255)
        _stroke(draw, [(4.6, 17.6), (10.2, 12.6), (13.8, 15.8), (16.6, 13.2), (19.6, 17.4)], 1.7)
    elif label == "Copy":
        front = (
            _arc(6.6, 9.8, 2.0, 2.0, 180, 270)
            + _arc(14.4, 9.8, 2.0, 2.0, 270, 360)
            + _arc(14.4, 18.4, 2.0, 2.0, 0, 90)
            + _arc(6.6, 18.4, 2.0, 2.0, 90, 180)
        )
        _stroke(draw, front, 1.75, closed=True)
        back = [(9.2, 7.6), (9.2, 5.8)] + _arc(11.2, 5.8, 2.0, 2.0, 180, 270) + _arc(17.4, 5.8, 2.0, 2.0, 270, 360) + _arc(17.4, 14.4, 2.0, 2.0, 0, 90) + [(16.4, 16.4)]
        _stroke(draw, back, 1.75)
    elif label == "Agents":
        _stroke(draw, [(12.0, 3.8), (20.2, 8.1), (12.0, 12.4), (3.8, 8.1)], 1.75, closed=True)
        _stroke(draw, [(3.8, 12.4), (12.0, 16.6), (20.2, 12.4)], 1.75)
        _stroke(draw, [(3.8, 16.4), (12.0, 20.6), (20.2, 16.4)], 1.75)
    elif label == "Search":
        draw.ellipse(_pixels([(4.4, 4.4), (16.8, 16.8)]), outline=255, width=round(1.9 * _SCALE))
        _stroke(draw, [(15.3, 15.3), (20.2, 20.2)], 2.0)
    elif label == "Older":
        draw.ellipse(_pixels([(3.4, 3.4), (20.6, 20.6)]), outline=255, width=round(1.75 * _SCALE))
        _stroke(draw, [(12.0, 7.6), (12.0, 15.8)], 1.85)
        _stroke(draw, [(8.6, 12.6), (12.0, 16.0), (15.4, 12.6)], 1.85)
    elif label == "Snoozed":
        draw.ellipse(_pixels([(3.4, 3.4), (20.6, 20.6)]), outline=255, width=round(1.8 * _SCALE))
        _stroke(draw, [(12.0, 7.2), (12.0, 12.2), (15.6, 14.4)], 1.85)
    elif label == "Approvals":
        shield = [(12.0, 2.8), (19.4, 5.8), (19.0, 12.2), (15.8, 17.6),
                  (12.0, 21.0), (8.2, 17.6), (5.0, 12.2), (4.6, 5.8)]
        _stroke(draw, shield, 1.8, closed=True)
        _stroke(draw, [(8.6, 12.0), (11.0, 14.5), (15.8, 9.4)], 1.85)
    elif label == "Check":
        _stroke(draw, [(4.8, 12.6), (9.6, 17.4), (19.4, 7.2)], 2.1)
    elif label == "Swap":
        _stroke(draw, [(5.0, 8.6), (18.8, 8.6)], 1.85)
        _stroke(draw, [(15.2, 5.2), (18.8, 8.6), (15.2, 12.0)], 1.85)
        _stroke(draw, [(19.0, 15.4), (5.2, 15.4)], 1.85)
        _stroke(draw, [(8.8, 12.0), (5.2, 15.4), (8.8, 18.8)], 1.85)
    elif label == "Plus":
        _stroke(draw, [(12.0, 5.2), (12.0, 18.8)], 2.0)
        _stroke(draw, [(5.2, 12.0), (18.8, 12.0)], 2.0)
    elif label == "Minus":
        _stroke(draw, [(5.2, 12.0), (18.8, 12.0)], 2.0)
    elif label == "Edit":
        _stroke(draw, [(15.6, 4.4), (19.6, 8.4), (8.4, 19.6), (4.2, 20.0), (4.6, 15.8)], 1.8, closed=True)
        _stroke(draw, [(13.4, 6.6), (17.4, 10.6)], 1.65)
    elif label == "Archive":
        _stroke(draw, [(3.6, 5.0), (20.4, 5.0), (20.4, 9.0), (3.6, 9.0)], 1.8, closed=True)
        _stroke(draw, [(5.2, 9.0), (5.2, 19.4), (18.8, 19.4), (18.8, 9.0)], 1.8)
        _stroke(draw, [(9.5, 13.2), (14.5, 13.2)], 1.8)
    elif label == "Settle":
        draw.ellipse(_pixels([(3.4, 3.4), (20.6, 20.6)]), outline=255, width=round(1.8 * _SCALE))
        _stroke(draw, [(8.2, 12.2), (10.8, 14.8), (15.8, 9.6)], 1.9)
    elif label == "All devices":
        rect = (
            _arc(6.6, 10.6, 2.0, 2.0, 180, 270)
            + _arc(17.4, 10.6, 2.0, 2.0, 270, 360)
            + _arc(17.4, 17.6, 2.0, 2.0, 0, 90)
            + _arc(6.6, 17.6, 2.0, 2.0, 90, 180)
        )
        _stroke(draw, rect, 1.8, closed=True)
        _stroke(draw, [(7.2, 5.4), (16.8, 5.4)], 1.8)
    else:
        raise KeyError(label)
    return mask


@lru_cache(maxsize=128)
def glyph_image(label, size, ink):
    from PIL import Image

    coverage = _mask(label).resize((size, size), Image.Resampling.LANCZOS)
    pixels = Image.new("RGBA", coverage.size, ink)
    pixels.putalpha(coverage)
    return pixels


@lru_cache(maxsize=128)
def glyph_png(label, size, ink):
    encoded = BytesIO()
    glyph_image(label, size, ink).save(encoded, format="PNG")
    return encoded.getvalue()
