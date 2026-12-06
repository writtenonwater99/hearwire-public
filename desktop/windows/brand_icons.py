"""Brand and OS badges for Home, Compact Strip, and Thread Cards.

The artwork is the same set the Mac and iOS apps ship (the macOS app's Brand*/Device* asset catalog),
bundled here as 128px PNGs. Full-colour brand marks are drawn as is; monochrome (template) marks keep
only their alpha and are tinted to the theme ink, like the Mac's template rendering. The drawn PIL
shapes below remain only for the iPhone badge (no licensable artwork) and if an asset is missing.
"""
import re
from functools import lru_cache
from io import BytesIO
from pathlib import Path

ASSET_DIR = Path(__file__).resolve().parent / "assets" / "brand_icons"
FULL_COLOR = frozenset({"claude", "antigravity", "gemini", "deepseek"})
MONOCHROME = frozenset({"codex", "openai", "ollama", "mac", "windows", "linux"})


BRAND_COLORS = {
    "claude": "#D97757",
    "codex": "#10A37F",
    "openai": "#10A37F",
    "antigravity": "#5B73F5",
    "gemini": "#4E86F8",
    "deepseek": "#4D6BFE",
    "ollama": None,
}


def resolve_brand(agent="", model=""):
    """Map an agent/provider/model string to a canonical brand key, or '' if generic."""
    combined = f"{agent or ''} {model or ''}".lower()
    if "antigravity" in combined or "agy" in combined.split() or "neon" in combined or "carbon" in combined:
        return "antigravity"
    if "claude" in combined or "anthropic" in combined or "sonnet" in combined or "opus" in combined or "haiku" in combined:
        return "claude"
    if "gemini" in combined:
        return "gemini"
    if "deepseek" in combined:
        return "deepseek"
    if "ollama" in combined or "llama" in combined or "qwen" in combined:
        return "ollama"
    if "codex" in combined:
        return "codex"
    if "openai" in combined or "gpt-" in combined or "o1" in combined or "o3" in combined or "o4" in combined:
        return "openai"
    return ""


_OS_WORDS = (
    ("iphone", ("phone", "iphone", "ios", "ipad", "ipados", "tablet")),
    ("mac", ("mac", "macs", "macos", "darwin", "osx", "macbook", "imac", "macmini", "macpro", "macstudio")),
    ("linux", ("linux", "ubuntu", "debian", "arch", "archlinux", "fedora", "vps", "wsl", "nixos")),
    ("windows", ("win", "windows", "win10", "win11", "win32", "win64", "pc", "laptop", "desktop", "workstation")),
)


def _os_tokens(text):
    """Whole words of a device name, split on case changes, digits and punctuation, so
    "MacBook-Air" gives mac + book + air and "DESKTOP-4F2" gives desktop."""
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text or "")
    words = set(re.findall(r"[a-z]+", spaced.lower()))
    joined = set(re.findall(r"[a-z0-9]+", (text or "").lower()))
    return words | joined


def resolve_os(form="", name="", origin=""):
    """Map device form/name/origin to 'windows', 'mac', 'linux', or 'iphone' by whole words only:
    "search" is not arch, "machine" is not mac, and "winston" or "pci" are not Windows."""
    tokens = _os_tokens(f"{form or ''} {name or ''} {origin or ''}")
    for kind, words in _OS_WORDS:
        if tokens.intersection(words):
            return kind
    # A bare "server" is generic ("Windows Server 2022" matched windows above), so it falls back to linux.
    return "linux" if "server" in tokens else ""


def _hex_rgb(value: str) -> tuple[int, int, int]:
    text = (value or "").lstrip("#")
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    try:
        return tuple(int(text[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return (138, 148, 162)


@lru_cache(maxsize=256)
def _asset_png(kind: str, px_size: int, ink_hex: str) -> bytes | None:
    """Render the bundled artwork for kind at px_size: as is if full-colour, else tinted to ink_hex."""
    if px_size < 6 or kind not in FULL_COLOR | MONOCHROME:
        return None
    path = ASSET_DIR / f"{kind}.png"
    try:
        from PIL import Image

        with Image.open(path) as source:
            art = source.convert("RGBA")
    except Exception:
        return None
    if kind in MONOCHROME:
        # Downscale the alpha mask alone, then fill it with the ink, so every pixel is exactly ink_hex.
        mask = art.getchannel("A").resize((px_size, px_size), Image.Resampling.LANCZOS)
        out = Image.new("RGBA", (px_size, px_size), _hex_rgb(ink_hex) + (0,))
        out.putalpha(mask)
    else:
        out = art.resize((px_size, px_size), Image.Resampling.LANCZOS)
    buf = BytesIO()
    out.save(buf, format="PNG")
    return buf.getvalue()


@lru_cache(maxsize=128)
def _render_brand_png(kind: str, px_size: int, fallback_hex: str) -> bytes | None:
    real = _asset_png(kind, px_size, fallback_hex)
    if real:
        return real
    try:
        import math
        from PIL import Image, ImageDraw
    except Exception:
        return None
    if px_size < 6:
        return None
    scale = 4
    n = px_size * scale
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    color = BRAND_COLORS.get(kind) or fallback_hex
    cx = cy = n / 2.0
    r = n * 0.42

    if kind == "claude":
        # 10-ray warm terracotta sunburst with rounded inner hub.
        rays = 10
        width = max(2, round(n * 0.085))
        for i in range(rays):
            angle = (2 * math.pi * i / rays) - math.pi / 2
            r_in = r * 0.22
            r_out = r * (0.98 if i % 2 == 0 else 0.78)
            x1, y1 = cx + r_in * math.cos(angle), cy + r_in * math.sin(angle)
            x2, y2 = cx + r_out * math.cos(angle), cy + r_out * math.sin(angle)
            draw.line((x1, y1, x2, y2), fill=color, width=width)
        hub = r * 0.28
        draw.ellipse((cx - hub, cy - hub, cx + hub, cy + hub), fill=color)
    elif kind in ("codex", "openai"):
        # Interlocking hexagonal knot emblem.
        stroke = max(2, round(n * 0.085))
        pts = [
            (cx + r * 0.92 * math.cos(math.pi / 3 * i - math.pi / 6),
             cy + r * 0.92 * math.sin(math.pi / 3 * i - math.pi / 6))
            for i in range(6)
        ]
        draw.polygon(pts, outline=color, width=stroke)
        inner = r * 0.44
        for i in range(6):
            a1 = math.pi / 3 * i - math.pi / 6
            a2 = a1 + math.pi * 2 / 3
            draw.line(
                (cx + inner * math.cos(a1), cy + inner * math.sin(a1),
                 cx + r * 0.88 * math.cos(a2), cy + r * 0.88 * math.sin(a2)),
                fill=color, width=max(2, stroke - 2),
            )
    elif kind == "antigravity":
        # Sleek A-delta wing inside an orbital arc.
        stroke = max(2, round(n * 0.09))
        draw.arc((cx - r, cy - r, cx + r, cy + r), start=205, end=335, fill=color, width=stroke)
        apex = (cx, cy - r * 0.78)
        left = (cx - r * 0.72, cy + r * 0.76)
        right = (cx + r * 0.72, cy + r * 0.76)
        notch = (cx, cy + r * 0.34)
        draw.polygon([apex, right, notch, left], fill=color)
    elif kind == "gemini":
        # Four-point curved sparkle star.
        pts = []
        steps = 36
        for i in range(steps):
            theta = 2 * math.pi * i / steps
            c4 = abs(math.cos(theta)) ** 2.6 + abs(math.sin(theta)) ** 2.6
            rad = r * 0.98 / (c4 ** (1 / 2.6)) * 0.52
            # Pinch diagonals inward for crisp 4-point star silhouette.
            pinch = 0.32 + 0.68 * (abs(math.cos(2 * theta)) ** 1.7)
            rad = r * pinch
            pts.append((cx + rad * math.cos(theta), cy + rad * math.sin(theta)))
        draw.polygon(pts, fill=color)
    elif kind == "deepseek":
        # Curved oceanic arc + dorsal fin accent.
        stroke = max(3, round(n * 0.11))
        draw.arc((cx - r * 0.92, cy - r * 0.82, cx + r * 0.92, cy + r * 0.92),
                 start=20, end=235, fill=color, width=stroke)
        draw.polygon([
            (cx - r * 0.15, cy - r * 0.15),
            (cx + r * 0.78, cy - r * 0.72),
            (cx + r * 0.38, cy + r * 0.12),
        ], fill=color)
        eye = max(2, round(n * 0.07))
        draw.ellipse((cx - r * 0.34 - eye, cy + r * 0.08 - eye, cx - r * 0.34 + eye, cy + r * 0.08 + eye), fill=color)
    else:
        # Ollama / monochrome rounded silhouette.
        stroke = max(2, round(n * 0.09))
        draw.rounded_rectangle((cx - r * 0.62, cy - r * 0.38, cx + r * 0.62, cy + r * 0.82),
                               radius=round(r * 0.42), outline=color, width=stroke)
        ear_w = r * 0.22
        for sign in (-1, 1):
            ex = cx + sign * r * 0.34
            draw.rounded_rectangle((ex - ear_w / 2, cy - r * 0.88, ex + ear_w / 2, cy - r * 0.28),
                                   radius=round(ear_w / 2), outline=color, width=stroke)

    out = img.resize((px_size, px_size), Image.Resampling.LANCZOS)
    buf = BytesIO()
    out.save(buf, format="PNG")
    return buf.getvalue()


@lru_cache(maxsize=128)
def _render_os_png(kind: str, px_size: int, ink_hex: str) -> bytes | None:
    real = _asset_png(kind, px_size, ink_hex)
    if real:
        return real
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    if px_size < 6:
        return None
    scale = 4
    n = px_size * scale
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = n * 0.14
    stroke = max(2, round(n * 0.08))

    if kind == "windows":
        gap = max(2, round(n * 0.07))
        mid = n / 2.0
        boxes = [
            (pad, pad, mid - gap / 2, mid - gap / 2),
            (mid + gap / 2, pad, n - pad, mid - gap / 2),
            (pad, mid + gap / 2, mid - gap / 2, n - pad),
            (mid + gap / 2, mid + gap / 2, n - pad, n - pad),
        ]
        for box in boxes:
            draw.rounded_rectangle(box, radius=max(1, round(n * 0.04)), fill=ink_hex)
    elif kind == "mac":
        # Clean studio display / MacBook silhouette.
        draw.rounded_rectangle((pad, pad + n * 0.04, n - pad, n * 0.68),
                               radius=round(n * 0.08), outline=ink_hex, width=stroke)
        draw.line((n * 0.36, n * 0.82, n * 0.64, n * 0.82), fill=ink_hex, width=stroke)
        draw.line((n * 0.50, n * 0.68, n * 0.50, n * 0.82), fill=ink_hex, width=stroke)
    elif kind == "iphone":
        draw.rounded_rectangle((n * 0.27, pad * 0.75, n * 0.73, n - pad * 0.75),
                               radius=round(n * 0.10), outline=ink_hex, width=stroke)
        draw.line((n * 0.43, pad * 1.35, n * 0.57, pad * 1.35), fill=ink_hex, width=max(2, stroke - 1))
    else:
        # Linux / terminal server prompt (`>_`).
        draw.rounded_rectangle((pad, pad * 1.1, n - pad, n - pad * 1.1),
                               radius=round(n * 0.10), outline=ink_hex, width=stroke)
        draw.line([(n * 0.28, n * 0.38), (n * 0.44, n * 0.50), (n * 0.28, n * 0.62)],
                  fill=ink_hex, width=stroke, joint="curve")
        draw.line((n * 0.50, n * 0.62, n * 0.68, n * 0.62), fill=ink_hex, width=stroke)

    out = img.resize((px_size, px_size), Image.Resampling.LANCZOS)
    buf = BytesIO()
    out.save(buf, format="PNG")
    return buf.getvalue()


def brand_photo(theme, agent="", model="", *, size=13):
    """Return a cached Tk PhotoImage for a recognized model/agent brand, or None."""
    kind = resolve_brand(agent, model)
    if not kind or getattr(theme, "mode", "") == "contrast":
        return None
    px_size = theme.px(size)
    ink = theme.colors.get("fg", "#F3F4F6")
    key = ("brand-icon", kind, px_size, ink)
    cached = theme.images.get(key)
    if cached is not None:
        return cached
    data = _render_brand_png(kind, px_size, ink)
    if not data:
        return None
    try:
        from tkinter import PhotoImage

        photo = PhotoImage(master=theme.root, data=data, format="png")
    except Exception:
        return None
    theme.images[key] = photo
    return photo


def os_photo(theme, form="", name="", origin="", *, size=12, ink_role="muted"):
    """Return a cached monochrome Tk PhotoImage for an OS/device form, or None."""
    kind = resolve_os(form, name, origin)
    if not kind:
        return None
    px_size = theme.px(size)
    ink = theme.colors.get(ink_role, theme.colors.get("muted", "#8A94A2"))
    key = ("os-icon", kind, px_size, ink)
    cached = theme.images.get(key)
    if cached is not None:
        return cached
    data = _render_os_png(kind, px_size, ink)
    if not data:
        return None
    try:
        from tkinter import PhotoImage

        photo = PhotoImage(master=theme.root, data=data, format="png")
    except Exception:
        return None
    theme.images[key] = photo
    return photo
